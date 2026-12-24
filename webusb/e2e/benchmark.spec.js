import { test, expect } from '@playwright/test';

test('benchmark fixtures honor width, enabled streams, codec and display conditions', async ({page}) => {
  await page.goto('/experiment.json');
  const results = await page.evaluate(async () => {
    const {collect} = await import('/benchmark.js');
    const {SELECTABLE_CONFIGURATIONS, EXPERIMENTAL_CONFIGURATIONS, Source, CpuProfile, StreamMask, GpioPolicy, AdcPolicy} =
      await import('/generated-v3.js');
    const {record} = await import('/protocol.js');
    const provenance = await (await fetch('/provenance.json')).json();
    window.benchmarkProcessStats = async () => ({});
    const results = [];
    for (const code of [...SELECTABLE_CONFIGURATIONS, ...EXPERIMENTAL_CONFIGURATIONS]) {
      const s = record('settings', Uint8Array.from(code.match(/../g), b => parseInt(b, 16)));
      if (s.source !== Source.HARDWARE || s.cpu_profile !== CpuProfile.CPU_600MHZ ||
          !(s.stream_mask & StreamMask.GPIO) || s.adc_pair_rate_hz !== 1000000) continue;
      const excluded = s.gpio_sample_rate_hz === 4000000 && s.gpio_width_bits === 8 && (s.stream_mask & StreamMask.ADC);
      if (!excluded && (s.gpio_policy === GpioPolicy.RAW) !== (s.adc_policy === AdcPolicy.RAW)) continue;
      const display = s.gpio_width_bits === 16;
      // Frozen RAW GPIO frames alternate zero and all ones. Give the compressed
      // cases a deliberately incorrect reference to exercise mismatch accounting.
      const patterns = {gpio: [0, 2 ** s.gpio_width_bits - 1], adc: [0x0fff0000, 0x01230abc]};
      const req = {reference_patterns: patterns, simulate: true, case: {v3_settings_hex: code, rate_profile: s.rate_profile}, condition: {display},
        hardware_serial: 'SIM-V3-0001', page_sha256: provenance.source_sha256, warmup_seconds: 0.04, duration: 0.09,
        controls: {vendor: {in_transfers: display ? 4 : 2, transfer_bytes: display ? 32768 : 16384}, common: {status_interval_ms: 1000},
          browser: {display_poll_interval_ms_when_enabled: 100}}};
      const r = await collect(req);
      if (excluded) {
        results.push({refused: true, errors: r.errors, closed: r.transport_closed, run: r.run_id});
        continue;
      }
      const drained = r.run_id > 0 && r.stop_response?.run_id === r.run_id &&
        r.final_status?.run_id === r.run_id && r.transport_closed &&
        r.advertised_settings_hex === code &&
        Object.values(r.final_loss).every(value => Number(value) === 0) &&
        ['gpio', 'adc'].every(stream => ['items', 'frames'].every(unit => {
          const count = r.final_status[stream + '_' + unit + '_produced'];
          return count === r.final_reader[stream + '_' + unit + '_received'] &&
            count === r.final_decoded[stream][unit];
        }));
      const gpioToAdcRatio = s.gpio_sample_rate_hz / 1000000;
      const combinedExperimental = gpioToAdcRatio > 1 && s.stream_mask === (StreamMask.ADC | StreamMask.GPIO);
      const valueChecks = Number(r.end?.checked.gpio) > 0 &&
        (Number(r.end?.mismatches.gpio) === 0) === (s.gpio_policy === GpioPolicy.RAW) &&
        Number(r.end?.mismatches.adc) === 0;
      results.push({rate: gpioToAdcRatio, valueChecks, drained, coverage: !combinedExperimental ||
        Number(r.final_status?.gpio_items_produced) === gpioToAdcRatio * Number(r.final_status?.adc_items_produced),
        pool: r.end?.transfers.in_transfers === req.controls.vendor.in_transfers &&
        r.end?.transfers.transfer_bytes === req.controls.vendor.transfer_bytes, errors: r.errors, settings: r.applied_settings_hex === code,
        gpio: Number(r.end?.streams.gpio.items) > Number(r.begin?.streams.gpio.items),
        adc: (Number(r.end?.streams.adc.items) > 0) === Boolean(s.stream_mask & StreamMask.ADC),
        width: s.gpio_width_bits, policy: s.gpio_policy, streams: s.stream_mask});
    }
    return results;
  });
  const refused = results.filter(r => r.refused);
  expect(refused).toHaveLength(4);
  for (const result of refused) {
    expect(result.run).toBeUndefined();
    expect(result.closed).toBe(true);
    expect(result.errors).toEqual([expect.stringContaining('UNSUPPORTED_CONFIGURATION')]);
  }
  const accepted = results.filter(r => !r.refused);
  const configurations = new Set(accepted.map(r => [r.rate, r.width, r.streams, r.policy].join('/')));
  expect(configurations.size).toBe(23);
  expect(results.filter(r => r.rate === 8)).toEqual([
    expect.objectContaining({width: 8, streams: 2, policy: 0}),
  ]);
  for (const result of accepted) expect(result).toMatchObject({valueChecks: true, drained: true, coverage: true, pool: true, errors: [], settings: true, gpio: true, adc: true});
});
