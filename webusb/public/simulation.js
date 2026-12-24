import * as v from './generated-v3.js';
import { hardwareAdcGpio8At4MHz } from './capture.js';
import { FrameParser, hex, unhex, record, requireWire, sealFrame, writeFields } from './protocol.js';

import { QUERY, OPEN, KEEPALIVE, CLOSE } from './usb.js';

export const scenarios = ['healthy', 'carrier-legacy', 'carrier-buffered', 'carrier-fault', 'carrier-unavailable',
  'experimental-rates', 'full-speed', 'malformed', 'slow-consumer', 'lease-loss', 'disconnect'];
// A WebUSB peer backed by the Python generator's frozen frame bytes. Only
// IDs, counters, selections, simulated carrier observations and checksums vary.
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
  generation = 0; // EP0 lease, independent of successful STARTs.
  pendingData = new Set();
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
    this.bootSettings = record('capabilities_response', caps).defaults;
    this.settingsHex = settingsHex;
    this.experimental = scenario === 'experimental-rates' || v.EXPERIMENTAL_CONFIGURATIONS.includes(settingsHex);
    if (settingsHex) requireWire([...v.SELECTABLE_CONFIGURATIONS, ...v.EXPERIMENTAL_CONFIGURATIONS].includes(settingsHex),
      'Unknown fixture configuration');
    this.reboot();
    this.dirFault = scenario === 'carrier-fault';
  }

  reboot() {
    clearInterval(this.timer);
    this.frames.length = 0;
    this.pendingData.clear();
    this.started = this.dirFault = false;
    this.setArmFailure(false);
    this.applySettings(this.bootSettings);
    this.resetEpoch(0);
  }

  setArmFailure(enabled) {
    this.armFailure = enabled;
    if (!enabled) this.rollbackPending = false;
  }

  resetEpoch(runId) {
    this.runId = runId;
    // CONFIGURE may change the next layout while STATUS retains the last run.
    this.runFrames = this.batchFrames;
    this.batch = this.dropped = 0;
    this.parserErrors = 0n;
    this.gap = false;
  }

  page(profile) {
    if (profile === v.RateProfile.ADC_1MHZ_GPIO_1MHZ) {
      if (!this.settingsHex && ['carrier-fault', 'carrier-unavailable'].includes(this.scenario)) {
        const defaults = hex(this.bootSettings);
        return [defaults, ...v.SELECTABLE_CONFIGURATIONS.filter(raw => raw !== defaults)];
      }
      return [v.SELECTABLE_CONFIGURATIONS.includes(this.settingsHex) ? this.settingsHex : hex(this.bootSettings)];
    }
    if (!this.experimental) return [];
    return v.EXPERIMENTAL_CONFIGURATIONS.filter(raw => {
      const settings = record('settings', unhex(raw));
      return (!this.settingsHex || raw === this.settingsHex) && settings.rate_profile === profile && !hardwareAdcGpio8At4MHz(settings);
    });
  }

  applySettings(bytes) {
    this.settings = bytes;
    const s = record('settings', bytes);
    this.gpioPeriod = v.timing.timestamp_hz / s.gpio_sample_rate_hz;
    this.synthetic = s.source === v.Source.SYNTHETIC;
    this.streamFiles = [];
    if (s.stream_mask & v.StreamMask.GPIO) this.streamFiles.push(['gpio',
      'gpio' + s.gpio_width_bits + (s.gpio_policy === v.GpioPolicy.RAW || (!this.settingsHex && !this.experimental) ? '-raw.bin' : '-rle.bin')]);
    if (s.stream_mask & v.StreamMask.ADC) this.streamFiles.push(['adc',
      s.adc_policy === v.AdcPolicy.RAW ? 'adc-raw.bin' : 'adc-pack12.bin']);
    const spans = this.streamFiles.map(([stream, file]) => record('header', this.fixtures.get(file)).item_count *
      (stream === 'adc' ? v.timing.adc_pair_period_ticks : this.gpioPeriod));
    // All golden frame spans are powers of two. A high-rate batch covers
    // the same tick interval on both streams, including compressed frames.
    const batchTicks = Math.max(...spans);
    this.batchFrames = this.streamFiles.flatMap(([stream, file], i) => {
      const frames = this.gpioPeriod === v.timing.gpio_sample_period_ticks ? 1 : batchTicks / spans[i];
      return Array.from({length: frames}, (_, offset) => ({stream, file, frames, offset}));
    });
  }

  async open() {
    this.opened = true;
    this.started = false;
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
    this.pendingData.clear();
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
      if (length === bytes.length) {
        this.pendingData.delete(bytes.buffer);
        this.frames.shift();
      } else this.frames[0] = bytes.subarray(length);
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
      for (const {file, frames, offset} of this.batchFrames) {
        const sequence = index * frames + offset;
        const bytes = this.fixtures.get(file).slice();
        const h = record('header', bytes);
        const ticks = h.kind === v.FrameKind.ADC_DATA ? v.timing.adc_pair_period_ticks : this.gpioPeriod;
        writeFields(bytes, 'header', 0, {sequence: sequence >>> 0, run_id: this.runId,
          flags: (this.synthetic ? v.FrameFlag.SYNTHETIC : 0) | (sequence === 0 ? v.FrameFlag.EPOCH_START : this.gap && !offset ? v.FrameFlag.GAP_BEFORE : 0),
          first_sample_ticks: BigInt(sequence) * BigInt(h.item_count) * BigInt(ticks)});
        sealFrame(bytes);
        if (this.scenario === 'malformed' && index === 1 && file === 'gpio8-raw.bin') bytes[bytes.length - 1] ^= 1;
        this.pendingData.add(bytes.buffer);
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
    let reply = template.slice();
    let fields = {};
    const pending_frames = this.pendingData.size;
    const stoppedState = pending_frames ? v.DeviceState.DRAINING : v.DeviceState.STOPPED;
    const change = kind === v.CommandKind.CONFIGURE || kind === v.CommandKind.START;
    const reject = error_code => {
      reply = this.fixtures.get(name.toLowerCase() + '-error.bin').slice();
      fields = {error_code};
    };
    if (change && this.started) reject(v.ErrorCode.INVALID_STATE);
    else if (change && (this.rollbackPending || pending_frames)) reject(v.ErrorCode.BUSY);
    else if (this.rollbackPending && (kind === v.CommandKind.GET_STATUS || kind === v.CommandKind.STOP)) {
      reject(v.ErrorCode.INTERNAL_ERROR);
    } else switch (kind) {
      case v.CommandKind.GET_CAPABILITIES: {
        const profile = request.fields.rate_profile ?? v.RateProfile.ADC_1MHZ_GPIO_1MHZ;
        const tuples = this.page(profile);
        if (!tuples.length) {
          reject(v.ErrorCode.UNSUPPORTED_CONFIGURATION);
          break;
        }
        const table = new Uint8Array(v.layouts.capabilities_response.fields.configurations[2]);
        tuples.forEach((raw, i) => table.set(unhex(raw), i * v.layouts.settings.size));
        const rate = [...v.RATE_PROFILES, ...v.EXPERIMENTAL_RATE_PROFILES].map(unhex)
          .find(raw => record('rate_profile_info', raw).rate_profile === profile);
        fields = {defaults: unhex(tuples[0]), configuration_count: tuples.length, configurations: table, rate_profiles: rate};
        break;
      }
      case v.CommandKind.CONFIGURE: {
        const settings = request.fields.settings;
        if (!this.page(record('settings', settings).rate_profile).includes(hex(settings))) {
          reject(v.ErrorCode.UNSUPPORTED_CONFIGURATION);
          break;
        }
        this.applySettings(settings);
        fields = {settings: this.settings};
        break;
      }
      case v.CommandKind.GET_CARRIER:
        if (this.scenario === 'carrier-legacy') {
          if (this.parserErrors < 0xffffffffn) this.parserErrors++;
          reply = this.fixtures.get('get_carrier-unsupported.bin').slice();
        } else if (this.scenario === 'carrier-unavailable') {
          fields = {path: v.CarrierPath.UNAVAILABLE, probe: v.CarrierProbe.CLOCK_UNAVAILABLE, fault: v.CarrierFault.NONE};
        } else if (['carrier-buffered', 'carrier-fault'].includes(this.scenario)) {
          fields = {fault: this.dirFault ? v.CarrierFault.DIR : v.CarrierFault.NONE};
        } else {
          fields = {path: v.CarrierPath.DIRECT, probe: v.CarrierProbe.NO_MATCH, fault: v.CarrierFault.NONE};
        }
        break;
      case v.CommandKind.GET_SETTINGS:
        fields = {settings: this.settings};
        break;
      case v.CommandKind.START:
        if ((this.dirFault || this.scenario === 'carrier-unavailable') && !this.synthetic &&
            this.streamFiles.some(([s]) => s === 'gpio')) {
          reject(v.ErrorCode.BUSY);
          break;
        }
        if (this.armFailure && !this.synthetic) {
          this.rollbackPending = true;
          reject(v.ErrorCode.INTERNAL_ERROR);
          break;
        }
        fields = {settings: this.settings};
        this.resetEpoch(((this.runId + 1) >>> 0) || 1);
        this.started = true;
        break;
      case v.CommandKind.STOP:
        clearInterval(this.timer);
        this.started = false;
        fields = {run_id: this.runId, state: stoppedState, pending_frames};
        break;
      case v.CommandKind.GET_STATUS:
        fields = {run_id: this.runId, state: this.started ? v.DeviceState.RUNNING : stoppedState, pending_frames};
        if (this.scenario === 'carrier-legacy') {
          fields.diagnostic_validity = 1n << 26n; // parser_errors
          fields.parser_errors = this.parserErrors;
        }
        for (const stream of ['gpio', 'adc']) {
          const first = this.runFrames.find(f => f.stream === stream);
          const frames = BigInt(first?.frames ?? 0);
          const items = first ? BigInt(record('header', this.fixtures.get(first.file)).item_count) : 0n;
          fields[stream + '_frames_produced'] = BigInt(this.batch) * frames;
          fields[stream + '_items_produced'] = BigInt(this.batch) * frames * items;
          fields[stream + '_frames_dropped'] = BigInt(this.dropped) * frames;
          fields[stream + '_items_dropped'] = BigInt(this.dropped) * frames * items;
        }
        break;
    }
    writeFields(reply, 'header', 0, {request_id, run_id: this.runId});
    writeFields(reply, record('header', reply).flags & v.FrameFlag.RESPONSE_ERROR ? 'response_prefix' : v.frames[record('header', reply).kind].layout, v.layouts.header.size, fields);
    this.frames.push(sealFrame(reply));
    this.deliver();
    if (kind === v.CommandKind.START && !fields.error_code) {
      this.produce();
      this.timer = setInterval(() => this.produce(), 25);
    }
    return {status: 'ok', bytesWritten: bytes.length};
  }
}
