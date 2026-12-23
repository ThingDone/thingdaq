// Offline release-grader fixture. Drive the production page and worker with a
// SimulatedUSB copy, including the physical-only EP0 and CDC observations.
import { readFileSync, readdirSync } from 'node:fs';
import { makeWorker } from './worker-thread.js';
import { setImmediate } from 'node:timers/promises';
import { collect } from '../public/benchmark.js';
import { SimulatedUSB } from '../public/simulation.js';
import { record, writeFields, sealFrame, unhex } from '../public/protocol.js';
import { CommandKind, DeviceState, extensionPlan, layouts } from '../public/generated-v3.js';

const {req, diagnostic} = JSON.parse(readFileSync(0, 'utf8'));
const experiment = JSON.parse(readFileSync(new URL('../../experiments/composite-usb.json', import.meta.url)));
const root = new URL('../../protocol/fixtures-v3/', import.meta.url);
const manifest = Object.fromEntries(readdirSync(root).filter(f => f.endsWith('.bin'))
  .map(f => [f, readFileSync(new URL(f, root)).toString('hex')]));
const usb = new SimulatedUSB(experiment, manifest, 'healthy', req.case.v3_settings_hex);
const d = usb.device;
d.serialNumber = req.hardware_serial;
const ascii = s => new TextEncoder().encode(s.padEnd(32, '\0'));
const info = d.fixtures.get('info-response.bin');
writeFields(info, 'info_response', layouts.header.size, {
  simulated: 0, hardware_serial: ascii(d.serialNumber), build_id: ascii(req.build.build_id),
});
sealFrame(info);

// Replay full GPIO8 frames without waiting 15 seconds for wall time.
const size = extensionPlan.firmware_page_bytes;
const frame = new Uint8Array(size + extensionPlan.frame_overhead_bytes);
frame.set(d.fixtures.get('gpio8-raw.bin'));
writeFields(frame, 'header', 0, {item_count: size, total_length: frame.length, payload_length: layouts.data_prefix.size + size});
writeFields(frame, 'data_prefix', layouts.header.size, {decoded_bytes: size});
d.fixtures.set('gpio8-raw.bin', frame);
const produce = d.produce.bind(d);
d.produce = () => {};
const send = d.transferOut.bind(d);
let seconds = 0;
d.transferOut = async (ep, bytes) => {
  const {kind} = record('header', bytes);
  // Complete one additional data frame between the end snapshot and STOP.
  if (kind === CommandKind.STOP) produce();
  const status = kind === CommandKind.GET_STATUS;
  if (status && d.started) {
    seconds += seconds ? req.duration : req.warmup_seconds;
    const target = Math.ceil(seconds * 8e6 / d.gpioPeriod / size);
    while (d.batch < target) {
      if (d.reads.length) produce();
      else await setImmediate();
    }
  }
  if (status) {
    const items = BigInt(d.batch * size);
    writeFields(d.fixtures.get('get_status-response.bin'), 'status_response', layouts.header.size, {
      diagnostic_validity: (1n << 37n) - 1n, gpio_logical_bytes_transmitted: items,
      gpio_encoded_bytes_transmitted: items, gpio_wire_bytes_transmitted: BigInt(d.batch * frame.length),
      gpio_items_per_frame: BigInt(size), gpio_max_frame_bytes: BigInt(frame.length),
    });
  }
  return send(ep, bytes);
};
const control = d.controlTransferIn.bind(d);
d.controlTransferIn = async (setup, length) => {
  if (setup.request === req.diagnostic_request.code)
    return {status: 'ok', data: new DataView(unhex(diagnostic).buffer)};
  const web = experiment.usb_descriptors.webusb;
  if (setup.request === web.vendor_code && setup.recipient === 'device' &&
      setup.index === web.get_url_index && setup.value === web.landing_page_index) {
    const url = new TextEncoder().encode('daq.thingdone.com/app/');
    return {status: 'ok', data: new DataView(Uint8Array.of(3 + url.length, 3, 1, ...url).buffer)};
  }
  return control(setup, length);
};
globalThis.window = {
  isSecureContext: true, navigator: {usb},
  benchmarkProcessStats: async () => ({throttled_periods: 0}),
  benchmarkCdcStatus: async () => {
    if (!d.started || !d.active) throw new Error('CDC outside active acquisition');
    return {hardware_serial: d.serialNumber, build_id: req.build.build_id, simulated: false,
      status: {run_id: d.runId, state: DeviceState.RUNNING}};
  },
};
globalThis.document = {createElement: () => ({remove() {}})};
globalThis.fetch = async path => ({json: async () => path === '/experiment.json' ? experiment : {source_sha256: req.page_sha256}});
globalThis.Worker = makeWorker;
const raw = await collect({...req, warmup_seconds: 0, duration: 0});
process.stdout.write(JSON.stringify(raw));
