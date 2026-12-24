import * as v from './generated-v3.js';
import { gpioSpan, command, FrameParser, hex, record, requireWire } from './protocol.js';
import { Waveform } from './waveform.js';
import { deadline } from './usb.js';

function table(bytes, count, layout, known) {
  const size = v.layouts[layout].size;
  requireWire(count > 0 && count * size <= bytes.length && bytes.subarray(count * size).every(b => !b),
    'Invalid capability table size or padding');
  const entries = [];
  const seen = new Set();
  for (let i = 0; i < count; i++) {
    const raw = bytes.subarray(i * size, (i + 1) * size);
    const key = hex(raw);
    requireWire(known.includes(key) && !seen.has(key), 'Unsupported or duplicate ' + layout);
    entries.push({raw, ...record(layout, raw)});
    seen.add(key);
  }
  return entries;
}

// Apply release limits only to selectable settings. Historical wire tuples stay valid.
export function hardwareAdcGpio8At4MHz(s) {
  return s.rate_profile === v.RateProfile.ADC_1MHZ_GPIO_4MHZ && s.source === v.Source.HARDWARE &&
    s.stream_mask === (v.StreamMask.ADC | v.StreamMask.GPIO) && s.gpio_width_bits === 8;
}

export function advertised(c, expectedRate = v.RateProfile.ADC_1MHZ_GPIO_1MHZ, firmwareVersion) {
  for (const [name, limit] of Object.entries(v.limits)) {
    if (name in c) requireWire(c[name] > 0 && c[name] <= limit, 'Unsupported capability ' + name);
  }
  requireWire(c.max_control_frame_bytes >= v.limits.min_frame_bytes + v.layouts.capabilities_response.size &&
    c.max_data_frame_bytes >= v.limits.min_frame_bytes + v.layouts.data_prefix.size + c.max_encoded_sample_bytes &&
    c.max_adc_pairs * 4 <= c.max_logical_payload_bytes && c.max_gpio8_samples <= c.max_logical_payload_bytes &&
    c.max_gpio16_samples * 2 <= c.max_logical_payload_bytes, 'Inconsistent capability limits');
  const cpus = table(c.cpu_profiles, c.cpu_profile_count, 'cpu_profile_info', v.CPU_PROFILES);
  const rates = table(c.rate_profiles, c.rate_profile_count, 'rate_profile_info', [...v.RATE_PROFILES, ...v.EXPERIMENTAL_RATE_PROFILES]);
  requireWire(rates[0].rate_profile === expectedRate, 'Wrong capability rate page');
  gpioSpan(expectedRate, rates[0].gpio_sample_rate_hz, v.extensionPlan.unit_ticks,
    rates[0].gpio_sample_period_ticks, 0n, 1);
  for (let i = 0; i < c.configuration_count; ++i) {
    requireWire(c.configurations[i * v.layouts.settings.size + v.layouts.settings.fields.gpio_width_bits[1]] !== 4,
      "Packed GPIO4 pages are unsupported in WebUSB");
  }
  const settings = table(c.configurations, c.configuration_count, 'settings', [...v.SELECTABLE_CONFIGURATIONS, ...v.EXPERIMENTAL_CONFIGURATIONS, ...v.GPIO8_CONFIGURATIONS]);
  for (const s of settings) requireWire(cpus.some(p => p.cpu_profile === s.cpu_profile) &&
    rates.some(p => p.rate_profile === s.rate_profile), 'Missing advertised profile');
  const selectable = firmwareVersion === '1.4.0' ? settings.filter(s => !hardwareAdcGpio8At4MHz(s)) : settings;
  const index = selectable.findIndex(s => hex(s.raw) === hex(c.defaults));
  requireWire(index >= 0, 'Defaults absent from selectable configurations');
  return [selectable[index], ...selectable.filter((_, i) => i !== index)];
}

function settingsLabel(s) {
  const streams = [];
  if (s.stream_mask & v.StreamMask.GPIO) streams.push('GPIO' + s.gpio_width_bits);
  if (s.stream_mask & v.StreamMask.ADC) streams.push('ADC');
  const cpu = Object.keys(v.CpuProfile).find(k => v.CpuProfile[k] === s.cpu_profile).slice(4);
  return [streams.join(' + '), s.source === v.Source.HARDWARE ? 'inputs' : 'synthetic',
    cpu, s.gpio_policy === v.GpioPolicy.RAW ? 'GPIO RAW' : 'RLE auto',
    s.adc_policy === v.AdcPolicy.RAW ? 'ADC RAW' : 'PACK12'].join(' · ');
}

