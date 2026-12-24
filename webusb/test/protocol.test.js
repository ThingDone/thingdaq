import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import * as v from '../public/generated-v3.js';
import { FrameParser, gpioSpan, adler32, command, exactJSON, hex, record, sealFrame, writeFields } from '../public/protocol.js';
import { makeWorker } from './worker-thread.js';
import { Capture, advertised } from '../public/capture.js';
import { SimulatedUSB } from '../public/simulation.js';
import { VendorSession } from '../public/usb.js';
import { beginEvidence, finalErrors, finishEvidence } from '../public/evidence.js';
import { Acquisition } from '../public/acquisition.js';

const root = new URL('../../protocol/', import.meta.url);
const fixture = name => readFileSync(new URL('fixtures-v3/' + name + '.bin', root));
const schema = JSON.parse(readFileSync(new URL('protocol-v3.json', root)));
const dv = bytes => new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);

function edit(name, mutate) {
  const bytes = fixture(name);
  mutate(dv(bytes));
  dv(bytes).setUint32(bytes.length - 4, adler32(bytes.subarray(0, -4)), true);
  return bytes;
}

function decode(bytes, split = bytes.length) {
  const frames = [];
  const parser = new FrameParser();
  const accept = frame => frames.push(frame);
  parser.push(bytes.subarray(0, split), accept);
  if (split < bytes.length) assert.equal(frames.length, 0);
  parser.push(bytes.subarray(split), accept);
  assert.equal(parser.errors, 0);
  assert.equal(parser.length, 0);
  assert.equal(frames.length, 1);
  return frames[0];
}

test('frozen command bytes and decoded samples agree with the cross-language fixtures', () => {
  for (const f of schema.golden_fixtures) {
    const bytes = fixture(f.name);
    const {header, data} = decode(bytes);
    assert.equal(header.kind, v.FrameKind[f.kind]);
    if (v.frames[header.kind].type === 'request') {
      const payload = bytes.subarray(v.layouts.header.size, -4);
      assert.deepEqual(Buffer.from(command(header.kind, header.request_id, payload)), bytes);
    }
    if (data) {
      const expected = Buffer.from(f.payload.decoded_hex, 'hex');
      const samples = data.width === 1 ? [...expected] : Array.from({length: expected.length / 2},
        (_, i) => expected.readUInt16LE(i * 2));
      assert.deepEqual([...data.samples], samples);
    }
  }
});

test('explicit rate pages preserve the capability envelope and exact tuple membership', () => {
  for (const [id, hz, ticks, count] of [[5, 2000000, 4, 32], [0, 4000000, 2, 32], [6, 8000000, 1, 2]]) {
    const query = command(v.CommandKind.GET_CAPABILITIES, 7, Uint8Array.of(id));
    assert.equal(decode(query).fields.rate_profile, id);
    const file = new URL(`fixtures-v3-experimental/capabilities-${hz / 1000000}mhz.bin`, root);
    const fields = decode(readFileSync(file), v.layouts.header.size + 1).fields;
    assert.equal(dv(fields.rate_profiles).getUint32(8, true), hz);
    assert.equal(dv(fields.rate_profiles).getUint16(14, true), ticks);
    const settings = advertised(fields, id);
    assert.equal(settings.length, count);
    if (id === v.RateProfile.ADC_1MHZ_GPIO_4MHZ) {
      const legacy = advertised(fields, id, '1.3.1');
      const current = advertised(fields, id, '1.4.0');
      assert.deepEqual(legacy, settings);
      assert.deepEqual(current, legacy.filter(s => s.source !== v.Source.HARDWARE ||
        s.stream_mask !== (v.StreamMask.GPIO | v.StreamMask.ADC) || s.gpio_width_bits !== 8));
      assert.equal(current.length, 28);
      assert.equal(fields.configuration_count, 32);
      const excluded = legacy.find(s => !current.some(row => hex(row.raw) === hex(s.raw)));
      assert.throws(() => advertised({...fields, defaults: excluded.raw}, id, '1.4.0'), /default/i);
    }
    if (hz === 8000000) {
      assert.deepEqual(new Set(settings.map(s => s.source)), new Set([v.Source.HARDWARE, v.Source.SYNTHETIC]));
      assert.ok(settings.every(s => s.stream_mask === v.StreamMask.GPIO &&
        s.gpio_width_bits === 8 && s.gpio_policy === v.GpioPolicy.RAW));
    }
    assert.ok(settings.every(s => s.cpu_profile === 1 && s.gpio_sample_rate_hz === hz));
    assert.throws(() => advertised(fields), /Wrong capability rate page/);
    fields.configurations[16] ^= 1;
    assert.throws(() => advertised(fields, id), /Unsupported or duplicate/);
  }
});

test('negotiated GPIO timestamps accept the last aligned frame and reject overflow', () => {
  for (const period of [2n, 4n]) {
    const last = (1n << 64n) - 5n * period; // Four GPIO16 words plus the exclusive end tick.
    for (const tick of [period, (1n << 32n) - period, last, last + 1n, last + period]) {
      const bytes = edit('gpio16-raw', d => d.setBigUint64(v.layouts.header.fields.first_sample_ticks[1], tick, true));
      const parser = new FrameParser(), frames = [];
      parser.gpioPeriod = Number(period);
      parser.push(bytes, frame => frames.push(frame));
      if (tick <= last) {
        assert.equal(parser.errors, 0);
        assert.equal(frames[0].data.firstIndex, tick / period);
        assert.deepEqual([...frames[0].data.samples], [0, 65535, 0, 65535]);
      } else {
        assert.ok(parser.errors > 0);
        assert.equal(frames.length, 0);
      }
    }
  }
});

