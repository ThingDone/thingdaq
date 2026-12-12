// EP0 contract shared with usb_transport.py and composite-usb-descriptors.md.
export const QUERY = 0x30, OPEN = 0x31, KEEPALIVE = 0x32, CLOSE = 0x33;

const owners = new WeakMap();
const cleanupMs = 1500;

// A deadline bounds the caller's wait. The USB operation can still settle later.
export async function deadline(operation, ms, message) {
  let timer;
  try {
    return await Promise.race([operation, new Promise((_, reject) => {
      timer = setTimeout(() => reject(new DOMException(message, 'TimeoutError')), ms);
    })]);
  } finally { clearTimeout(timer); }
}

export function availableUSB(environment) {
  if (!environment.isSecureContext) throw new Error('WebUSB requires localhost or HTTPS');
  if (!environment.navigator.usb) throw new Error('This browser does not support WebUSB');
  return environment.navigator.usb;
}

export function matches(device, descriptors) {
  return device.vendorId === descriptors.vid && device.productId === descriptors.pid;
}

export async function chooseDevice(usb, descriptors) {
  try {
    return await usb.requestDevice({filters: [{vendorId: descriptors.vid, productId: descriptors.pid}]});
  } catch (error) {
    if (error.name === 'NotFoundError') throw new Error('Device chooser cancelled or no device selected');
    if (['NotAllowedError', 'SecurityError'].includes(error.name)) throw new Error('USB permission denied');
    throw error;
  }
}

function endpoints(configuration, schema) {
  const vendor = schema.interfaces.vendor_bulk;
  const iface = configuration.interfaces.find(i => i.interfaceNumber === vendor.number);
  const alt = iface?.alternates[0];
  const fail = () => { throw new Error('Unsupported descriptor for vendor Interface ' + vendor.number); };
  if (iface?.alternates.length !== 1 || alt.alternateSetting !== vendor.alternate ||
      alt.interfaceClass !== vendor.class || alt.interfaceSubclass !== vendor.subclass ||
      alt.interfaceProtocol !== vendor.protocol || alt.endpoints.length !== vendor.endpoints.length) fail();
  const result = {};
  for (const expected of vendor.endpoints) {
    const direction = expected.address & 0x80 ? 'in' : 'out';
    const ep = alt.endpoints.find(e => e.direction === direction &&
      e.endpointNumber === (expected.address & 15) && e.type === expected.transfer);
    if (!ep || !Object.values(schema.max_packet_bytes.bulk).includes(ep.packetSize) ||
        (result.packetSize && ep.packetSize !== result.packetSize)) fail();
    result[direction] = ep.endpointNumber;
    result.packetSize = ep.packetSize;
  }
  return result;
}

export class VendorSession {
  constructor(device, experiment, interrupted) {
    this.device = device;
    this.schema = experiment.usb_descriptors;
    this.lease = experiment.vendor_session;
    this.number = this.schema.interfaces.vendor_bulk.number;
    this.interrupted = interrupted;
    this.identity = [device.productName, device.serialNumber].filter(Boolean).join(' · ') || 'ThingDAQ USB';
    this.configurations = [];
  }

  pending = new Set();

  track(operation) {
    this.pending.add(operation);
    const settled = () => this.pending.delete(operation);
    operation.then(settled, settled);
    return operation;
  }

  async status(request, value) {
    const setup = {requestType: 'vendor', recipient: 'interface', request, value, index: this.number};
    const {status, data} = await deadline(this.track(this.device.controlTransferIn(setup, 8)),
      cleanupMs, 'USB session request ' + request + ' deadline exceeded');
    if (request === OPEN && status === 'stall') throw new Error('Vendor session busy or generation rejected');
    if (status !== 'ok') throw new Error('USB session request ' + request + ' returned ' + status);
    if (data?.byteLength !== 8) throw new Error('Short USB session status');
    const state = data.getUint8(1), generation = data.getUint16(2, true);
    if (data.getUint8(0) !== this.lease.version || state > 2 || data.getUint16(6, true) ||
        data.getUint16(4, true) !== generation - Number(state !== 0)) {
      throw new Error('Malformed USB session status');
    }
    return {state, generation};
  }