function checkEcho(fields, settings) {
  requireWire(hex(fields.settings) === hex(settings.raw) && v.CPU_PROFILES.includes(hex(fields.clocks)) &&
    record('cpu_profile_info', fields.clocks).cpu_profile === settings.cpu_profile, 'Applied settings mismatch');
}

// The v3 validity bitmap follows schema field order from the first diagnostic.
const statusFields = Object.keys(v.layouts.status_response.fields);
const diagnosticFields = statusFields.slice(statusFields.indexOf('adc_codec_completed'), statusFields.indexOf('diagnostic_validity'));

function checkState({fields: s, header}) {
  requireWire(Object.values(v.DeviceState).includes(s.state) && s.run_id === header.run_id &&
    (s.state !== v.DeviceState.STOPPED || !s.pending_frames) &&
    (s.state !== v.DeviceState.DRAINING || s.pending_frames > 0) &&
    (s.state === v.DeviceState.STOPPED || s.run_id), 'Invalid device run state');
  return s;
}

function carrierObservation({mode, path, probe, fault}) {
  function name(values, value) {
    const key = Object.keys(values).find(k => values[k] === value);
    requireWire(key, 'Unknown carrier value');
    return key;
  }
  const result = {mode: name(v.CarrierMode, mode), path: name(v.CarrierPath, path),
    probe: name(v.CarrierProbe, probe), fault: name(v.CarrierFault, fault)};
  const bare = mode === v.CarrierMode.BARE;
  const expected = probe === v.CarrierProbe.MATCH ? v.CarrierPath.BUFFERED :
    probe === v.CarrierProbe.CLOCK_UNAVAILABLE || mode === v.CarrierMode.STRICT ?
      v.CarrierPath.UNAVAILABLE : v.CarrierPath.DIRECT;
  requireWire(bare === (probe === v.CarrierProbe.SKIPPED) && path === expected &&
    (fault === v.CarrierFault.NONE || path === v.CarrierPath.BUFFERED), 'Inconsistent carrier observation');
  return result;
}

function reconcile(streams, status) {
  let missing = 0n;
  for (const [name, stream] of Object.entries(streams)) {
    const label = 'Final STATUS ' + name.toUpperCase();
    const frames = status[name + '_frames_produced'] - stream.frames;
    const items = status[name + '_items_produced'] - stream.items;
    const droppedFrames = status[name + '_frames_dropped'];
    const droppedItems = status[name + '_items_dropped'];
    requireWire(frames >= 0n, label + ' frames below received count');
    requireWire(items >= 0n, label + ' items below received count');
    requireWire(droppedFrames <= frames && droppedItems <= items && droppedFrames <= droppedItems,
      label + ' drops contradict received counts');
    requireWire(items >= stream.gaps, label + ' contradicts logical indices');
    // Each lost wire frame held at least one item. Pre-framing losses may
    // account for missing items without a corresponding dropped frame.
    requireWire(frames - droppedFrames <= items - droppedItems, label + ' missing frames exceed missing items');
    // Gaps and declared drops may describe the same missing items.
    missing += items;
  }
  return missing;
}

const errorName = code => Object.keys(v.ErrorCode).find(key => v.ErrorCode[key] === code);

export class CarrierRejected extends Error {}

export class Capture {
  parser = new FrameParser();
  nextId = 1;
  configurations = [];
  // A new worker owns each lease. Only an explicit read establishes support.
  carrierSupported;

  constructor(transport, interrupted) {
    this.transport = transport;
    this.interrupted = interrupted;
  }

  async identify(rateProfile = v.RateProfile.ADC_1MHZ_GPIO_1MHZ) {
    requireWire(rateProfile !== v.RateProfile.GPIO8_INDEX_12MHZ, 'Unknown rate page for WebUSB. Indexed GPIO requires the native SDK');
    requireWire(Object.values(v.RateProfile).includes(rateProfile), 'Unknown rate page');
    this.read().catch(this.interrupted);
    const {fields: info} = await this.request(v.CommandKind.INFO);
    requireWire(info.protocol_version === v.version && info.board_id === v.BoardId.TEENSY_40 &&
      info.mcu_id === v.McuId.IMXRT1062 && info.adc_resolution_bits === 12 && info.simulated <= 1 &&
      v.CPU_PROFILES.includes(hex(info.clocks)), 'Unsupported INFO identity');
    this.buildId = info.build_id;
    this.board = {hardware_serial: info.hardware_serial, build_id: info.build_id, simulated: !!info.simulated,
      ...record('cpu_profile_info', info.clocks)};
    this.identity = [info.simulated ? 'Simulated Teensy 4.0' : 'Teensy 4.0', info.hardware_serial,
      info.firmware_version, info.build_id].join(' · ');
    const selector = rateProfile === v.RateProfile.ADC_1MHZ_GPIO_1MHZ ? undefined : Uint8Array.of(rateProfile);
    this.capabilities = (await this.request(v.CommandKind.GET_CAPABILITIES, selector)).fields;
    this.settings = advertised(this.capabilities, rateProfile, info.firmware_version);
    this.timing = record('rate_profile_info', this.capabilities.rate_profiles);
    this.configurations = this.settings.map(settingsLabel);
  }

