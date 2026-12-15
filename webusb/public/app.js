import { availableUSB, chooseDevice, matches, VendorSession } from './usb.js';
import { RateProfile } from './generated-v3.js';
import { CarrierRejected } from './capture.js';
import { Acquisition } from './acquisition.js';
import { exactJSON } from './protocol.js';
import { SimulatedUSB, scenarios } from './simulation.js';
import { beginEvidence, finishEvidence, observations } from './evidence.js';
import { drawWaveform } from './waveform.js';

const el = Object.fromEntries([...document.querySelectorAll('[id]')].map(node => [node.id, node]));
let client, running = false, busy = false, generation = 0;
let timer, polling = false, experiment, usb, permitted = [], openingDevice, opening;
let operationId = 0, provenance, manifest, sessionOrigin, activeReport, lastReport, latest, lastStatus;
const testScenario = new URLSearchParams(location.search).get('simulate');
const show = n => n == null ? '—' : String(Math.round(Number(n)));

async function json(path) {
  const result = await fetch(path, {cache: 'no-store'});
  if (!result.ok) throw new Error('Cannot load ' + path);
  return result.json();
}

function controls(state) {
  el.state.textContent = state;
  el.connect.disabled = busy || !!client || !usb;
  el.disconnect.disabled = busy || !client;
  el.start.disabled = busy || !client || running || !client.configurations.length;
  el.stop.disabled = busy || !running;
  el.carrier.disabled = busy || !client?.carrier;
  el.status.disabled = busy || !client?.status;
  el.config.disabled = busy || !client || running;
  el.mode.disabled = busy || testScenario !== null;
  el.scenario.disabled = busy || !!client || testScenario !== null;
  el.export.disabled = !lastReport;
  el.profile.disabled = el.depth.disabled = el.size.disabled = busy || !!client;
  el.display.disabled = busy || running;
}

function reset() {
  el.plot.hidden = !el.display.checked;
  el.items.textContent = el.loss.textContent = el.errors.textContent = el.sequences.textContent = '—';
  el.snapshot.textContent = '';
  for (const node of [el.rate, el.wire, el.decoded, el.requested, el.applied, el.checksums, el.readPeak, el.queuePeak, el.latency]) node.textContent = '—';
  if (el.display.checked) drawWaveform(el.wave);
}

async function disconnect(state = 'Disconnected', reason, cleanStop = false) {
  generation++;
  clearInterval(timer);
  const previous = client, report = activeReport, snapshot = latest, status = lastStatus;
  activeReport = null;
  if (running && !previous?.finalStatus) {
    el.loss.textContent = snapshot ? 'Unknown (last seen ' + snapshot.loss + ')' : 'Unknown';
  }
  client = null;
  running = false;
  el.identity.textContent = el.carrierResult.textContent = '—';
  el.config.replaceChildren();
  openingDevice = null;
  controls(state);
  let cleanupError;
  try {
    await previous?.close();
    await opening?.catch(() => {});
  } catch (error) { cleanupError = error; }
  if (report) {
    lastReport = finishEvidence(report, previous, snapshot, status, cleanStop,
      [reason || (cleanStop ? undefined : 'Capture interrupted before STOP'), cleanupError?.message].filter(Boolean).join(' · '), !cleanupError);
    if (cleanStop && !lastReport.passed) el.error.textContent = lastReport.cases[0].error;
    el.export.disabled = false;
  }
  if (cleanupError) throw cleanupError;
}

function interrupt(error) {
  void action(async () => {
    if (error.snapshot) render(error.snapshot);
    el.error.textContent = error.message;
    try { await disconnect('Interrupted · reconnect to start a new session', error.message); }
    catch (cleanup) { el.error.textContent += ' · ' + cleanup.message; }
  });
}

function unplug(event) {
  if (event.device === openingDevice || event.device === client?.device) {
    interrupt(new Error('USB device unplugged'));
  }
}