test('every two-transfer split of every frozen frame matches its contiguous decode', () => {
  for (const {name} of schema.golden_fixtures) {
    const bytes = fixture(name), expected = decode(bytes);
    for (let split = 0; split <= bytes.length; split++) {
      assert.deepEqual(decode(bytes, split), expected, name + ' split at ' + split);
    }
  }
});

test('a mixed stream survives single-byte fragmentation, coalescing and checksum resync', () => {
  const names = ['get_capabilities-response', 'gpio16-rle', 'adc-pack12', 'get_status-response'];
  const good = Buffer.concat(names.map(fixture));
  const corrupt = fixture('gpio8-raw');
  corrupt[corrupt.length - 1] ^= 1;
  const data = Buffer.concat([Buffer.alloc(10000), corrupt, good, good, good]);
  for (const size of [1, 63, 4096, data.length]) {
    const parser = new FrameParser(), seen = [];
    for (let i = 0; i < data.length; i += size) {
      parser.push(data.subarray(i, i + size), frame => seen.push(frame.header.kind));
      assert.ok(parser.length <= v.limits.max_data_frame_bytes);
    }
    assert.deepEqual(seen, Array(3).fill(names.map(name => decode(fixture(name)).header.kind)).flat());
    assert.equal(parser.length, 0);
    assert.equal(parser.checksumErrors, 1);
  }
});

test('exact logical indices, status counters and timestamps survive JSON serialization', () => {
  const ticks = (1n << 60n) + 8n;
  const frame = decode(edit('gpio8-raw', d => d.setBigUint64(v.layouts.header.fields.first_sample_ticks[1], ticks, true)));
  assert.equal(frame.data.firstIndex, ticks / 8n);
  const count = (1n << 61n) + 1n;
  const status = decode(edit('get_status-response', d => d.setBigUint64(v.layouts.header.size +
    v.layouts.status_response.fields.gpio_items_produced[1], count, true)));
  assert.equal(JSON.parse(exactJSON(status.fields)).gpio_items_produced, String(count));
  assert.equal(JSON.parse(exactJSON(frame.header)).first_sample_ticks, String(ticks));
});

test('valid checksums cannot admit oversized frames, runaway RLE or unknown encoding', () => {
  for (const bad of [
    edit('gpio8-raw', d => d.setUint32(v.layouts.header.fields.total_length[1], 0xffffffff, true)),
    edit('gpio8-rle', d => d.setUint16(v.layouts.header.size + v.layouts.data_prefix.size, 65535, true)),
    edit('gpio8-raw', d => d.setUint8(v.layouts.header.size, 99)),
  ]) {
    const parser = new FrameParser(), frames = [];
    parser.push(Buffer.concat([bad, fixture('info-response')]), frame => frames.push(frame));
    assert.equal(parser.errors, 1);
    assert.equal(frames.length, 1);
    assert.equal(frames[0].header.kind, v.FrameKind.INFO_RESPONSE);
  }
});

test('only exact advertised tuples can be selected', () => {
  const caps = decode(fixture('get_capabilities-response')).fields;
  const settings = advertised(caps);
  assert.equal(settings.length, caps.configuration_count);
  assert.equal(hex(settings[0].raw), hex(caps.defaults));
  caps.configurations[0] = 0xff;
  assert.throws(() => advertised(caps), /Unsupported/);
});

// Replay real binary replies through the bulk read loop. START and its first two
// data frames share one transfer, and a lost GPIO interval precedes the STOP tail.
function replay({carrierReply, wrongId = false, extraFrames = 0, shiftedGap = false} = {}) {
  let stopped = false;
  const readers = [];
  const requests = [];
  const h = v.layouts.header;
  const queue = [];
  function send(bytes) {
    if (readers.length) readers.shift()(bytes);
    else queue.push(bytes);
  }
  const device = {
    async transferIn(ep, size) {
      assert.equal(size, 16384);
      assert.equal(ep, 5);
      const bytes = queue.shift() ?? await new Promise(resolve => readers.push(resolve));
      return {status: 'ok', data: dv(bytes)};
    },
    async transferOut(ep, bytes) {
      assert.equal(ep, 5);
      const {header} = decode(bytes);
      const name = Object.keys(v.CommandKind).find(key => v.CommandKind[key] === header.kind);
      requests.push(name);
      const parts = [];
      parts.push(edit(name.toLowerCase() + '-response', d => {
        d.setUint32(h.fields.request_id[1], header.request_id + Number(wrongId), true);
        if (name === 'STOP') {
          d.setUint8(h.size + v.layouts.stop_response.fields.state[1], v.DeviceState.DRAINING);
          d.setUint32(h.size + v.layouts.stop_response.fields.pending_frames[1], 1, true);
          stopped = true;
        }
        if (name === 'GET_STATUS' && stopped) {
          writeFields(new Uint8Array(d.buffer, d.byteOffset, d.byteLength), 'status_response', h.size, {
            gpio_frames_produced: BigInt(3 + extraFrames), adc_frames_produced: 1n,
            gpio_items_produced: BigInt(10 + 4 * extraFrames) - BigInt(shiftedGap),
            adc_items_produced: 2n + BigInt(shiftedGap),
          });
        }
      }));
      if (name === 'START') {
        parts.push(fixture('gpio8-raw'), fixture('adc-pack12'));
        for (let i = 1; i <= extraFrames; i++) parts.push(edit('gpio8-raw', d => {
          d.setUint32(h.fields.sequence[1], i, true);
          d.setUint16(h.fields.flags[1], 0, true);
          d.setBigUint64(h.fields.first_sample_ticks[1], BigInt(i * 4 * 8), true);
        }));
      }
      if (name === 'STOP') parts.push(edit('gpio8-raw', d => {
        d.setUint32(h.fields.sequence[1], extraFrames + 2, true);
        d.setUint16(h.fields.flags[1], v.FrameFlag.GAP_BEFORE, true);
        d.setBigUint64(h.fields.first_sample_ticks[1], BigInt(6 + extraFrames * 4) * 8n, true);
      }));
      if (name === 'GET_CARRIER' && carrierReply) parts[0] = carrierReply(header.request_id);
      send(Buffer.concat(parts));
      return {status: 'ok', bytesWritten: bytes.length};
    }
  };
  const session = {device, endpoints: {in: 5, out: 5, packetSize: 64}, checkLease() {}, track: p => p,
    close: async () => { while (readers.length) send(Buffer.alloc(0)); }};
  return {session, requests};
}