  async read() {
    // Each credit covers submission, completion waiting for its turn, and
    // decoding. Only consuming the oldest slot permits another submission.
    const slots = Array.from({length: this.transport.depth}, () => this.transport.read());
    for (;;) {
      const bytes = await slots.shift();
      this.transport.consumed?.(bytes);
      const before = this.run?.received;
      this.parser.push(bytes, frame => this.receive(frame), error => {
        if (this.pending?.kind === v.CommandKind.GET_CARRIER) throw error;
        this.warning = error.message;
      });
      if (this.run && this.run.received !== before) this.lastData = performance.now();
      slots.push(this.transport.read());
    }
  }

  async request(kind, payload, apply) {
    requireWire(!this.pending, 'Command pending');
    const id = this.nextId;
    this.nextId = (id + 1) >>> 0 || 1;
    const bytes = command(kind, id, payload);
    let pending;
    const response = new Promise((resolve, reject) => {
      pending = {id, kind, apply, resolve, reject};
    });
    this.pending = pending;
    try {
      const [, frame] = await deadline(Promise.all([this.transport.write(bytes), response]),
        2500, 'v3 command deadline exceeded');
      return frame;
    } finally {
      this.pending = null;
    }
  }

  receive(frame) {
    if (frame.data) { this.sample(frame); return; }
    const {header: h, fields} = frame;
    const p = this.pending;
    requireWire(p && !p.received && h.request_id === p.id &&
      (h.kind === v.FrameKind[v.frames[p.kind].response] ||
       (h.kind === v.FrameKind.ERROR_RESPONSE && fields.rejected_kind === p.kind)), 'Uncorrelated v3 reply');
    p.received = true;
    if (p.kind === v.CommandKind.GET_CARRIER) {
      requireWire(!this.run || h.run_id === this.run.id, 'Carrier run mismatch');
      // Wait for a complete OUT as well as this correlated reply before
      // deciding whether a carrier failure can stay local to the readout.
      p.resolve(frame);
      return;
    }
    if (h.flags & v.FrameFlag.RESPONSE_ERROR) {
      const code = errorName(fields.error_code);
      p.reject(new Error('Device rejected command: ' + (code ?? fields.error_code)));
      return;
    }
    // START must establish its epoch before the next coalesced data frame.
    p.apply?.(frame);
    p.resolve(frame);
  }

  async start(index, display, measureTransitions = false, referencePatterns = {}) {
    const s = this.settings[index];
    requireWire(!this.run && s, 'Select an advertised configuration');
    const configured = await this.request(v.CommandKind.CONFIGURE, s.raw);
    checkEcho(configured.fields, s);
    const readback = await this.request(v.CommandKind.GET_SETTINGS);
    checkEcho(readback.fields, s);
    this.parser.gpioPeriod = this.timing.gpio_sample_period_ticks;
    await this.request(v.CommandKind.START, undefined, frame => {
      checkEcho(frame.fields, s);
      this.run = {id: frame.header.run_id, settings: s, streams: new Map(), waveform: display ? new Waveform() : null,
        decoded: {adc: {items: 0n, frames: 0n}, gpio: {items: 0n, frames: 0n}},
        referencePatterns, checked: {adc: 0n, gpio: 0n}, mismatches: {adc: 0n, gpio: 0n}, measureTransitions, transitionPairs: 0n, changedPairs: 0n, adjacentPairs: 0n, adjacentChanges: 0n, decodedBytes: 0n, sequenceErrors: 0n, received: 0n};
      this.lastData = performance.now();
      this.watchdog = setInterval(() => {
        if (performance.now() - this.lastData >= 2500) {
          clearInterval(this.watchdog);
          this.interrupted(new Error('Bulk IN sample deadline exceeded'));
        }
      }, 250);
    });
    const applied = record('settings', readback.fields.settings);
    return {run_id: this.run.id,
      gpio_sample_rate_hz: applied.stream_mask & v.StreamMask.GPIO ? applied.gpio_sample_rate_hz : 0,
      adc_pair_rate_hz: applied.stream_mask & v.StreamMask.ADC ? applied.adc_pair_rate_hz : 0,
      v3_settings_hex: hex(readback.fields.settings), timestamp_hz: this.board.timestamp_hz,
      gpio_sample_period_ticks: this.parser.gpioPeriod, adc_pair_period_ticks: this.timing.adc_pair_period_ticks};
  }

