import * as v from './generated-v3.js';
import { FrameParser, hex, record, requireWire, sealFrame, writeFields } from './protocol.js';

import { QUERY, OPEN, KEEPALIVE, CLOSE } from './usb.js';

export const scenarios = ['healthy', 'full-speed', 'malformed', 'slow-consumer', 'lease-loss', 'disconnect'];
// A WebUSB peer backed by the Python generator's frozen frame bytes. Only
// request IDs, run counters, capability selection and checksums change in replay.
export class SimulatedUSB extends EventTarget {
  constructor(experiment, manifest, scenario = 'healthy', settingsHex) {
    super();
    requireWire(scenarios.includes(scenario), 'Unknown simulation scenario: ' + scenario);
    this.device = new FixtureDevice(experiment, manifest, scenario, settingsHex, () => {
      const event = new Event('disconnect');
      Object.assign(event, {device: this.device});
      this.dispatchEvent(event);
    });
  }

  async getDevices() { return [this.device]; }
  async requestDevice() { return this.device; }
}

class FixtureDevice {
  generation = 0;
  active = false;
  reads = [];
  frames = [];
  productName = 'Simulated Teensy 4.0';
  serialNumber = 'SIM-V3-0001';

  constructor(experiment, manifest, scenario, settingsHex, unplug) {
    this.scenario = scenario;
    this.unplug = unplug;
    this.lease = experiment.vendor_session;
    const schema = experiment.usb_descriptors;
    this.vendorId = schema.vid;
    this.productId = schema.pid;
    this.iface = schema.interfaces.vendor_bulk;
    const speed = scenario === 'full-speed' ? 'full_speed' : 'high_speed';
    this.configurations = [{configurationValue: schema.configuration_value,
      interfaces: Object.values(schema.interfaces).map(i => ({interfaceNumber: i.number, alternates: [{
        alternateSetting: i.alternate, interfaceClass: i.class, interfaceSubclass: i.subclass,
        interfaceProtocol: i.protocol, endpoints: i.endpoints.map(e => ({endpointNumber: e.address & 15,
          direction: e.address & 128 ? 'in' : 'out', type: e.transfer, packetSize: schema.max_packet_bytes[e.transfer][speed]})),
      }]}))}];
    this.fixtures = new Map(Object.entries(manifest).map(([file, bytes]) => [file,
      Uint8Array.from(bytes.match(/../g), pair => parseInt(pair, 16))]));
    const caps = this.fixtures.get('get_capabilities-response.bin').subarray(v.layouts.header.size);
    if (settingsHex) requireWire(v.SELECTABLE_CONFIGURATIONS.includes(settingsHex), 'Unknown fixture configuration');
    this.settings = settingsHex ? Uint8Array.from(settingsHex.match(/../g), b => parseInt(b, 16)) :
      record('capabilities_response', caps).defaults;
    const s = record('settings', this.settings);
    this.streamFiles = [];
    if (s.stream_mask & v.StreamMask.GPIO) this.streamFiles.push(['gpio',
      'gpio' + s.gpio_width_bits + (s.gpio_policy === v.GpioPolicy.RAW || !settingsHex ? '-raw.bin' : '-rle.bin')]);
    if (s.stream_mask & v.StreamMask.ADC) this.streamFiles.push(['adc',
      s.adc_policy === v.AdcPolicy.RAW ? 'adc-raw.bin' : 'adc-pack12.bin']);
  }

  async open() {
    this.opened = true;
    this.started = false;
    this.batch = 0;
    this.gap = false;
    this.dropped = 0;
  }
  async selectConfiguration(value) {
    this.configuration = this.configurations.find(c => c.configurationValue === value);
    requireWire(this.configuration, 'Unknown fixture configuration');
  }
  async claimInterface(number) {
    requireWire(this.opened && number === this.iface.number, 'Invalid fixture claim');
    this.claimed = true;
  }
  async releaseInterface(number) {
    requireWire(this.claimed && number === this.iface.number, 'Invalid fixture release');
    this.claimed = false;
  }
  async close() {
    clearInterval(this.timer);
    this.opened = this.active = false;
    this.frames.length = 0;
    for (const read of this.reads.splice(0)) read.resolve({status: 'stall'});
  }

  async controlTransferIn({request, index, value}, size) {
    requireWire(this.opened && this.claimed && index === this.iface.number && size === 8, 'Invalid fixture EP0');
    if (request === OPEN && !this.active && value === this.generation + 1) {
      this.active = true;
      this.generation = value;
    } else if (request === KEEPALIVE && this.active && value === this.generation) {
      if (this.started && this.scenario === 'lease-loss') this.active = false;
    } else if (request === CLOSE && value === this.generation) {
      this.active = false;
      clearInterval(this.timer);
    } else if (request !== QUERY) return {status: 'stall'};
    const data = new DataView(new ArrayBuffer(size));
    data.setUint8(0, this.lease.version);
    data.setUint8(1, Number(this.active));
    data.setUint16(2, this.generation, true);
    data.setUint16(4, this.generation - Number(this.active), true);
    return {status: 'ok', data};
  }

