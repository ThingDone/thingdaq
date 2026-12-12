import { readFile, writeFile } from 'node:fs/promises';
import { test, expect } from '@playwright/test';

// Shadow the native API before any application code runs, including auto-start.
test.beforeEach(async ({page}) => {
  await page.addInitScript(() => {
    const usb = new EventTarget();
    usb.enumerations = 0;
    usb.requests = [];
    usb.getDevices = async () => { usb.enumerations++; return []; };
    usb.requestDevice = async options => {
      usb.requests.push(options);
      if (usb.device) return usb.device;
      throw new DOMException('Mock permission decision', 'NotAllowedError');
    };
    Object.defineProperty(navigator, 'usb', {configurable: true, value: usb});
  });
});

async function stop(page) {
  await page.locator('#stop').click();
  await expect(page.locator('#state')).toHaveText('Stopped · USB session released');
}

async function exportRun(page, artifact) {
  const downloaded = page.waitForEvent('download');
  await page.locator('#export').click();
  const download = await downloaded;
  expect(download.suggestedFilename()).toMatch(/^thingdaq-simulation-.*\.json$/);
  if (artifact) await download.saveAs(artifact);
  return JSON.parse(await readFile(artifact ?? await download.path(), 'utf8'));
}

async function switchToUSB(page) {
  await page.goto('/');
  await expect(page.locator('#state')).toContainText('Capturing · Simulation');
  await page.locator('#mode').selectOption('usb');
}

test('simulated startup wraps the plot and exports all received samples', async ({page}, testInfo) => {
  await page.goto('/');
  await expect(page.locator('#identity')).toContainText('SIM-V3-0001');
  await expect(page.locator('#state')).toContainText('Capturing · Simulation');
  // Each batch contains four GPIO words and two ADC pairs, so the plot has wrapped by now.
  await expect.poll(async () => Number(await page.locator('#items').innerText())).toBeGreaterThan(192);
  const hasTrace = await page.locator('#wave').evaluate(canvas => {
    // Inspect the right half, beyond the channel labels and halfway through the history.
    const pixels = canvas.getContext('2d').getImageData(canvas.width / 2, 0, canvas.width / 2, canvas.height);
    return pixels.data.some((value, offset) => offset % 4 === 3 && value > 0);
  });
  expect(hasTrace).toBe(true);
  await page.screenshot({path: testInfo.outputPath('waveform.png'), fullPage: true});
  await stop(page);
  const report = await exportRun(page, testInfo.outputPath('healthy.json'));
  expect(report).toMatchObject({schema_version: 1, kind: 'composite-usb-acquisition',
    evidence_kind: 'simulation', backend: 'fixture-webusb', passed: true, usb_speed: null});
  expect(report.source_sha256).toMatch(/^[a-f0-9]{64}$/);
  expect(report.configuration_sha256).toMatch(/^[a-f0-9]{64}$/);
  expect(report.cases).toHaveLength(1);
  const c = report.cases[0];
  expect(c).toMatchObject({received_items: await page.locator('#items').innerText(),
    missing_items: '0', sequence_errors: '0', checksum_errors: 0, waveform_samples_high_water: 128,
    display_enabled: true, final_state: 'STOPPED', transport_closed: true});
  expect(BigInt(c.received_items)).toBe(BigInt(c.firmware_status.gpio_items_produced) +
    BigInt(c.firmware_status.adc_items_produced));
  await expect(page.locator('#loss')).toHaveText('0');
  expect(await page.evaluate(() => [navigator.usb.enumerations, navigator.usb.requests.length])).toEqual([0, 0]);
});

test('checksum corruption agrees with the loss and sequence counters in the download', async ({page}) => {
  await page.goto('/?simulate=malformed');
  await expect(page.locator('#mode')).toBeDisabled();
  await expect(page.locator('#checksums')).toHaveText('1');
  await expect(page.locator('#sequences')).toHaveText('1');
  await expect(page.locator('#loss')).toHaveText('4');
  await stop(page);
  const report = await exportRun(page);
  expect(report.passed).toBe(false);
  expect(report.cases[0]).toMatchObject({scenario: 'malformed', missing_items: '4',
    checksum_errors: 1, sequence_errors: '1', final_state: 'STOPPED'});
});

