import { test, expect } from '@playwright/test';

test('benchmark fixtures honor width, enabled streams, codec and display conditions', async ({page}) => {
  await page.goto('/experiment.json');
  const results = await page.evaluate(async () => {
    const {collect} = await import('/benchmark.js');
    const {SELECTABLE_CONFIGURATIONS, Source, CpuProfile, StreamMask, GpioPolicy, AdcPolicy} =
      await import('/generated-v3.js');
    const {record} = await import('/protocol.js');
    const provenance = await (await fetch('/provenance.json')).json();
    window.benchmarkProcessStats = async () => ({});
    const results = [];
    for (const code of SELECTABLE_CONFIGURATIONS) {
      const s = record('settings', Uint8Array.from(code.match(/../g), b => parseInt(b, 16)));
      if (s.source !== Source.HARDWARE || s.cpu_profile !== CpuProfile.CPU_600MHZ ||
          !(s.stream_mask & StreamMask.GPIO) || s.gpio_sample_rate_hz !== 1000000 ||
          s.adc_pair_rate_hz !== 1000000 || (s.gpio_policy === GpioPolicy.RAW) !== (s.adc_policy === AdcPolicy.RAW)) continue;
      const display = s.gpio_width_bits === 16;
      const req = {simulate: true, case: {v3_settings_hex: code}, condition: {display},
        hardware_serial: 'SIM-V3-0001', page_sha256: provenance.source_sha256, warmup_seconds: 0.04, duration: 0.09,
        controls: {vendor: {in_transfers: display ? 4 : 2, transfer_bytes: display ? 32768 : 16384}, common: {status_interval_ms: 1000},
          browser: {display_poll_interval_ms_when_enabled: 100}}};
      const r = await collect(req);
      results.push({pool: r.end?.transfers.in_transfers === req.controls.vendor.in_transfers &&
        r.end?.transfers.transfer_bytes === req.controls.vendor.transfer_bytes, errors: r.errors, settings: r.applied_settings_hex === code,
        gpio: Number(r.end?.streams.gpio.items) > Number(r.begin?.streams.gpio.items),
        adc: (Number(r.end?.streams.adc.items) > 0) === Boolean(s.stream_mask & StreamMask.ADC),
        width: s.gpio_width_bits, policy: s.gpio_policy, streams: s.stream_mask});
    }
    return results;
  });
  expect(new Set(results.map(r => [r.width, r.streams, r.policy].join('/'))).size).toBe(8);
  for (const result of results) expect(result).toMatchObject({pool: true, errors: [], settings: true, gpio: true, adc: true});
});
