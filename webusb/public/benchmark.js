// Run one planned window on the existing worker/parser and an already granted board.
import { Acquisition } from './acquisition.js';
import { SimulatedUSB } from './simulation.js';
import { availableUSB, deadline, matches, VendorSession } from './usb.js';
import { exactJSON, hex, requireWire } from './protocol.js';
import { drawWaveform } from './waveform.js';

const json = async path => (await fetch(path)).json();
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const nowNs = () => Math.round(performance.now() * 1e6);

export async function collect(req) {
  const raw = {errors: [], browser: navigator.userAgent, page: await json('/provenance.json')};
  requireWire(raw.page.source_sha256 === req.page_sha256, 'Served page fingerprint differs from request');
  const experiment = await json('/experiment.json');
  const usb = req.simulate ? new SimulatedUSB(experiment, await json('/fixtures-v3.json'), 'healthy',
    req.case.v3_settings_hex) : availableUSB(window);
  const devices = (await usb.getDevices()).filter(d =>
    matches(d, experiment.usb_descriptors) && d.serialNumber === req.hardware_serial);
  if (!devices.length) return {unavailable: 'No matching previously granted WebUSB device'};
  requireWire(devices.length === 1, 'Ambiguous WebUSB serial');
  let fault, client;
  const interrupt = error => { fault = error; };
  const session = new VendorSession(devices[0], experiment, interrupt);
  const display = req.condition.display, canvas = document.createElement('canvas');
  if (display) {
    canvas.width = 960;
    canvas.height = 240;
    document.body.append(canvas);
  }
  const latencies = [];
  async function status() {
    if (fault) throw fault;
    const s = await client.status();
    latencies.push(client.statusLatencyMs / 1000);
    return s;
  }
  async function snapshot() {
    const s = await status();
    let diagnostic_hex;
    if (!req.simulate) {
      const {code, bytes} = req.diagnostic_request;
      const reply = await deadline(session.track(session.device.controlTransferIn(
        {requestType: 'vendor', recipient: 'interface', request: code, value: 1, index: session.number}, bytes)),
        1000, 'USB diagnostic deadline');
      requireWire(reply.status === 'ok' && reply.data?.byteLength === bytes, 'Invalid USB diagnostic response');
      diagnostic_hex = hex(new Uint8Array(reply.data.buffer, reply.data.byteOffset, bytes));
    }
    const b = await client.snapshot();
    return {time_ns: nowNs(), diagnostic_hex, checked: b.checked, mismatches: b.mismatches, gpio_adjacent_pairs: b.adjacentPairs, gpio_adjacent_changes: b.adjacentChanges, gpio_transition_pairs: b.transitionPairs, gpio_changed_pairs: b.changedPairs, ...await window.benchmarkProcessStats(), wire_bytes: b.wireBytes, decoded_bytes: b.decodedBytes,
      streams: b.streams, status: s, checksum_errors: b.checksumErrors, parser_errors: b.errors,
      sequence_errors: b.sequences, missing_items: b.loss, host_queue_high_water_blocks: b.queue.peakBlocks,
      host_queue_high_water_bytes: b.queue.peakBytes, in_requests_high_water: b.readHighWater,
      transfers: {in_length_bins: b.inLengthBins, in_transfers: client.depth, transfer_bytes: client.transferBytes}};
  }
  async function consume(seconds) {
    const start = performance.now(), end = start + seconds * 1000;
    let poll = start + req.controls.common.status_interval_ms;
    let render = display ? start : Infinity;
    while (performance.now() < end) {
      if (fault) throw fault;
      if (performance.now() >= poll) {
        await status();
        poll += req.controls.common.status_interval_ms;
      }
      if (performance.now() >= render) {
        drawWaveform(canvas, (await client.snapshot()).words);
        render = performance.now() + req.controls.browser.display_poll_interval_ms_when_enabled;
      }
      await sleep(Math.max(0, Math.min(end, poll, render) - performance.now()));
    }
  }
  try {
    await session.open();
    raw.generation = session.token;
    client = new Acquisition(session, interrupt, {depth: req.controls.vendor.in_transfers,
      transferBytes: req.controls.vendor.transfer_bytes});
    await client.identify(req.case.rate_profile);
    const b = client.board;
    raw.board = {hardware_serial: b.hardware_serial, build_id: b.build_id, simulated: b.simulated,
      clocks: {timestamp_hz: b.timestamp_hz, cpu_clock_hz: b.cpu_clock_hz}};
    requireWire(b.simulated === req.simulate && b.hardware_serial === req.hardware_serial &&
      (req.simulate || b.build_id === req.build.build_id), 'INFO differs from requested board/build');
    raw.vid_pid = [devices[0].vendorId, devices[0].productId];
    raw.usb_configuration_value = devices[0].configuration.configurationValue;
    raw.endpoints = session.endpoints;
    const selection = client.settings.findIndex(s => s.v3_settings_hex === req.case.v3_settings_hex);
    requireWire(selection >= 0, 'Matrix settings absent from capability table');
    await client.start(selection, display, !req.simulate, req.reference_patterns);
    raw.applied_timing = client.appliedTiming;
    raw.applied_settings_hex = client.appliedTiming.v3_settings_hex;
    raw.started_ns = nowNs();
    await consume(req.warmup_seconds);
    raw.begin = await snapshot();
    latencies.length = 0;
    await consume(req.duration);
    raw.end = await snapshot();
    const final = await client.stop();
    raw.final_status = client.finalStatus;
    raw.status_latency_samples_seconds = latencies;
    raw.stop_latency_seconds = client.stopLatencyMs / 1000;
    raw.final_loss = {missing_items: final.loss, sequence_errors: final.sequences,
      checksum_errors: final.checksumErrors, parser_errors: final.errors};
    if (final.loss || final.sequences || final.errors) raw.errors.push('Parser, sequence or device loss');
    for (const s of ['gpio', 'adc']) {
      if (raw.final_status[s + '_items_dropped'] || raw.final_status[s + '_frames_dropped'] ||
          raw.final_status[s + '_items_produced'] !== final.streams[s].items) raw.errors.push(s + ' loss');
    }
  } catch (error) {
    raw.errors.push(error.message);
  } finally {
    try { await (client ?? session).close(); } catch (error) { raw.errors.push(error.message); }
    canvas.remove();
  }
  return JSON.parse(exactJSON(raw));
}
