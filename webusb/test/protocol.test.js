import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import * as v from '../public/generated-v3.js';
import { FrameParser, adler32, command, exactJSON, hex } from '../public/protocol.js';
import { Worker } from 'node:worker_threads';
import { advertised } from '../public/capture.js';
import { SimulatedUSB } from '../public/simulation.js';
import { VendorSession } from '../public/usb.js';
import { beginEvidence, finishEvidence } from '../public/evidence.js';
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
function makeWorker() {
  const worker = new Worker(new URL('./worker-thread.js', import.meta.url));
  worker.on('message', data => worker.onmessage({data}));
  worker.on('error', error => worker.onerror(error));
  return worker;
}

function replay({wrongId = false, extraFrames = 0} = {}) {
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
          d.setBigUint64(h.size + v.layouts.status_response.fields.gpio_items_produced[1], BigInt(10 + 4 * extraFrames), true);
          d.setBigUint64(h.size + v.layouts.status_response.fields.adc_items_produced[1], 2n, true);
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
      assert.equal(capture.finalStatus.pending_frames, 0);
      assert.deepEqual(requests, ['INFO', 'GET_CAPABILITIES', 'CONFIGURE', 'GET_SETTINGS', 'START', 'STOP', 'GET_STATUS']);
    } finally { await capture.close(); }
  });
}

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