test('only Connect requests permission, and denial is visible', async ({page}) => {
  await switchToUSB(page);
  await expect(page.locator('#connect')).toBeEnabled();
  expect(await page.evaluate(() => [navigator.usb.enumerations, navigator.usb.requests.length])).toEqual([1, 0]);
  await page.locator('#connect').click();
  await expect(page.getByRole('alert')).toHaveText('USB permission denied');
  expect(await page.evaluate(() => navigator.usb.requests)).toEqual([
    {filters: [{vendorId: 0x16c0, productId: 0x04f2}]},
  ]);
  await expect(page.locator('#start')).toBeDisabled();
});

for (const [problem, message] of [
  ['insecure', 'WebUSB requires localhost or HTTPS'],
  ['unsupported', 'This browser does not support WebUSB'],
]) {
  test('explains an ' + problem + ' WebUSB context', async ({page}) => {
    await page.goto('/');
    await expect(page.locator('#state')).toContainText('Capturing · Simulation');
    await page.evaluate(problem => {
      if (problem === 'insecure') Object.defineProperty(window, 'isSecureContext', {value: false});
      else Object.defineProperty(navigator, 'usb', {value: undefined});
    }, problem);
    await page.locator('#mode').selectOption('usb');
    await expect(page.getByRole('alert')).toHaveText(message);
    await expect(page.locator('#connect')).toBeDisabled();
  });
}

test('bulk IN stall closes pending reads and reconnect claims a fresh vendor generation', async ({page}) => {
  await switchToUSB(page);
  await page.evaluate(async () => {
    const {SimulatedUSB} = await import('/simulation.js');
    const json = async path => (await fetch(path)).json();
    const usb = navigator.usb;
    const {device} = new SimulatedUSB(await json('/experiment.json'), await json('/fixtures-v3.json'));
    usb.device = device;
    usb.interfaces = [];
    for (const method of ['claimInterface', 'releaseInterface']) {
      const original = device[method].bind(device);
      device[method] = number => {
        usb.interfaces.push([method, number]);
        return original(number);
      };
    }
    const read = device.transferIn.bind(device);
    device.transferIn = async (...args) => {
      const result = await read(...args);
      if (!usb.stallNextRead) return result;
      usb.stallNextRead = false;
      return {status: 'stall'};
    };
    const close = device.close.bind(device);
    device.close = () => { usb.pendingAtClose = device.reads.length; return close(); };
  });
  await page.locator('#connect').click();
  await expect(page.locator('#state')).toHaveText('Connected');
  await page.locator('#start').click();
  await expect(page.locator('#items')).toHaveText(/^[1-9]\d*$/);
  const generation = await page.evaluate(() => {
    navigator.usb.stallNextRead = true;
    return navigator.usb.device.generation;
  });
  await expect(page.getByRole('alert')).toContainText('bulk IN completion (stall)');
  await expect(page.locator('#state')).toContainText('Interrupted');
  await expect(page.locator('#loss')).toContainText('Unknown');
  await expect(page.locator('#connect')).toBeEnabled();
  expect(await page.evaluate(() => navigator.usb.pendingAtClose)).toBeGreaterThan(0);
  expect(await page.evaluate(() => navigator.usb.device.reads.length)).toBe(0);
  await page.locator('#connect').click();
  await expect(page.locator('#state')).toHaveText('Connected');
  expect(await page.evaluate(() => navigator.usb.device.generation)).toBe(generation + 1);
  await page.locator('#start').click();
  await expect(page.locator('#items')).toHaveText(/^[1-9]\d*$/);
  await stop(page);
  await expect(page.locator('#loss')).toHaveText('0');
  expect(await page.evaluate(() => navigator.usb.interfaces)).toEqual([
    ['claimInterface', 2], ['releaseInterface', 2], ['claimInterface', 2], ['releaseInterface', 2],
  ]);
});