  transferIn(endpoint, size) {
    requireWire(this.active && endpoint === (this.iface.endpoints.find(e => e.address & 128).address & 15),
      'Invalid fixture IN endpoint');
    return new Promise(resolve => { this.reads.push({size, resolve}); this.deliver(); });
  }

  deliver() {
    while (this.reads.length && this.frames.length) {
      const read = this.reads.shift(), bytes = this.frames[0];
      const length = Math.min(bytes.length, read.size);
      const data = new DataView(bytes.buffer, bytes.byteOffset, length);
      if (length === bytes.length) this.frames.shift();
      else this.frames[0] = bytes.subarray(length);
      read.resolve({status: 'ok', data});
    }
  }

  produce() {
    // One two-frame device buffer. In slow mode three periods elapse for
    // each opportunity to service reads. STATUS counts rejected periods.
    if (this.frames.length && this.scenario !== 'slow-consumer') return;
    const count = this.scenario === 'slow-consumer' ? 3 : 1;
    for (let i = 0; i < count; i++) {
      const index = this.batch++;
      if (this.frames.length) { this.dropped++; this.gap = true; continue; }
      for (const [, file] of this.streamFiles) {
        const bytes = this.fixtures.get(file).slice();
        const h = record('header', bytes);
        const ticks = h.kind === v.FrameKind.ADC_DATA ? v.timing.adc_pair_period_ticks : v.timing.gpio_sample_period_ticks;
        writeFields(bytes, 'header', 0, {sequence: index >>> 0, run_id: this.generation,
          flags: index === 0 ? v.FrameFlag.EPOCH_START : this.gap ? v.FrameFlag.GAP_BEFORE : 0,
          first_sample_ticks: BigInt(index) * BigInt(h.item_count) * BigInt(ticks)});
        sealFrame(bytes);
        if (this.scenario === 'malformed' && index === 1 && file === 'gpio8-raw.bin') bytes[bytes.length - 1] ^= 1;
        this.frames.push(bytes);
      }
      this.gap = false;
    }
    this.deliver();
    if (this.scenario === 'disconnect' && this.batch === 5) {
      void this.close();
      this.unplug();
    }
  }

  async transferOut(endpoint, bytes) {
    requireWire(this.active && endpoint === this.iface.endpoints.find(e => !(e.address & 128)).address,
      'Invalid fixture OUT endpoint');
    let request;
    new FrameParser().push(bytes, frame => { request = frame; });
    requireWire(request, 'Invalid fixture command');
    const {kind, request_id} = request.header;
    const name = Object.keys(v.CommandKind).find(key => v.CommandKind[key] === kind);
    const template = this.fixtures.get(name.toLowerCase() + '-response.bin');
    requireWire(template, 'Unsupported fixture command ' + name);
    const reply = template.slice();
    let fields = {}, run_id = 0;
    switch (kind) {
      case v.CommandKind.GET_CAPABILITIES: {
        requireWire(!request.header.payload_length, 'Fixture supports only the default capability page');
        const table = new Uint8Array(v.layouts.capabilities_response.fields.configurations[2]);
        table.set(this.settings);
        fields = {defaults: this.settings, configuration_count: 1, configurations: table};
        break;
      }
      case v.CommandKind.CONFIGURE:
        requireWire(hex(bytes.subarray(v.layouts.header.size, -4)) === hex(this.settings), 'Unsupported fixture settings');
        fields = {settings: this.settings};
        break;
      case v.CommandKind.START:
        fields = {settings: this.settings};
        this.started = true;
        run_id = this.generation;
        break;
      case v.CommandKind.STOP:
        clearInterval(this.timer);
        this.started = false;
        run_id = this.generation;
        fields = {run_id};
        break;
      case v.CommandKind.GET_STATUS:
        run_id = this.batch ? this.generation : 0;
        fields = {run_id, state: this.started ? v.DeviceState.RUNNING : v.DeviceState.STOPPED};
        for (const stream of ['gpio', 'adc']) {
          const file = this.streamFiles.find(([name]) => name === stream)?.[1];
          const items = file ? BigInt(record('header', this.fixtures.get(file)).item_count) : 0n;
          fields[stream + '_frames_produced'] = file ? BigInt(this.batch) : 0n;
          fields[stream + '_items_produced'] = BigInt(this.batch) * items;
          fields[stream + '_frames_dropped'] = file ? BigInt(this.dropped) : 0n;
          fields[stream + '_items_dropped'] = BigInt(this.dropped) * items;
        }
        break;
    }
    writeFields(reply, 'header', 0, {request_id, run_id});
    writeFields(reply, v.frames[record('header', reply).kind].layout, v.layouts.header.size, fields);
    this.frames.push(sealFrame(reply));
    this.deliver();
    if (kind === v.CommandKind.START) {
      this.produce();
      this.timer = setInterval(() => this.produce(), 25);
    }
    return {status: 'ok', bytesWritten: bytes.length};
  }
}
