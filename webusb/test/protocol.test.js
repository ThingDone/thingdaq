import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import * as v from '../public/generated-v3.js';
import { FrameParser, adler32, command, exactJSON, hex } from '../public/protocol.js';
import { Capture, advertised } from '../public/capture.js';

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

function decode(bytes) {
  const frames = [];
  const parser = new FrameParser();
  parser.push(bytes, frame => frames.push(frame));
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
function replay(wrongId = false) {
  let deliver, stopped = false;
  const requests = [];
  const h = v.layouts.header;
  const queue = [];
  function send(bytes) {
    if (deliver) { const resolve = deliver; deliver = null; resolve(bytes); }
    else queue.push(bytes);
  }
  const device = {
    async transferIn(ep) {
      assert.equal(ep, 5);
      const bytes = queue.shift() ?? await new Promise(resolve => { deliver = resolve; });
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
          d.setBigUint64(h.size + v.layouts.status_response.fields.gpio_items_produced[1], 10n, true);
          d.setBigUint64(h.size + v.layouts.status_response.fields.adc_items_produced[1], 2n, true);
        }
      }));
      if (name === 'START') parts.push(fixture('gpio8-raw'), fixture('adc-pack12'));
      if (name === 'STOP') parts.push(edit('gpio8-raw', d => {
        d.setUint32(h.fields.sequence[1], 2, true);
        d.setUint16(h.fields.flags[1], v.FrameFlag.GAP_BEFORE, true);
        d.setBigUint64(h.fields.first_sample_ticks[1], 6n * 8n, true);
      }));
      send(Buffer.concat(parts));
      return {status: 'ok', bytesWritten: bytes.length};
    }
  };
  const session = {device, endpoints: {in: 5, out: 5}, close: async () => send(Buffer.alloc(0))};
  return {session, requests};
}

test('bulk command correlation preserves coalesced START samples and drains STOP to final STATUS', async () => {
  const {session, requests} = replay();
  const capture = new Capture(session, assert.fail, assert.fail);
  const blocks = [];
  try {
    await capture.identify();
    assert.match(capture.identity, /SIM-V3-0001/);
    await capture.start(0, block => blocks.push(block));
    await capture.stop();
    assert.deepEqual(blocks.map(b => b.items), [4, 2, 4, 0]);
    assert.equal(blocks.at(-1).loss, 2n);
    assert.equal(blocks.at(-1).sequences, 1n);
    assert.equal(capture.finalStatus.pending_frames, 0);
    assert.deepEqual(requests, ['INFO', 'GET_CAPABILITIES', 'CONFIGURE', 'START', 'STOP', 'GET_STATUS']);
  } finally { await capture.close(); }
});

test('the wrong response ID interrupts discovery', async () => {
  const {session} = replay(true);
  let interruption;
  const capture = new Capture(session, e => { interruption = e; }, assert.fail);
  try {
    await assert.rejects(capture.identify(), /Uncorrelated/);
    assert.match(interruption.message, /Uncorrelated/);
  } finally { await capture.close(); }
});