  sample({header: h, data}) {
    const run = this.run;
    requireWire(run && run.id === h.run_id, 'Sample outside active run');
    const s = run.settings, c = this.capabilities;
    const {adc, width, firstIndex, encoding, samples} = data;
    requireWire(h.total_length <= c.max_data_frame_bytes && h.item_count * width <= c.max_logical_payload_bytes &&
      h.payload_length - v.layouts.data_prefix.size <= c.max_encoded_sample_bytes &&
      h.item_count <= (adc ? c.max_adc_pairs : width === 1 ? c.max_gpio8_samples : c.max_gpio16_samples),
      'Data exceeds advertised limits');
    requireWire((s.stream_mask & (adc ? v.StreamMask.ADC : v.StreamMask.GPIO)) &&
      Boolean(h.flags & v.FrameFlag.SYNTHETIC) === (s.source === v.Source.SYNTHETIC), 'Unexpected stream or source');
    if (adc) {
      requireWire(encoding === (s.adc_policy === v.AdcPolicy.RAW ? v.Encoding.RAW : v.Encoding.ADC_PACK12),
        'Unsupported ADC encoding for settings');
    } else {
      requireWire(s.gpio_width_bits === width * 8 && (encoding === v.Encoding.RAW || s.gpio_policy === v.GpioPolicy.RLE_AUTO),
        'Unsupported GPIO encoding or width for settings');
    }
    const stream = adc ? 'adc' : 'gpio';
    const pattern = run.referencePatterns[stream];
    if (pattern) {
      let pos = Number(firstIndex % BigInt(pattern.length));
      let wrong = 0;
      for (let i = 0; i < h.item_count; i++) {
        const word = adc ? samples[2 * i] + samples[2 * i + 1] * 65536 : samples[i];
        if (word !== pattern[pos]) wrong++;
        pos = (pos + 1) % pattern.length;
      }
      run.checked[stream] += BigInt(h.item_count);
      run.mismatches[stream] += BigInt(wrong);
    }
    const prior = run.streams.get(h.kind);
    const next = prior?.index ?? 0n;
    requireWire(firstIndex >= next, 'Overlapping or reordered samples');
    const gap = firstIndex - next;
    if (h.sequence !== (prior?.sequence ?? 0) || !!(h.flags & v.FrameFlag.GAP_BEFORE) ||
        gap || Boolean(h.flags & v.FrameFlag.EPOCH_START) !== !prior) run.sequenceErrors++;
    run.streams.set(h.kind, {sequence: (h.sequence + 1) >>> 0, index: firstIndex + BigInt(h.item_count),
      endTick: h.first_sample_ticks + BigInt(h.item_count * (adc ? this.timing.adc_pair_period_ticks : this.parser.gpioPeriod)),
      frames: (prior?.frames ?? 0n) + 1n, gaps: (prior?.gaps ?? 0n) + gap,
      wireBytes: (prior?.wireBytes ?? 0n) + BigInt(h.total_length),
      items: (prior?.items ?? 0n) + BigInt(h.item_count)});
    run.received += BigInt(h.item_count);
    // Count decoded samples independently of the wire header. ADC items are pairs.
    run.decoded[stream].frames++;
    run.decoded[stream].items += BigInt(samples.length / (adc ? 2 : 1));
    run.decodedBytes += BigInt(samples.byteLength);
    if (!adc) {
      if (run.measureTransitions && samples.length) {
        let changes = 0;
        if (prior?.index === firstIndex) {
          run.adjacentPairs++;
          if (run.lastWord !== samples[0]) changes++;
        }
        run.lastWord = samples[samples.length - 1];
        for (let i = 1; i < samples.length; i++) changes += Number(samples[i - 1] !== samples[i]);
        run.adjacentPairs += BigInt(samples.length - 1);
        run.adjacentChanges += BigInt(changes);
      }
      if (samples.length >= 2) {
        run.transitionPairs++;
        if (samples[0] !== samples[1]) run.changedPairs++;
      }
      run.waveform?.append(samples);
    }
  }