async function selectMode() {
  await disconnect();
  usb?.removeEventListener('disconnect', unplug);
  usb = null;
  reset();
  const simulated = el.mode.value === 'simulation';
  el.devices.hidden = simulated;
  el.fixture.hidden = !simulated;
  experiment ??= await json('./experiment.json');
  provenance ??= await json('./provenance.json');
  let api;
  if (simulated) {
    manifest ??= await json('./fixtures-v3.json');
    api = new SimulatedUSB(experiment, manifest, el.scenario.value);
  } else api = availableUSB(window);
  permitted = (await api.getDevices()).filter(d => matches(d, experiment.usb_descriptors));
  el.permitted.replaceChildren(new Option('Choose a device…', ''),
    ...permitted.map((d, i) => new Option([d.productName, d.serialNumber].filter(Boolean).join(' · '), i)));
  usb = api;
  usb.addEventListener('disconnect', unplug);
}

async function connect() {
  const current = generation, simulated = usb instanceof SimulatedUSB;
  const selected = el.permitted.value;
  const device = simulated ? usb.device : selected === '' ?
    await chooseDevice(usb, experiment.usb_descriptors) : permitted[Number(selected)];
  sessionOrigin = simulated ? {backend: 'fixture-webusb', scenario: device.scenario} :
    {backend: 'webusb', scenario: null};
  if (current !== generation) return;
  openingDevice = device;
  const session = new VendorSession(device, experiment, error => {
    if (current === generation) interrupt(error);
  });
  opening = session.open().then(async () => {
    if (current !== generation) await session.close();
  });
  try { await opening; } finally { opening = null; }
  if (current !== generation) return;
  openingDevice = null;
  client = session; // Retain cleanup ownership if creating the worker fails.
  client = new Acquisition(session, error => {
    if (current === generation) interrupt(error);
  }, {depth: Number(el.depth.value), transferBytes: Number(el.size.value)});
  await client.identify(RateProfile[el.profile.value]);
  if (current !== generation) return;
  el.identity.textContent = client.identity;
  el.config.replaceChildren(...client.configurations.map((name, index) => new Option(name, index)));
  controls('Connected');
}

function render(snapshot) {
  const {items, loss, sequences, errors, warning, words} = snapshot;
  if (words) drawWaveform(el.wave, words);
  el.items.textContent = String(items);
  latest = snapshot;
  const m = observations(snapshot);
  el.rate.textContent = show(m.logical_items_per_s);
  el.wire.textContent = show(m.wire_bytes_per_s);
  el.decoded.textContent = show(m.decoded_bytes_per_s);
  el.checksums.textContent = show(m.checksum_errors);
  el.readPeak.textContent = show(m.in_requests_high_water);
  el.queuePeak.textContent = show(m.host_queue_high_water_bytes) + ' / ' + show(m.block_queue_high_water);
  el.latency.textContent = show(client.statusLatencyMs) + ' / ' + show(client.stopLatencyMs);
  el.loss.textContent = String(loss);
  el.sequences.textContent = String(sequences);
  el.errors.textContent = String(errors);
  if (warning) el.error.textContent = warning;
}

async function start() {
  reset();
  const current = generation, display = el.display.checked;
  const selection = Number(el.config.value);
  latest = lastStatus = null;
  activeReport = beginEvidence(client, selection, display, sessionOrigin, provenance, experiment, navigator);
  const settings = activeReport.cases[0];
  el.requested.textContent = settings.gpio_sample_rate_hz + ' / ' + settings.adc_pair_rate_hz;
  await client.start(selection, display);
  if (current !== generation) return;
  el.applied.textContent = client.appliedTiming.gpio_sample_rate_hz + ' / ' + client.appliedTiming.adc_pair_rate_hz;
  running = true;
  if (!display) {
    for (const node of [el.items, el.loss, el.sequences, el.errors]) node.textContent = '—';
  }
  controls('Capturing · ' + el.mode.selectedOptions[0].text +
    (sessionOrigin.scenario ? ' · ' + sessionOrigin.scenario : '') + (display ? '' : ' · display off'));
  if (display) timer = setInterval(async () => {
    if (polling) return;
    polling = true;
    try {
      const snapshot = await client.snapshot();
      if (current === generation && running) render(snapshot);
    } catch (error) {
      if (current === generation) interrupt(error);
    } finally { polling = false; }
  }, 100);
}

