import { Simulation } from './simulation.js';
import { Waveform } from './waveform.js';

const el = Object.fromEntries([...document.querySelectorAll('[id]')].map(node => [node.id, node]));
let client, running = false, busy = false, generation = 0;
let waveform, items, started;

function controls(state) {
  el.state.textContent = state;
  el.connect.disabled = busy || !!client;
  el.disconnect.disabled = busy || !client;
  el.start.disabled = busy || !client || running || !client.configurations.length;
  el.stop.disabled = busy || !running;
  el.config.disabled = busy || !client || running;
  el.mode.disabled = busy;
}

function reset() {
  waveform = new Waveform();
  items = 0n;
  el.items.textContent = el.loss.textContent = el.errors.textContent = '0';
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
  await previous?.close();
  controls('Disconnected');
}

async function connect() {
  if (el.mode.value !== 'simulation') throw new Error('WebUSB session unavailable');
  client = new Simulation();
  el.identity.textContent = client.identity;
  el.config.replaceChildren(...client.configurations.map((name, index) => new Option(name, index)));
  controls('Connected');
}

async function start() {
  reset();
  started = performance.now();
  const current = generation;
  await client.start(Number(el.config.value), ({words, items: count, loss = 0, errors = 0}) => {
    if (current !== generation) return;
    items += BigInt(count);
    waveform.append(words);
    waveform.draw(el.wave);
    el.items.textContent = String(items);
    el.rate.textContent = Math.round(Number(items) * 1000 / Math.max(1, performance.now() - started));
    el.loss.textContent = String(loss);
    el.errors.textContent = String(errors);
  });
  running = true;
  controls('Capturing · ' + el.mode.selectedOptions[0].text);
}

async function action(operation) {
  busy = true;
  controls(el.state.textContent);
  el.error.textContent = '';
  try { await operation(); }
  catch (error) {
    el.error.textContent = error.message;
    try { await disconnect(); } catch (cleanup) { el.error.textContent += ' · ' + cleanup.message; }
  } finally {
    busy = false;
    controls(el.state.textContent);
  }
}

el.mode.onchange = () => action(async () => { await disconnect(); reset(); });
el.connect.onclick = () => action(connect);
el.disconnect.onclick = () => action(disconnect);
el.start.onclick = () => action(start);
el.stop.onclick = () => action(async () => { await client.stop(); running = false; controls('Stopped'); });
window.addEventListener('pagehide', () => { void disconnect().catch(() => {}); });
reset();
void action(async () => { await connect(); await start(); });