  snapshot() {
    const run = this.run;
    const streams = {}, reader = {};
    for (const [name, kind] of [['adc', v.FrameKind.ADC_DATA], ['gpio', v.FrameKind.GPIO_DATA]]) {
      const stream = run.streams.get(kind);
      reader[name + '_frames_received'] = stream?.frames ?? 0n;
      reader[name + '_items_received'] = stream?.items ?? 0n;
      reader[name + '_wire_bytes_received'] = stream?.wireBytes ?? 0n;
      reader[name + '_decoded_bytes_received'] = run.decoded[name].items *
        BigInt(name === 'adc' ? 4 : run.settings.gpio_width_bits / 8);
      streams[name] = {frames: stream?.frames ?? 0n, items: stream?.items ?? 0n, gaps: stream?.gaps ?? 0n,
        index: stream?.index ?? null, tick: stream?.endTick ?? null};
    }
    return {runId: run.id, streams, reader, decoded: run.decoded, bufferedBytes: this.parser.length,
      checked: run.checked, mismatches: run.mismatches,
      adjacentPairs: run.adjacentPairs, adjacentChanges: run.adjacentChanges,
      transitionPairs: run.transitionPairs, changedPairs: run.changedPairs,
      items: run.received, loss: streams.adc.gaps + streams.gpio.gaps, sequences: run.sequenceErrors,
      queue: this.transport.queue, decodedBytes: run.decodedBytes, waveformHighWater: run.waveform?.count ?? 0,
      discardedBytes: this.parser.discardedBytes, checksumErrors: this.parser.checksumErrors, errors: this.parser.errors,
      warning: this.warning, words: run.waveform?.snapshot()};
  }

  async carrier() {
    // v1.3.0 counts unknown commands as parser errors in the current epoch.
    if (this.run && this.carrierSupported === undefined) return undefined;
    if (this.run && !this.carrierSupported) return null;
    const {header, fields} = await this.request(v.CommandKind.GET_CARRIER);
    if (header.kind === v.FrameKind.ERROR_RESPONSE && fields.error_code === v.ErrorCode.UNKNOWN_FRAME_KIND) {
      this.carrierSupported = false;
      return null;
    }
    if (header.flags & v.FrameFlag.RESPONSE_ERROR) {
      const code = errorName(fields.error_code);
      requireWire(code, 'Invalid carrier error code');
      throw new CarrierRejected('Device rejected carrier read: ' + code);
    }
    const result = carrierObservation(fields);
    this.carrierSupported = true;
    return result;
  }

  async status() {
    const sent = performance.now();
    const s = checkState(await this.request(v.CommandKind.GET_STATUS));
    this.statusLatencyMs = performance.now() - sent;
    if (this.run) requireWire(s.run_id === this.run.id, 'STATUS run mismatch');
    for (const stream of ['gpio', 'adc']) {
      for (const unit of ['items', 'frames']) requireWire(s[stream + '_' + unit + '_dropped'] <=
        s[stream + '_' + unit + '_produced'], 'Inconsistent STATUS loss counters');
    }
    requireWire(s.diagnostic_validity < (1n << BigInt(diagnosticFields.length)), 'Unknown diagnostic validity bits');
    for (const [bit, name] of diagnosticFields.entries()) {
      if ((s.diagnostic_validity & (1n << BigInt(bit))) === 0n) {
        requireWire(s[name] === 0n, 'Nonzero unavailable diagnostic ' + name);
        s[name] = null;
      }
    }
    return s;
  }

  async stop() {
    const run = this.run;
    requireWire(run, 'No acquisition to stop');
    clearInterval(this.watchdog);
    const stopResponse = checkState(await this.request(v.CommandKind.STOP));
    let state = stopResponse;
    requireWire(state.run_id === run.id && state.state !== v.DeviceState.RUNNING, 'STOP did not stop production');
    const drainBy = performance.now() + 5000;
    do {
      state = await this.status();
      requireWire(performance.now() < drainBy, 'STOP tail drain deadline exceeded');
      requireWire(state.state !== v.DeviceState.RUNNING, 'Unexpected running state during drain');
      if (state.state === v.DeviceState.DRAINING) await new Promise(resolve => setTimeout(resolve, 10));
    } while (state.state !== v.DeviceState.STOPPED);
    requireWire(this.parser.length === 0, 'Incomplete frame after final STOP status');
    const snapshot = this.snapshot();
    snapshot.stopResponse = stopResponse;
    snapshot.loss = reconcile(snapshot.streams, state);
    this.run = null;
    return {snapshot, status: state, statusLatencyMs: this.statusLatencyMs};
  }
}