for (const display of [true, false]) {
  test('worker counts every START and STOP-tail sample with display ' + display, async () => {
    const {session, requests} = replay({extraFrames: 100});
    const capture = new Acquisition(session, assert.fail, {}, makeWorker);
    try {
      await capture.identify();
      assert.match(capture.identity, /SIM-V3-0001/);
      await capture.start(0, display, true);
      const live = await capture.snapshot();
      assert.equal(live.items, 406n);
      assert.equal(live.adjacentPairs, 403n);
      assert.ok(live.adjacentChanges > 0n);
      assert.equal(live.words?.length, display ? 128 : undefined);
      assert.equal(live.loss, 0n);
      const final = await capture.stop();
      assert.equal(final.items, 410n);
      assert.equal(final.loss, 2n);
      assert.equal(final.sequences, 1n);
      assert.equal(final.stopResponse.state, v.DeviceState.DRAINING);
      assert.equal(final.bufferedBytes, 0);
      assert.equal(final.reader.gpio_items_received, 408n);
      assert.equal(final.reader.adc_items_received, 2n);
      assert.deepEqual(final.decoded.gpio, {items: 408n, frames: 102n});
      assert.deepEqual(final.decoded.adc, {items: 2n, frames: 1n});
      assert.equal(final.streams.gpio.frames, 102n);
      assert.equal(final.streams.gpio.gaps, 2n);
      assert.equal(final.streams.adc.frames, 1n);
      assert.equal(final.streams.adc.gaps, 0n);
      assert.equal(capture.finalStatus.pending_frames, 0);
      assert.deepEqual(requests, ['INFO', 'GET_CAPABILITIES', 'CONFIGURE', 'GET_SETTINGS', 'START', 'STOP', 'GET_STATUS']);
    } finally { await capture.close(); }
  });
}

test('an ADC deficit cannot cover a GPIO gap in the STOP tail', async t => {
  const {session} = replay({shiftedGap: true});
  let interruption;
  const capture = new Acquisition(session, e => { interruption = e; }, {}, makeWorker);
  t.after(() => capture.close());
  await capture.identify();
  await capture.start(0, false);
  await assert.rejects(capture.stop(), /GPIO.*logical indices/);
  assert.equal(interruption.snapshot.items, 10n);
  assert.equal(interruption.snapshot.loss, 2n);
  assert.equal(capture.finalStatus, undefined);
});

test('the wrong response ID interrupts discovery', async () => {
  const {session} = replay({wrongId: true});
  let interruption;
  const capture = new Acquisition(session, e => { interruption = e; }, {}, makeWorker);
  try {
    await assert.rejects(capture.identify(), /Uncorrelated/);
    assert.match(interruption.message, /Uncorrelated/);
  } finally { await capture.close(); }
});

test('four ordered credits bound both completed reads and the worker inbox', {timeout: 5000}, async t => {
  const {session} = replay();
  const reads = [];
  let submitted;
  const firstWrite = new Promise(resolve => { submitted = resolve; });
  const result = b => ({status: 'ok', data: dv(b)});
  session.device.transferIn = (ep, size) => {
    assert.equal(ep, 5);
    assert.equal(size, 4096);
    return new Promise(resolve => reads.push(resolve));
  };
  session.device.transferOut = async (_ep, bytes) => {
    const {header} = decode(bytes);
    if (header.kind === v.CommandKind.INFO) submitted();
    else reads[4](result(edit('get_capabilities-response',
      d => d.setUint32(v.layouts.header.fields.request_id[1], header.request_id, true))));
    return {status: 'ok', bytesWritten: bytes.length};
  };
  const capture = new Acquisition(session, assert.fail, {transferBytes: 4096}, makeWorker);
  t.after(() => capture.close());
  const identifying = capture.identify();
  await firstWrite;
  assert.equal(reads.length, 4);
  const info = edit('info-response', d => d.setUint32(v.layouts.header.fields.request_id[1], 1, true));
  for (let i = 3; i > 0; i--) reads[i](result(info.subarray(i * 32, i === 3 ? info.length : (i + 1) * 32)));
  await new Promise(resolve => setTimeout(resolve, 30));
  assert.equal(reads.length, 4);
  reads[0](result(info.subarray(0, 32)));
  await identifying;
  assert.match(capture.identity, /SIM-V3-0001/);
  await capture.close();
  for (const finish of reads.slice(5)) finish(result(Buffer.alloc(0)));
});

