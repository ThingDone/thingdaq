import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { availableUSB, chooseDevice, VendorSession } from '../public/usb.js';

const experiment = JSON.parse(readFileSync(new URL('../../experiments/composite-usb.json', import.meta.url)));
function rig() {
  const calls = [];
  const alt = {alternateSetting: 0, interfaceClass: 255, interfaceSubclass: 0, interfaceProtocol: 0,
    endpoints: ['in', 'out'].map(direction => ({direction, type: 'bulk', endpointNumber: 5, packetSize: 64}))};
  const configuration = {configurationValue: 1, interfaces: [{interfaceNumber: 2, alternates: [alt]}]};
  const device = {
    vendorId: 5824, productId: 1266, configurations: [configuration], configuration,
    async open() { this.opened = true; }, async close() { this.opened = false; },
    async selectConfiguration(n) { calls.push(['select', n]); this.configuration = configuration; },
    async claimInterface(n) { calls.push(['claim', n]); }, async releaseInterface(n) { calls.push(['release', n]); },
    async controlTransferIn(setup, size) {
      assert.equal(setup.index, 2);
      assert.equal(size, 8);
      calls.push([setup.request, setup.value]);
      const data = new DataView(new ArrayBuffer(8));
      data.setUint8(0, 1);
      data.setUint8(1, setup.request === 0x31 || setup.request === 0x32 ? 1 : 0);
      data.setUint16(2, setup.value, true);
      data.setUint16(4, setup.value - data.getUint8(1), true);
      return {status: 'ok', data};
    }
  };
  return {session: new VendorSession(device, experiment, assert.fail), device, calls, alt};
}

test('claims only Interface 2, honors active configuration, confirms and releases generation', async () => {
  const {session, calls} = rig();
  await session.open();
  assert.deepEqual(session.endpoints, {in: 5, out: 5, packetSize: 64});
  await session.close();
  await session.close();
  assert.deepEqual(calls, [['claim', 2], [0x30, 0], [0x31, 1], [0x33, 1], ['release', 2]]);
});

test('selects configuration only for unconfigured devices and rejects malformed descriptors', async () => {
  const {session, device, calls} = rig();
  device.configuration = null;
  await session.open(); await session.close();
  assert.deepEqual(calls[0], ['select', 1]);
  const bad = rig();
  bad.alt.endpoints[0].endpointNumber = 0x85;
  await assert.rejects(bad.session.open(), /descriptor/);
  assert.equal(bad.device.opened, false);
  assert.deepEqual(bad.calls, []);
});

test('stalled, malformed and truncated EP0 reads release claims without closing unconfirmed tokens', async () => {
  for (const reply of [{status: 'stall'}, {status: 'ok', data: new DataView(new ArrayBuffer(7))},
                       {status: 'ok', data: new DataView(new ArrayBuffer(8))}]) {
    const {session, device, calls} = rig();
    device.controlTransferIn = async () => reply;
    await assert.rejects(session.open(), /stall|Short|Malformed/);
    assert.deepEqual(calls, [['claim', 2], ['release', 2]]);
  }
});

test('reports unavailable API, insecure pages, cancelled chooser and permission denial', async () => {
  assert.throws(() => availableUSB({}), /localhost/);
  assert.throws(() => availableUSB({isSecureContext: true, navigator: {}}), /support/);
  for (const [name, detail] of [['NotFoundError', /cancelled/], ['SecurityError', /denied/]]) {
    const usb = {requestDevice(options) {
      assert.deepEqual(options.filters, [{vendorId: 5824, productId: 1266}]);
      throw new DOMException('', name);
    }};
    await assert.rejects(chooseDevice(usb, experiment.usb_descriptors), detail);
  }
});

test('a busy firmware generation is neither adopted nor closed', async () => {
  const {session, device, calls} = rig();
  const control = device.controlTransferIn;
  device.controlTransferIn = async (setup, size) => {
    const reply = await control(setup, size);
    reply.data.setUint8(1, 1);
    reply.data.setUint16(2, 7, true);
    reply.data.setUint16(4, 6, true);
    return reply;
  };
  await assert.rejects(session.open(), /busy/);
  assert.deepEqual(calls, [['claim', 2], [0x30, 0], ['release', 2]]);
});

test('a late keepalive completion after CLOSE cannot interrupt the next session', async () => {
  const {session, device} = rig();
  session.lease = {...session.lease, host_keepalive_ms: 1};
  const control = device.controlTransferIn;
  let started, finish;
  const renewal = new Promise(resolve => { started = resolve; });
  device.controlTransferIn = async (setup, size) => {
    if (setup.request !== 0x32) return control(setup, size);
    assert.equal(setup.value, 1);
    started();
    return new Promise(resolve => { finish = resolve; });
  };
  await session.open();
  await renewal;
  const closing = session.close();
  await assert.rejects(new VendorSession(device, experiment, assert.fail).open(), /cleanup pending/);
  finish({status: 'stall'});
  await closing;
  await new Promise(resolve => setImmediate(resolve));
});

test('a keepalive delivered after the lease window interrupts even if firmware replied OK', async () => {
  const {session, device} = rig();
  session.lease = {...session.lease, host_keepalive_ms: 1};
  const control = device.controlTransferIn;
  device.controlTransferIn = async (setup, size) => {
    const reply = await control(setup, size);
    if (setup.request === 0x32) session.wallRenewed -= session.lease.lease_ms;
    return reply;
  };
  const interrupted = new Promise(resolve => { session.interrupted = resolve; });
  await session.open();
  assert.match((await interrupted).message, /lease expired/);
  await session.close();
});

test('unsettled transfers survive the close deadline and exclude reuse until observed', async () => {
  const {session, device} = rig();
  await session.open();
  let rejectRead;
  session.track(new Promise((_, reject) => { rejectRead = reject; }));
  await assert.rejects(session.close(), /outcomes remain unconfirmed/);
  const next = new VendorSession(device, experiment, assert.fail);
  await assert.rejects(next.open(), /cleanup pending/);
  rejectRead(new Error('Late read rejection'));
  await new Promise(resolve => setImmediate(resolve));
  await next.open();
  await next.close();
});