async function action(operation) {
  const id = ++operationId;
  busy = true;
  controls(el.state.textContent);
  el.error.textContent = '';
  try { await operation(); }
  catch (error) {
    if (id !== operationId) return;
    el.error.textContent = error.message;
    const state = 'Interrupted · reconnect to start a new session';
    try { await disconnect(state, error.message); } catch (cleanup) { el.error.textContent += ' · ' + cleanup.message; }
  } finally {
    if (id === operationId) { busy = false; controls(el.state.textContent); }
  }
}

el.scenario.onchange = el.mode.onchange = () => action(selectMode);
el.export.onclick = () => {
  const url = URL.createObjectURL(new Blob([exactJSON(lastReport, 2)], {type: 'application/json'}));
  const link = document.createElement('a');
  link.href = url;
  link.download = 'thingdaq-' + lastReport.evidence_kind + '-' + lastReport.created + '.json';
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
};
el.connect.onclick = () => action(connect);
el.disconnect.onclick = () => action(() => disconnect(running ? 'Interrupted by disconnect' : 'Disconnected'));
el.display.onchange = () => { el.plot.hidden = !el.display.checked; };
el.start.onclick = () => action(start);
el.carrier.onclick = () => action(async () => {
  const current = generation;
  el.carrierResult.textContent = 'Reading…';
  let result;
  try {
    result = await client.carrier();
  } catch (error) {
    if (!(error instanceof CarrierRejected)) throw error;
    if (current === generation) el.carrierResult.textContent = error.message;
    return;
  }
  if (current !== generation) return;
  if (result === undefined) {
    el.carrierResult.textContent = 'Support unknown. Stop, reconnect and choose Read carrier before START.';
    return;
  }
  if (result === null) {
    el.carrierResult.textContent = 'Diagnostics unavailable on this firmware';
    return;
  }
  const {mode, path, probe, fault} = result;
  const warning = fault !== 'NONE' ? ' · GPIO locked out. Check D4/D5 wiring and reset the board.' :
    path === 'UNAVAILABLE' ? ' · GPIO input unavailable. Check the probe result and wiring.' : '';
  el.carrierResult.textContent = 'Build ' + mode + ' · Path ' + path + ' · Probe ' + probe + ' · Fault ' + fault + warning;
});
el.status.onclick = () => action(async () => {
  const current = generation;
  const snapshot = await client.status();
  if (current === generation) {
    lastStatus = snapshot;
    el.snapshot.textContent = exactJSON(snapshot, 2);
    el.latency.textContent = show(client.statusLatencyMs) + ' / —';
  }
});
el.stop.onclick = () => action(async () => {
  const current = generation;
  clearInterval(timer);
  const snapshot = await client.stop();
  if (current !== generation) return;
  running = false;
  render(snapshot);
  lastStatus = client.finalStatus;
  el.snapshot.textContent = exactJSON(lastStatus, 2);
  const releasedGeneration = generation + 1;
  await disconnect('Releasing session', undefined, true);
  if (generation === releasedGeneration) controls('Stopped · USB session released');
});
function suspend() {
  if (client || openingDevice) {
    interrupt(new Error('Page suspended. USB session interrupted.'));
  }
}
document.addEventListener('freeze', suspend);
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible') {
    try { client?.session?.checkLease(); } catch (error) { interrupt(error); }
  }
});
window.addEventListener('pagehide', () => {
  if (client || openingDevice || busy) interrupt(new Error('Page left. USB session interrupted.'));
});
// A restored form selection must never trigger USB discovery on page load.
el.mode.value = 'simulation';
el.scenario.replaceChildren(...scenarios.map(name => new Option(name, name)));
void action(async () => {
  const scenario = testScenario || 'healthy';
  if (!scenarios.includes(scenario)) throw new Error('Unknown simulation scenario: ' + scenario);
  el.scenario.value = scenario;
  await selectMode();
  await connect();
  // The fault fixture opens stopped so the lockout can be inspected.
  if (!['carrier-fault', 'carrier-unavailable'].includes(scenario)) await start();
});