test('invalid pool bounds are rejected before creating a worker', () => {
  const {session} = replay();
  for (const options of [{depth: 0}, {depth: 9}, {transferBytes: 7}, {transferBytes: 131072}]) {
    assert.throws(() => new Acquisition(session, assert.fail, options, assert.fail), /1 to 8|packet-aligned/);
  }
});

test('a short STOP write cannot certify a clean run even after its reply', async () => {
  const {session} = replay();
  let interruption;
  const capture = new Acquisition(session, e => { interruption = e; }, {depth: 1}, makeWorker);
  try {
    await capture.identify();
    await capture.start(0, true);
    const write = session.device.transferOut;
    session.device.transferOut = async (...args) => ({...await write(...args), bytesWritten: 0});
    await assert.rejects(capture.stop(), /Incomplete bulk OUT/);
    assert.match(interruption.message, /Incomplete bulk OUT/);
    assert.equal(capture.finalStatus, undefined);
  } finally { await capture.close(); }
});

test('an active run without further samples expires while reads remain outstanding', async () => {
  const {session} = replay();
  let interrupt;
  const failure = new Promise(resolve => { interrupt = resolve; });
  const capture = new Acquisition(session, interrupt, {}, makeWorker);
  try {
    await capture.identify();
    await capture.start(0, false);
    assert.match((await failure).message, /sample deadline/);
    await assert.rejects(capture.stop(), /closed/);
    assert.equal(capture.finalStatus, undefined);
  } finally { await capture.close(); }
});

const experiment = JSON.parse(readFileSync(new URL('../../experiments/composite-usb.json', import.meta.url)));
const manifest = Object.fromEntries(schema.golden_fixtures.map(f =>
  [f.name + '.bin', fixture(f.name).toString('hex')]));

test('final assessment distinguishes v3 faults from activity and unconfirmed cleanup', () => {
  const status = decode(fixture('get_status-response')).fields;
  const counts = {items: 0n, frames: 0n};
  const snapshot = {runId: status.run_id, streams: {adc: counts, gpio: counts},
    loss: 0n, sequences: 0n, checksumErrors: 0, errors: 0};
  const names = Object.keys(v.layouts.status_response.fields);
  const diagnostics = names.slice(names.indexOf('adc_codec_completed'), names.indexOf('diagnostic_validity'));
  for (const [bit, name] of diagnostics.entries()) {
    const errors = finalErrors(snapshot, {...status, [name]: 1n, diagnostic_validity: 1n << BigInt(bit)});
    // Wire order in protocol-v3.md, including both codec drop pairs.
    const fault = [2, 3, 9, 10, 26, 27].includes(bit) || bit >= 30;
    assert.deepEqual(errors, fault ? [name + '=1'] : [], name);
  }
  for (const change of [{run_id: 2}, {state: v.DeviceState.DRAINING}, {pending_frames: 1},
    {adc_frames_produced: 1n}, {gpio_items_produced: 1n}, {gpio_items_dropped: 1n}]) {
    assert.ok(finalErrors(snapshot, {...status, ...change}).length);
  }
  for (const change of [{sequences: 1n}, {errors: 1}, {checksumErrors: 1}, {discardedBytes: 1n}]) {
    assert.ok(finalErrors({...snapshot, ...change}, status).length);
  }
  const report = finishEvidence({cases: [{}]}, {}, snapshot, status, true, '', false);
  assert.equal(report.passed, false);
  assert.equal(report.cases[0].transport_closed, null);
  assert.match(report.cases[0].error, /closure unconfirmed/);
});

