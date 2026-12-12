// The mode and descriptors belong to the opened session. Form selections
// can change after STOP while the previous result is still downloadable.
export function beginEvidence(client, selection, display, origin, provenance, experiment, browser) {
  const simulated = origin.backend === 'fixture-webusb';
  return {
    schema_version: 1, kind: 'composite-usb-acquisition',
    evidence_kind: simulated ? 'simulation' : 'physical', backend: origin.backend,
    source_commit: provenance.source_commit, source_sha256: provenance.source_sha256,
    configuration_sha256: provenance.configuration_sha256, baseline_commit: experiment.baseline_commit,
    created: new Date().toISOString().slice(0, 10),
    simulator_build_id: simulated ? client.buildId : null,
    browser: browser.userAgent, platform: browser.userAgentData?.platform || browser.platform || null,
    usb_speed: null, identity: client.identity,
    reproduction_command: 'cd webusb && npm start',
    cases: [{...client.settings[selection], configuration: client.configurations[selection],
      scenario: origin.scenario, session_generation: client.session.token,
      transfer_bytes: client.transferBytes, transfer_depth: client.depth,
      packet_bytes: client.session.endpoints.packetSize, display_enabled: display,
      host_queue_capacity_bytes: client.depth * client.transferBytes, block_queue_capacity: client.depth}],
  };
}

export function observations(snapshot) {
  const s = snapshot ?? {};
  const rate = n => n != null && s.elapsedMs > 0 ? Number(n) * 1000 / s.elapsedMs : null;
  return {
    elapsed_ms: s.elapsedMs ?? null, wire_bytes: s.wireBytes ?? null, decoded_bytes: s.decodedBytes ?? null,
    received_items: s.items ?? null, wire_bytes_per_s: rate(s.wireBytes), logical_items_per_s: rate(s.items),
    decoded_bytes_per_s: rate(s.decodedBytes), checksum_errors: s.checksumErrors ?? null,
    parser_errors: s.errors ?? null, sequence_errors: s.sequences ?? null,
    observed_missing_items: s.loss ?? null, in_requests_high_water: s.readHighWater ?? null,
    host_queue_high_water_bytes: s.queue?.peakBytes ?? null, block_queue_high_water: s.queue?.peakBlocks ?? null,
    waveform_samples_high_water: s.waveformHighWater ?? null,
  };
}

export function finishEvidence(report, client, snapshot, status, cleanStop, error, closed) {
  const c = report.cases[0];
  Object.assign(c, observations(snapshot), {
    applied_timing: client.appliedTiming ?? null,
    final_state: cleanStop ? 'STOPPED' : 'INTERRUPTED', transport_closed: closed ? true : null,
    missing_items: cleanStop ? snapshot.loss : null, firmware_status: status ?? null,
    status_latency_ms: client.statusLatencyMs ?? null, stop_latency_ms: client.stopLatencyMs ?? null,
    error: error || null,
  });
  c.passed = cleanStop && closed && !error && snapshot.loss === 0n && snapshot.sequences === 0n && snapshot.errors === 0;
  report.passed = c.passed;
  return report;
}