for (const scenario of ['freeze', 'lease-loss']) {
  test(scenario + ' interrupts the run and requires explicit reconnect and START', async ({page}) => {
    await page.goto('/?simulate=' + (scenario === 'freeze' ? 'healthy' : scenario));
    await expect(page.locator('#state')).toContainText('Capturing');
    if (scenario === 'freeze') await page.evaluate(() => document.dispatchEvent(new Event('freeze')));
    await expect(page.getByRole('alert')).toContainText(scenario === 'freeze' ? 'Page suspended' : 'USB lease lost');
    await expect(page.locator('#connect')).toBeEnabled();
    await page.evaluate(() => {
      document.dispatchEvent(new Event('resume'));
      document.dispatchEvent(new Event('visibilitychange'));
    });
    await expect(page.locator('#state')).toContainText('Interrupted');
    await expect(page.locator('#start')).toBeDisabled();
    const interrupted = (await exportRun(page)).cases[0];
    expect(interrupted).toMatchObject({final_state: 'INTERRUPTED', missing_items: null, passed: false});
    await page.locator('#connect').click();
    await expect(page.locator('#state')).toHaveText('Connected');
    await expect(page.locator('#stop')).toBeDisabled();
    await page.locator('#start').click();
    await expect(page.locator('#state')).toContainText('Capturing');
    if (scenario === 'freeze') await stop(page);
    else {
      await expect(page.locator('#state')).toContainText('Interrupted');
      await expect(page.locator('#connect')).toBeEnabled();
    }
    expect((await exportRun(page)).cases[0].session_generation).toBe(interrupted.session_generation + 1);
  });
}