const large = (1n << 53n) + 1n;
for (const display of [false, true]) {
  for (const [name, fields, reason, loss] of [
    ['healthy', {}, null, 0n],
    ['offsetting stream totals', {adc_items_produced: 3n, gpio_items_produced: 3n}, /GPIO.*items/i, null],
    ['DMA fault', {diagnostic_validity: 1n << 30n, adc_dma_error_events: 1n}, /adc_dma_error_events/, 0n],
    ['impossible drops', {gpio_frames_dropped: 1n, gpio_items_dropped: 4n}, /GPIO.*drop/i, null],
    ['parser fault', {diagnostic_validity: 1n << 26n, parser_errors: 1n}, /parser_errors=1/, 0n],
    ['frame undercount', {adc_frames_produced: 0n}, /ADC.*frames/i, null],
    ['frame drop exceeds deficit', {gpio_frames_dropped: 1n}, /GPIO.*drop/i, null],
    ['item drop exceeds deficit', {adc_items_dropped: 1n}, /ADC.*drop/i, null],
    ['missing tail', {gpio_frames_produced: 2n, gpio_items_produced: 8n,
      gpio_frames_dropped: 1n, gpio_items_dropped: 4n}, /gpio/i, 4n],
    ['large deficit', {adc_frames_produced: large + 1n, adc_items_produced: large + 2n}, /adc/i, large],
    ['throughput and peaks', {diagnostic_validity: (1n << 14n) | (1n << 28n),
      adc_wire_bytes_transmitted: large, packet_ready_high_water: 1n}, null, 0n],
  ]) {
    test('final STATUS with display ' + display + ': ' + name, async t => {
      const {device} = new SimulatedUSB(experiment, manifest);
      // Deliver exactly one batch regardless of worker scheduling.
      const produce = device.produce.bind(device);
      device.produce = () => { if (!device.batch) produce(); };
      const read = device.transferIn.bind(device);
      let injected = false, interruption;
      device.transferIn = async (...args) => {
        const result = await read(...args);
        if (!result.data) return result;
        const bytes = new Uint8Array(result.data.buffer, result.data.byteOffset, result.data.byteLength);
        if (record('header', bytes).kind === v.FrameKind.GET_STATUS_RESPONSE && !device.started) {
          writeFields(bytes, 'status_response', v.layouts.header.size, fields);
          sealFrame(bytes);
          injected = true;
        }
        return result;
      };
      const interrupt = error => { interruption = error; };
      const session = new VendorSession(device, experiment, interrupt);
      await session.open();
      const capture = new Acquisition(session, interrupt, {}, makeWorker);
      t.after(() => capture.close());
      await capture.identify();
      const report = beginEvidence(capture, 0, display, {backend: 'fixture-webusb'}, {}, experiment, {});
      await capture.start(0, display);
      const final = await capture.stop().catch(error => {
        assert.equal(error, interruption);
        return error.snapshot;
      });
      await capture.close();
      assert.ok(injected);
      assert.equal(session.pending.size, 0);
      finishEvidence(report, capture, final, capture.finalStatus, !interruption, interruption?.message, true);
      const c = JSON.parse(exactJSON(report)).cases[0];
      assert.equal(report.passed, !reason);
      assert.equal(c.passed, report.passed);
      assert.equal(c.received_items, '6');
      assert.equal(c.checksum_errors, 0);
      assert.equal(c.final_state, loss === null ? 'INTERRUPTED' : 'STOPPED');
      assert.equal(c.missing_items, loss?.toString() ?? null);
      if (reason) assert.match(c.error, reason);
      else assert.equal(c.error, null);
      if (loss === null) assert.equal(c.observed_missing_items, '0');
      else {
        assert.equal(c.firmware_status.adc_codec_work_ticks, null);
        for (const [key, value] of Object.entries(fields)) assert.equal(c.firmware_status[key], String(value));
      }
    });
  }
}

for (const scenario of ['healthy', 'full-speed', 'malformed', 'slow-consumer', 'lease-loss', 'disconnect']) {
  test('fixture acquisition and export: ' + scenario, {timeout: 5000}, async t => {
    const usb = new SimulatedUSB(experiment, manifest, scenario);
    const device = (await usb.getDevices())[0];
    let interrupt;
    const failure = new Promise(resolve => { interrupt = resolve; });
    usb.addEventListener('disconnect', () => interrupt(new Error('unplugged')));
    const session = new VendorSession(device, experiment, interrupt);
    await session.open();
    const capture = new Acquisition(session, interrupt, {depth: 4, transferBytes: 512}, makeWorker);
    t.after(() => capture.close().catch(error => {
      if (scenario !== 'disconnect') throw error;
    }));
    await capture.identify();
    assert.equal(capture.configurations.length, 1);
    assert.equal(session.endpoints.packetSize, scenario === 'full-speed' ? 64 : 512);
    const report = beginEvidence(capture, 0, true, {backend: 'fixture-webusb', scenario},
      {}, experiment, {userAgent: 'test', platform: 'test'});
    await capture.start(0, true);
    if (['lease-loss', 'disconnect'].includes(scenario)) {
      assert.match((await failure).message, /USB lease lost|unplugged/);
      const partial = finishEvidence(report, capture, null, null, false, 'interrupted', false);
      assert.equal(partial.passed, false);
      assert.equal(partial.cases[0].missing_items, null);
      assert.equal(partial.cases[0].received_items, null);
      return;
    }
    let live;
    do {
      await new Promise(resolve => setTimeout(resolve, 10));
      live = await capture.snapshot();
    } while (live.items < 20n);
    assert.deepEqual([...live.words.slice(0, 4)], [0, 255, 0, 255]);
    const final = await capture.stop();
    const status = capture.finalStatus;
    assert.equal(final.items + final.loss, status.gpio_items_produced + status.adc_items_produced);
    await capture.close();
    finishEvidence(report, capture, final, status, true, '', true);
    const c = JSON.parse(exactJSON(report)).cases[0];
    assert.equal(report.evidence_kind, 'simulation');
    assert.equal(report.usb_speed, null);
    assert.equal(c.firmware_status.adc_codec_work_ticks, null);
    assert.equal(c.status_latency_ms >= 0 && c.stop_latency_ms >= c.status_latency_ms, true);
    assert.equal(c.checksum_errors, Number(scenario === 'malformed'));
    assert.equal(c.wire_bytes_per_s > c.decoded_bytes_per_s && c.decoded_bytes_per_s > 0, true);
    assert.equal(c.block_queue_high_water > 0 && c.block_queue_high_water <= 4, true);
    assert.equal(c.host_queue_high_water_bytes > 0 && c.host_queue_high_water_bytes <= 2048, true);
    assert.equal(report.passed, ['healthy', 'full-speed'].includes(scenario));
    if (scenario === 'slow-consumer') {
      assert.ok(final.loss > 0n && final.sequences > 0n);
      assert.equal(final.loss, status.gpio_items_dropped + status.adc_items_dropped);
    }
    if (scenario === 'malformed') assert.equal(final.loss, 4n);
    if (scenario === 'healthy') {
      const physical = beginEvidence(capture, 0, true, {backend: 'webusb', scenario: null},
        {}, experiment, {userAgent: 'test'});
      assert.equal(physical.evidence_kind, 'physical');
      assert.equal(physical.simulator_build_id, null);
      const reopened = new VendorSession(device, experiment, assert.fail);
      await reopened.open();
      const replay = new Acquisition(reopened, assert.fail, {}, makeWorker);
      try {
        await replay.identify();
        await replay.start(0, true);
        const again = await replay.stop();
        assert.deepEqual([...again.words.slice(0, 4)], [...final.words.slice(0, 4)]);
        assert.equal(reopened.token, report.cases[0].session_generation + 1);
      } finally { await replay.close(); }
    }
  });
}