  async open() {
    const d = this.device;
    if (!matches(d, this.schema)) throw new Error('Unsupported USB device identity');
    if (owners.has(d)) throw new Error('USB session active or previous cleanup pending');
    owners.set(d, this);
    try {
      // If open itself finishes late, close the newly opened handle before
      // allowing another session to acquire this USBDevice.
      const opened = d.open().then(() => this.closing && d.opened ? d.close() : undefined);
      await deadline(this.track(opened), 5000, 'USB open deadline exceeded');
      const value = this.schema.configuration_value;
      const config = d.configurations.find(c => c.configurationValue === value);
      if (!config || (d.configuration && d.configuration.configurationValue !== value)) {
        throw new Error('Unsupported USB configuration');
      }
      this.endpoints = endpoints(config, this.schema);
      if (!d.configuration) await deadline(this.track(d.selectConfiguration(value)), 2500,
        'USB configuration deadline exceeded');
      try { await deadline(this.track(d.claimInterface(this.number)), 2500, 'USB claim deadline exceeded'); }
      catch (e) {
        if (e.name === 'NetworkError' || e.name === 'InvalidStateError') throw new Error('Vendor interface busy or unavailable');
        if (e.name === 'SecurityError') throw new Error('USB interface permission denied');
        throw e;
      }
      this.claimed = true;
      const last = await this.status(QUERY, 0);
      if (last.state) throw new Error('Vendor session busy');
      if (last.generation === 65535) throw new Error('Session generations exhausted');
      const token = last.generation + 1;
      this.renewed = performance.now();
      this.wallRenewed = Date.now();
      let reply;
      try { reply = await this.status(OPEN, token); }
      catch (error) {
        if (error.name !== 'TimeoutError' && error.name !== 'NetworkError') throw error;
        const observed = await this.status(QUERY, 0);
        throw new Error('OPEN unconfirmed. QUERY state ' + observed.state + ', generation ' + observed.generation);
      }
      if (reply.state !== 1 || reply.generation !== token) throw new Error('OPEN did not confirm ownership');
      this.token = token;
      this.checkLease();
      this.scheduleRenewal();
    } catch (error) {
      await this.close();
      throw error;
    }
    return this;
  }

  checkLease() {
    if (Math.max(performance.now() - this.renewed, Date.now() - this.wallRenewed) >= this.lease.lease_ms) {
      throw new Error('USB lease expired during suspension or delayed renewal. Reconnect to start a new session.');
    }
  }

  scheduleRenewal() {
    this.timer = setTimeout(async () => {
      try {
        this.checkLease();
        const sent = performance.now(), wallSent = Date.now();
        const reply = await this.status(KEEPALIVE, this.token);
        if (this.closing) return;
        this.checkLease();
        if (reply.state !== 1 || reply.generation !== this.token) throw new Error('USB lease lost');
        this.renewed = sent;
        this.wallRenewed = wallSent;
        this.scheduleRenewal();
      } catch (error) {
        if (!this.closing) this.interrupted(error);
      }
    }, this.lease.host_keepalive_ms);
  }

  close() {
    if (owners.get(this.device) !== this) return this.closing ?? Promise.resolve();
    return this.closing ??= this.release();
  }

  async release() {
    clearTimeout(this.timer);
    const failures = [];
    const attempt = async operation => {
      try { await operation(); } catch (error) { failures.push(error.message); }
    };
    if (this.token) await attempt(async () => {
      const reply = await this.status(CLOSE, this.token);
      if (reply.state === 1 || reply.generation !== this.token) throw new Error('CLOSE did not confirm session teardown');
    });
    if (this.claimed && this.device.opened) await attempt(() =>
      deadline(this.track(this.device.releaseInterface(this.number)), cleanupMs, 'USB interface release unconfirmed'));
    if (this.device.opened) await attempt(() =>
      deadline(this.track(this.device.close()), cleanupMs, 'USB close unconfirmed'));

    // Late settlements cannot write to (or close) a subsequently opened generation.
    const drained = Promise.allSettled([...this.pending]).then(() => owners.delete(this.device));
    await attempt(() => deadline(drained, cleanupMs, 'USB cleanup pending. Transfer outcomes remain unconfirmed.'));
    if (failures.length) throw new Error(failures.join(' · '));
  }
}