test('sustained slow rendering preserves bounds, accounts for dropped batches and reconnects', async ({page}, testInfo) => {
  test.setTimeout(100_000);
  // Charge the main thread 45 ms per plot refresh. Leave the fixture producer,
  // lease timer, transfer promises and acquisition worker on their normal clocks.
  await page.addInitScript(() => {
    const clear = CanvasRenderingContext2D.prototype.clearRect;
    window.slowDraws = 0;
    CanvasRenderingContext2D.prototype.clearRect = function (...args) {
      if (this.canvas.id === 'wave') {
        const until = performance.now() + 45;
        while (performance.now() < until) { /* simulate synchronous drawing work */ }
        window.slowDraws++;
      }
      return clear.apply(this, args);
    };
  });
  await page.goto('/?simulate=slow-consumer');
  await expect(page.locator('#state')).toContainText('Capturing');
  await expect(page.locator('#items')).toHaveText(/^[1-9]\d*$/);
  const cdp = await page.context().newCDPSession(page);
  const samples = [];
  for (let i = 0; i < 5; i++) {
    if (i) await page.waitForTimeout(15_000);
    await cdp.send('HeapProfiler.collectGarbage');
    const {usedSize} = await cdp.send('Runtime.getHeapUsage');
    const sample = await page.evaluate(() => ({
      atMs: performance.now(), items: Number(document.querySelector('#items').textContent), draws: window.slowDraws,
    }));
    samples.push({...sample, retainedPageHeapBytes: usedSize});
    if (i) {
      expect(sample.items).toBeGreaterThan(samples[i - 1].items);
      expect(sample.draws).toBeGreaterThan(samples[i - 1].draws);
    }
  }
  // Allow startup allocations and normal GC variation across the minute.
  const heaps = samples.map(s => s.retainedPageHeapBytes);
  expect(Math.max(...heaps) - Math.min(...heaps)).toBeLessThan(4 * 1024 * 1024);
  await page.locator('#status').click();
  await expect(page.locator('#snapshot')).toContainText('gpio_items_produced');
  const stopBegan = performance.now();
  await stop(page);
  const stopAndReleaseMs = performance.now() - stopBegan;
  expect(stopAndReleaseMs).toBeLessThan(2500);
  const report = await exportRun(page, testInfo.outputPath('slow-consumer.json'));
  const c = report.cases[0], status = c.firmware_status;
  expect(report).toMatchObject({evidence_kind: 'simulation', passed: false});
  expect(c).toMatchObject({scenario: 'slow-consumer', final_state: 'STOPPED', transport_closed: true,
    error: null, checksum_errors: 0, parser_errors: 0, waveform_samples_high_water: 128,
    transfer_depth: 4, transfer_bytes: 16384, in_requests_high_water: 4, host_queue_capacity_bytes: 65536,
    block_queue_capacity: 4});
  expect(c.block_queue_high_water).toBeGreaterThan(0);
  expect(c.block_queue_high_water).toBeLessThanOrEqual(c.block_queue_capacity);
  expect(c.host_queue_high_water_bytes).toBeGreaterThan(0);
  expect(c.host_queue_high_water_bytes).toBeLessThanOrEqual(c.host_queue_capacity_bytes);
  const received = BigInt(c.received_items), missing = BigInt(c.missing_items);
  expect(received).toBeGreaterThan(0n);
  expect(missing).toBe(2n * received); // The fixture discards two out of three batches.
  expect(missing).toBe(BigInt(status.gpio_items_dropped) + BigInt(status.adc_items_dropped));
  expect(received + missing).toBe(BigInt(status.gpio_items_produced) + BigInt(status.adc_items_produced));
  expect(BigInt(c.sequence_errors)).toBe(2n * (received / 6n - 1n)); // One gap per stream after the first batch.
  for (const [id, expected] of Object.entries({items: c.received_items, loss: c.missing_items,
    sequences: c.sequence_errors, checksums: c.checksum_errors, readPeak: c.in_requests_high_water,
    queuePeak: c.host_queue_high_water_bytes + ' / ' + c.block_queue_high_water})) {
    await expect(page.locator('#' + id)).toHaveText(String(expected));
  }

  await page.locator('#connect').click();
  await expect(page.locator('#state')).toHaveText('Connected');
  await page.locator('#start').click();
  await expect(page.locator('#items')).toHaveText(/^[1-9]\d*$/);
  await stop(page);
  const next = (await exportRun(page)).cases[0];
  expect(next).toMatchObject({session_generation: c.session_generation + 1, final_state: 'STOPPED',
    transport_closed: true});
  expect(BigInt(next.received_items)).toBeLessThan(received);
  await writeFile(testInfo.outputPath('observations.json'), JSON.stringify({
    samples, stopAndReleaseMs, reconnectGeneration: next.session_generation, reconnectItems: next.received_items,
  }, null, 2) + '\n');
});

test('explicit rate pages require advertisement and export applied timing', async ({page}) => {
  await page.goto('/');
  await expect(page.locator('#state')).toContainText('Capturing');
  await stop(page);
  await page.locator('#profile').selectOption('ADC_1MHZ_GPIO_2MHZ');
  await page.locator('#connect').click();
  await expect(page.locator('#error')).toContainText('UNSUPPORTED_CONFIGURATION');
  await expect(page.locator('#start')).toBeDisabled();
  await page.locator('#scenario').selectOption('experimental-rates');
  for (const [label, hz, ticks, count] of [['2', 2000000, 4, 32], ['4', 4000000, 2, 32], ['8', 8000000, 1, 2]]) {
    await page.locator('#profile').selectOption('ADC_1MHZ_GPIO_' + label + 'MHZ');
    await page.locator('#connect').click();
    await expect(page.locator('#config option')).toHaveCount(count);
    await page.locator('#start').click();
    await expect(page.locator('#requested')).toHaveText(hz + ' / 0');
    await expect(page.locator('#applied')).toHaveText(hz + ' / 0');
    await expect.poll(async () => Number(await page.locator('#items').innerText())).toBeGreaterThan(8);
    await stop(page);
    const report = await exportRun(page);
    expect(report.passed).toBe(true);
    expect(report.cases[0].applied_timing).toMatchObject({gpio_sample_rate_hz: hz, adc_pair_rate_hz: 0,
      gpio_sample_period_ticks: ticks, timestamp_hz: 8000000});
  }
});