for (const [scenario, path] of [
  ['healthy', 'DIRECT'], ['carrier-buffered', 'BUFFERED'], ['carrier-legacy', null],
]) {
  for (const preflight of [true, false]) {
    test(`carrier ${scenario}, idle discovery ${preflight}`, async t => {
      const {device} = new SimulatedUSB(experiment, manifest, scenario);
      const requests = [];
      const write = device.transferOut.bind(device);
      device.transferOut = (ep, bytes) => {
        const {kind} = decode(bytes).header;
        if (kind === v.CommandKind.GET_CARRIER) requests.push(device.started);
        return write(ep, bytes);
      };
      const session = new VendorSession(device, experiment, assert.fail);
      await session.open();
      const capture = new Acquisition(session, assert.fail, {}, makeWorker);
      t.after(() => capture.close());
      await capture.identify();
      const expected = path && {mode: 'AUTO', path, probe: path === 'DIRECT' ? 'NO_MATCH' : 'MATCH', fault: 'NONE'};
      if (preflight) assert.deepEqual(await capture.carrier(), expected);
      const report = beginEvidence(capture, 0, false, {backend: 'fixture-webusb'}, {}, experiment, {});
      await capture.start(0, false);
      const before = await capture.snapshot();
      const reading = capture.carrier();
      await assert.rejects(capture.status(), /Command pending/);
      assert.deepEqual(await reading, preflight ? expected : undefined);
      assert.deepEqual(requests, preflight ? (path ? [false, true] : [false]) : []);
      device.produce();
      assert.equal((await capture.status()).run_id, before.runId);
      const after = await capture.stop();
      assert.ok(after.items > before.items);
      assert.equal(after.runId, before.runId);
      await capture.close();
      finishEvidence(report, capture, after, capture.finalStatus, true, '', true);
      assert.equal(report.passed, true, report.cases[0].error);
    });
  }
}

// Force the original live request despite discovery. An exact legacy reply
// is understood, but its firmware parser error must still fail the export.
for (const display of [false, true]) {
  test('legacy live wire request fails export with display ' + display, async t => {
    const {device} = new SimulatedUSB(experiment, manifest);
    const session = new VendorSession(device, experiment, assert.fail);
    await session.open();
    const capture = new Acquisition(session, assert.fail, {}, makeWorker);
    t.after(() => capture.close());
    await capture.identify();
    assert.equal((await capture.carrier()).path, 'DIRECT');
    const report = beginEvidence(capture, 0, display, {backend: 'fixture-webusb'}, {}, experiment, {});
    await capture.start(0, display);
    device.scenario = 'carrier-legacy';
    assert.equal(await capture.carrier(), null);
    assert.equal((await capture.status()).parser_errors, 1n);
    assert.equal(await capture.carrier(), null);
    const final = await capture.stop();
    await capture.close();
    finishEvidence(report, capture, final, capture.finalStatus, true, '', true);
    assert.equal(final.runId, 1);
    assert.equal(final.errors, 0);
    assert.equal(report.passed, false);
    assert.equal(report.cases[0].error, 'parser_errors=1');
  });
}

for (const [name, source, header, fields, pattern] of [
  ['stale ID', 'get_carrier-unsupported', {request_id: 55}, {}, /Uncorrelated/],
  ['wrong rejection', 'get_carrier-unsupported', {}, {rejected_kind: v.CommandKind.INFO}, /Uncorrelated/],
  ['stale BUSY', 'get_carrier-unsupported', {run_id: 2}, {error_code: v.ErrorCode.BUSY}, /run mismatch/],
  ['invalid error code', 'get_carrier-unsupported', {}, {error_code: 65535}, /invalid carrier error/i],
  ['invalid flags', 'get_carrier-unsupported', {flags: 0}, {}, /Invalid control header/],
  ['generic BUSY', 'get_carrier-unsupported', {}, {error_code: v.ErrorCode.BUSY}, /BUSY/],
  ['typed unknown', 'get_settings-error', {kind: v.FrameKind.GET_CARRIER_RESPONSE}, {error_code: v.ErrorCode.UNKNOWN_FRAME_KIND}, /UNKNOWN_FRAME_KIND/],
  ['stale run', 'get_carrier-response', {run_id: 9}, {}, /run mismatch/],
  ['unknown mode', 'get_carrier-response', {}, {mode: 3}, /carrier/i],
  ['unknown path', 'get_carrier-response', {}, {path: 3}, /carrier/i],
  ['unknown probe', 'get_carrier-response', {}, {probe: 5}, /carrier/i],
  ['unknown fault', 'get_carrier-response', {}, {fault: 4}, /carrier/i],
  ['direct fault', 'get_carrier-response', {}, {path: 1, probe: 1}, /carrier/i],
  ['bare match', 'get_carrier-response', {}, {mode: 2}, /carrier/i],
  ['strict direct', 'get_carrier-response', {}, {mode: 1, path: 1, probe: 2, fault: 0}, /carrier/i],
]) {
  test('reject carrier reply with ' + name, async t => {
    let preflight = true;
    const {session} = replay({carrierReply(request_id) {
      if (preflight) {
        preflight = false;
        return edit('get_carrier-response', d => d.setUint32(v.layouts.header.fields.request_id[1], request_id, true));
      }
      const bytes = fixture(source);
      writeFields(bytes, 'header', 0, {request_id, run_id: 1, ...header});
      const layout = source === 'get_carrier-unsupported' ? 'error_response' : 'carrier_response';
      writeFields(bytes, layout, v.layouts.header.size, fields);
      return sealFrame(bytes);
    }});
    const capture = new Acquisition(session, () => {}, {}, makeWorker);
    t.after(() => capture.close());
    await capture.identify();
    await capture.carrier();
    await capture.start(0, false);
    await assert.rejects(capture.carrier(), pattern);
    if (name === 'generic BUSY' || name === 'typed unknown') {
      assert.equal((await capture.snapshot()).runId, 1);
      assert.equal((await capture.stop()).items, 10n);
    } else assert.equal(capture.closed, true);
  });
}

