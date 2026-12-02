import { availableUSB, chooseDevice, matches, VendorSession } from './usb.js';
import { Capture } from './capture.js';
import { exactJSON } from './protocol.js';
import { Simulation } from './simulation.js';
import { Waveform } from './waveform.js';

const el = Object.fromEntries([...document.querySelectorAll('[id]')].map(node => [node.id, node]));
let client, running = false, busy = false, generation = 0;
let waveform, items, started, experiment, usb, permitted = [], openingDevice, opening;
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
}

function reset() {
  waveform = new Waveform();
  items = 0n;
  el.items.textContent = el.loss.textContent = el.errors.textContent = el.sequences.textContent = '0';
  el.snapshot.textContent = '';
  el.rate.textContent = '—';
  waveform.draw(el.wave);
}

async function disconnect() {
  generation++;
  const previous = client;
  client = null;
  running = false;
  el.identity.textContent = '—';
  el.config.replaceChildren();
  openingDevice = null;
  controls('Disconnected');
  await previous?.close();
  await opening?.catch(() => {});
}

function interrupt(error) {
  void action(async () => { throw error; });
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
  el.devices.hidden = el.mode.value !== 'usb';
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
    client = new Capture(session, error => {
      if (current === generation) interrupt(error);
    }, (message, errors) => {
      if (current !== generation) return;
      el.error.textContent = message;
      el.errors.textContent = String(errors);
    });
    await client.identify();
    if (current !== generation) return;
  }
  el.identity.textContent = client.identity;
  el.config.replaceChildren(...client.configurations.map((name, index) => new Option(name, index)));
  controls('Connected');
}

async function start() {
  reset();
  started = performance.now();
  const current = generation;
  await client.start(Number(el.config.value), ({words, items: count, loss = 0, errors = 0, sequences = 0}) => {
    if (current !== generation) return;
    items += BigInt(count);
    waveform.append(words);
    waveform.draw(el.wave);
    el.items.textContent = String(items);
    el.rate.textContent = Math.round(Number(items) * 1000 / Math.max(1, performance.now() - started));
    el.loss.textContent = String(loss);
    el.sequences.textContent = String(sequences);
    el.errors.textContent = String(errors);
  });
  if (current !== generation) return;
  running = true;
  controls('Capturing · ' + el.mode.selectedOptions[0].text);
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
    try { await disconnect(); } catch (cleanup) { el.error.textContent += ' · ' + cleanup.message; }
  } finally {
    if (id === operationId) { busy = false; controls(el.state.textContent); }
  }
}

el.mode.onchange = () => action(selectMode);
el.connect.onclick = () => action(connect);
el.disconnect.onclick = () => action(disconnect);
el.start.onclick = () => action(start);
el.status.onclick = () => action(async () => {
  const current = generation;
  const snapshot = await client.status();
  if (current === generation) el.snapshot.textContent = exactJSON(snapshot);
});
el.stop.onclick = () => action(async () => {
  const current = generation;
  await client.stop();
  if (current !== generation) return;
  running = false;
  if (client.finalStatus) {
    el.snapshot.textContent = exactJSON(client.finalStatus);
    await disconnect();
    controls('Stopped · USB session released');
  } else controls('Stopped');
});
window.addEventListener('pagehide', () => { void disconnect().catch(() => {}); });
// A restored form selection must never trigger USB discovery on page load.
el.mode.value = 'simulation';
reset();
void action(async () => { await connect(); await start(); });
