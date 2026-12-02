import { availableUSB, chooseDevice, matches, VendorSession } from './usb.js';
import { Acquisition } from './acquisition.js';
import { exactJSON } from './protocol.js';
import { Simulation } from './simulation.js';
import { drawWaveform } from './waveform.js';

const el = Object.fromEntries([...document.querySelectorAll('[id]')].map(node => [node.id, node]));
let client, running = false, busy = false, generation = 0;
let timer, polling = false, started, experiment, usb, permitted = [], openingDevice, opening;
let operationId = 0;

function controls(state) {
  el.state.textContent = state;
  el.connect.disabled = busy || !!client || (el.mode.value === 'usb' && !usb);
  el.disconnect.disabled = busy || !client;
  el.start.disabled = busy || !client || running || !client.configurations.length;
  el.stop.disabled = busy || !running;
  el.status.disabled = busy || !client?.status;
  el.config.disabled = busy || !client || running;
  el.mode.disabled = busy;
  el.depth.disabled = el.size.disabled = busy || !!client;
  el.display.disabled = busy || running;
}

function reset() {
  el.plot.hidden = !el.display.checked;
  el.items.textContent = el.loss.textContent = el.errors.textContent = el.sequences.textContent = '0';
  el.snapshot.textContent = '';
  el.rate.textContent = '—';
  if (el.display.checked) drawWaveform(el.wave);
}

async function disconnect(state = 'Disconnected') {
  generation++;
  clearInterval(timer);
  const previous = client;
  if (running && !previous?.finalStatus) {
    el.loss.textContent = el.display.checked ? 'Unknown (last seen ' + el.loss.textContent + ')' : 'Unknown';
  }
  client = null;
  running = false;
  el.identity.textContent = '—';
  el.config.replaceChildren();
  openingDevice = null;
  controls(state);
  await previous?.close();
  await opening?.catch(() => {});
}

function interrupt(error) {
  void action(async () => {
    el.error.textContent = error.message;
    try { await disconnect('Interrupted · reconnect to start a new session'); }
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
  el.devices.hidden = el.transfers.hidden = el.mode.value !== 'usb';
  if (el.devices.hidden) return;
  const api = availableUSB(window);
  const result = await fetch('./experiment.json');
  if (!result.ok) throw new Error('Cannot load USB experiment configuration');
  experiment = await result.json();
  permitted = (await api.getDevices()).filter(d => matches(d, experiment.usb_descriptors));
  el.permitted.replaceChildren(new Option('Choose a device…', ''),
    ...permitted.map((d, i) => new Option([d.productName, d.serialNumber].filter(Boolean).join(' · '), i)));
  usb = api;
  usb.addEventListener('disconnect', unplug);
}

async function connect() {
  if (el.mode.value === 'simulation') client = new Simulation();
  else {
    const current = generation;
    const selected = el.permitted.value;
    const device = selected === '' ? await chooseDevice(usb, experiment.usb_descriptors) : permitted[Number(selected)];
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
    await client.identify();
    if (current !== generation) return;
  }
  el.identity.textContent = client.identity;
  el.config.replaceChildren(...client.configurations.map((name, index) => new Option(name, index)));
  controls('Connected');
}

function render(snapshot) {
  const {items, loss, sequences, errors, warning, words} = snapshot;
  if (words) drawWaveform(el.wave, words);
  el.items.textContent = String(items);
  el.rate.textContent = Math.round(Number(items) * 1000 / Math.max(1, performance.now() - started));
  el.loss.textContent = String(loss);
  el.sequences.textContent = String(sequences);
  el.errors.textContent = String(errors);
  if (warning) el.error.textContent = warning;
}

async function start() {
  reset();
  started = performance.now();
  const current = generation, display = el.display.checked;
  await client.start(Number(el.config.value), display);
  if (current !== generation) return;
  running = true;
  if (!display) {
    for (const node of [el.items, el.loss, el.sequences, el.errors]) node.textContent = '—';
  }
  controls('Capturing · ' + el.mode.selectedOptions[0].text + (display ? '' : ' · display off'));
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
    const state = el.mode.value === 'usb' ? 'Interrupted · reconnect to start a new session' : 'Disconnected';
    try { await disconnect(state); } catch (cleanup) { el.error.textContent += ' · ' + cleanup.message; }
  } finally {
    if (id === operationId) { busy = false; controls(el.state.textContent); }
  }
}

el.mode.onchange = () => action(selectMode);
el.connect.onclick = () => action(connect);
el.disconnect.onclick = () => action(() => disconnect(running ? 'Interrupted by disconnect' : 'Disconnected'));
el.display.onchange = () => { el.plot.hidden = !el.display.checked; };
el.start.onclick = () => action(start);
el.status.onclick = () => action(async () => {
  const current = generation;
  const snapshot = await client.status();
  if (current === generation) el.snapshot.textContent = exactJSON(snapshot);
});
el.stop.onclick = () => action(async () => {
  const current = generation;
  clearInterval(timer);
  const snapshot = await client.stop();
  if (current !== generation) return;
  running = false;
  render(snapshot);
  if (client.finalStatus) {
    el.snapshot.textContent = exactJSON(client.finalStatus);
    const releasedGeneration = generation + 1;
    await disconnect();
    if (generation === releasedGeneration) controls('Stopped · USB session released');
  } else controls('Stopped');
});
function suspend() {
  if (el.mode.value === 'usb' && (client || openingDevice)) {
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
  if (el.mode.value === 'usb') {
    // Also invalidate an outstanding chooser before restoring from bfcache.
    if (client || openingDevice || busy) interrupt(new Error('Page left. USB session interrupted.'));
  } else void disconnect().catch(() => {});
});
// A restored form selection must never trigger USB discovery on page load.
el.mode.value = 'simulation';
reset();
void action(async () => { await connect(); await start(); });