function busyCarrier(request_id) {
  const bytes = fixture('get_carrier-unsupported');
  writeFields(bytes, 'header', 0, {request_id});
  writeFields(bytes, 'error_response', v.layouts.header.size, {error_code: v.ErrorCode.BUSY});
  return sealFrame(bytes);
}

test('a rejected idle query does not establish live support', async t => {
  const {session, requests} = replay({carrierReply: busyCarrier});
  const capture = new Acquisition(session, assert.fail, {}, makeWorker);
  t.after(() => capture.close());
  await capture.identify();
  await assert.rejects(capture.carrier(), /BUSY/);
  await capture.start(0, true);
  assert.equal(await capture.carrier(), undefined);
  assert.equal(requests.filter(name => name === 'GET_CARRIER').length, 1);
  await capture.stop();
});

test('matched rejection cannot hide a short carrier OUT', async t => {
  const {session} = replay({carrierReply: busyCarrier});
  const capture = new Acquisition(session, () => {}, {}, makeWorker);
  t.after(() => capture.close());
  await capture.identify();
  const write = session.device.transferOut;
  session.device.transferOut = async (...args) => ({...await write(...args), bytesWritten: 0});
  await assert.rejects(capture.carrier(), /Incomplete bulk OUT/);
  assert.equal(capture.closed, true);
});

test('carrier prefix, reserved bytes, flags and size must match the generated layout', () => {
  for (const bytes of [
    edit('get_carrier-response', d => d.setUint8(v.layouts.header.size + 1, 1)),
    edit('get_carrier-unsupported', d => d.setUint8(v.layouts.header.size + 5, 1)),
    edit('get_carrier-response', d => d.setUint16(v.layouts.header.fields.flags[1], v.FrameFlag.RESPONSE_ERROR, true)),
    edit('get_carrier-response', d => d.setUint32(v.layouts.header.fields.payload_length[1], 7, true)),
  ]) {
    const parser = new FrameParser();
    parser.push(bytes, assert.fail);
    assert.equal(parser.errors, 1);
  }
});

async function fixtureWire(t, scenario) {
  const {device} = new SimulatedUSB(experiment, manifest, scenario);
  const session = await new VendorSession(device, experiment, assert.fail).open();
  t.after(() => session.close());
  // Produce exactly one batch on each accepted START.
  const produce = device.produce.bind(device);
  device.produce = () => { if (!device.batch) produce(); };
  const read = async () => {
    const {data} = await device.transferIn(session.endpoints.in, 8192);
    return decode(new Uint8Array(data.buffer, data.byteOffset, data.byteLength));
  };
  let id = 0;
  const send = async (kind, run, error = v.ErrorCode.OK, payload) => {
    await device.transferOut(session.endpoints.out, command(kind, ++id, payload));
    const {header, fields} = await read();
    assert.deepEqual([header.kind, header.request_id, header.run_id, fields.error_code],
      [kind | 128, id, run, error]);
    return fields;
  };
  return {device, send, read, session};
}

test('page zero fixture refuses all four hardware ADC + GPIO8 pairs and keeps standalone START', async t => {
  const {send, read} = await fixtureWire(t, 'experimental-rates');
  const k = v.CommandKind;
  const id = v.RateProfile.ADC_1MHZ_GPIO_4MHZ;
  const page = await send(k.GET_CAPABILITIES, 0, v.ErrorCode.OK, Uint8Array.of(id));
  assert.equal(page.configuration_count, 28);
  await send(k.CONFIGURE, 0, v.ErrorCode.OK, page.defaults);
  for (const gpio_policy of Object.values(v.GpioPolicy)) {
    for (const adc_policy of Object.values(v.AdcPolicy)) {
      const raw = page.defaults.slice();
      writeFields(raw, 'settings', 0, {stream_mask: v.StreamMask.GPIO | v.StreamMask.ADC, gpio_policy, adc_policy});
      await send(k.CONFIGURE, 0, v.ErrorCode.UNSUPPORTED_CONFIGURATION, raw);
    }
  }
  assert.deepEqual((await send(k.START, 1)).settings, page.defaults);
  assert.equal((await read()).header.kind, v.FrameKind.GPIO_DATA);
  await send(k.STOP, 1);
});

test('failed arm holds STATUS until verified recovery', async t => {
  const {device, send, read, session} = await fixtureWire(t, 'healthy');
  const k = v.CommandKind;
  await send(k.START, 1);
  assert.equal((await read()).header.run_id, 1);
  // The final data frame precedes STOP on the bulk pipe. Its outstanding
  // bytes count at dispatch even though the host reads them before the reply.
  await device.transferOut(session.endpoints.out, command(k.STOP, 100));
  assert.equal((await read()).header.run_id, 1);
  const stop = await read();
  assert.deepEqual([stop.header.request_id, stop.fields.state, stop.fields.pending_frames],
    [100, v.DeviceState.DRAINING, 1]);
  const prior = await send(k.GET_STATUS, 1);
  assert.deepEqual([prior.state, prior.pending_frames, prior.adc_frames_produced, prior.gpio_frames_produced],
    [v.DeviceState.STOPPED, 0, 1n, 1n]);
  device.setArmFailure(true);
  for (const kind of [k.START, k.GET_STATUS, k.STOP]) await send(kind, 1, v.ErrorCode.INTERNAL_ERROR);
  await send(k.START, 1, v.ErrorCode.BUSY);
  await send(k.CONFIGURE, 1, v.ErrorCode.BUSY, device.bootSettings);
  device.setArmFailure(false);
  assert.deepEqual(await send(k.GET_STATUS, 1), prior);
  await send(k.START, 2);
  const next = await read();
  assert.deepEqual([next.header.run_id, next.header.sequence], [2, 0]);
});

for (const width of [8, 16]) {
  for (const scenario of ['carrier-fault', 'carrier-unavailable']) {
    test(`GPIO${width} ${scenario} preserves the ADC epoch`, async t => {
      const {device, send, read} = await fixtureWire(t, scenario);
      const unavailable = scenario === 'carrier-unavailable';
      const k = v.CommandKind;
      const configure = (mask, run) => {
        const settings = v.SELECTABLE_CONFIGURATIONS.map(raw => Buffer.from(raw, 'hex')).find(bytes => {
          const s = record('settings', bytes);
          return s.gpio_width_bits === width && s.stream_mask === mask && s.source === v.Source.HARDWARE;
        });
        return send(k.CONFIGURE, run, v.ErrorCode.OK, settings);
      };
      await configure(v.StreamMask.ADC, 0);
      await send(k.START, 1);
      assert.equal((await read()).header.run_id, 1);
      await send(k.STOP, 1);
      const prior = await send(k.GET_STATUS, 1);
      assert.deepEqual([prior.state, prior.pending_frames, prior.adc_frames_produced],
        [v.DeviceState.STOPPED, 0, 1n]);
      for (const mask of [v.StreamMask.GPIO, v.StreamMask.GPIO | v.StreamMask.ADC]) {
        await configure(mask, 1);
        await send(k.START, 1, v.ErrorCode.BUSY);
        await send(k.STOP, 1);
        const carrier = await send(k.GET_CARRIER, 1);
        assert.deepEqual([carrier.path, carrier.fault], unavailable
          ? [v.CarrierPath.UNAVAILABLE, v.CarrierFault.NONE] : [v.CarrierPath.BUFFERED, v.CarrierFault.DIR]);
        assert.deepEqual(await send(k.GET_STATUS, 1), prior);
      }
      await configure(v.StreamMask.ADC, 1);
      await send(k.START, 2);
      const next = await read();
      assert.deepEqual([next.header.run_id, next.header.sequence], [2, 0]);
      await send(k.STOP, 2);
      assert.equal((await send(k.GET_STATUS, 2)).adc_frames_produced, 1n);
      device.reboot();
      assert.equal((await send(k.GET_CARRIER, 0)).fault, v.CarrierFault.NONE);
      await configure(v.StreamMask.GPIO, 0);
      await send(k.START, unavailable ? 0 : 1, unavailable ? v.ErrorCode.BUSY : v.ErrorCode.OK);
    });
  }
}

test('dormant timing records grant no selectable page', () => {
  for (let page = 6; page <= 10; ++page) {
    const hz = (page - 4) * 4000000, unit = Number(page > 6), period = 1 - unit;
    assert.deepEqual(gpioSpan(page, hz, unit, period, 4032n, 4032),
      {end: 8064n, duration: [4032n, BigInt(hz)]});
    assert.throws(() => gpioSpan(page, hz, period, unit, 0n, 1));
    assert.throws(() => gpioSpan(page, hz, unit, period, (1n << 64n) - 1n, 1));
    if (page > 6) assert.throws(() => command(v.CommandKind.GET_CAPABILITIES, 1, Uint8Array.of(page)));
  }
});

test('reject rate selectors before conversion to a byte or transport access', async () => {
  for (const page of [false, -256, 6.5, 7, 256, 262]) {
    await assert.rejects(new Capture(null).identify(page), /Unknown rate page/);
  }
});

test('refuse packed input before CONFIGURE and indexed page discovery', () => {
  assert.throws(() => command(v.CommandKind.CONFIGURE, 1, Uint8Array.from([2,0,1,3,1,6,0,4,0,0,12,0,64,66,15,0,0,18,122,0])), /Packed GPIO4/);
  assert.throws(() => command(v.CommandKind.GET_CAPABILITIES, 2, Uint8Array.of(10)), /Invalid/);
});
