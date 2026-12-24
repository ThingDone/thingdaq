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

async function exportRun(page, artifact, kind = 'simulation') {
  const downloaded = page.waitForEvent('download');
  await page.locator('#export').click();
  const download = await downloaded;
  expect(download.suggestedFilename()).toMatch(new RegExp('^thingdaq-' + kind + '-.*\\.json$'));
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

async function mockDevice(page, scenario = 'healthy') {
  await switchToUSB(page);
  await page.evaluate(async scenario => {
    const {SimulatedUSB} = await import('/simulation.js');
    const json = async path => (await fetch(path)).json();
    const usb = navigator.usb;
    const {device} = new SimulatedUSB(await json('/experiment.json'), await json('/fixtures-v3.json'), scenario);
    usb.device = device;
    usb.interfaces = [];
    for (const method of ['claimInterface', 'releaseInterface']) {
      const original = device[method].bind(device);
      device[method] = number => {
        usb.interfaces.push([method, number]);
        return original(number);
      };
    }
    const {record, sealFrame, writeFields} = await import('/protocol.js');
    const {layouts, FrameKind, ErrorCode, CommandKind} = await import('/generated-v3.js');
    usb.carrierReads = [];
    const write = device.transferOut.bind(device);
    device.transferOut = (ep, bytes) => {
      const {kind} = record('header', bytes);
      if (kind === CommandKind.GET_CARRIER) usb.carrierReads.push([device.generation, device.started]);
      return write(ep, bytes);
    };
    const read = device.transferIn.bind(device);
    device.transferIn = async (...args) => {
      const result = await read(...args);
      if (usb.stallNextRead) {
        usb.stallNextRead = false;
        return {status: 'stall'};
      }
      if (usb.rejectCarrier && result.data) {
        const {kind, request_id, run_id} = record('header', new Uint8Array(result.data.buffer));
        if (kind === FrameKind.GET_CARRIER_RESPONSE) {
          const bytes = device.fixtures.get('get_carrier-unsupported.bin').slice();
          writeFields(bytes, 'header', 0, {request_id, run_id});
          writeFields(bytes, 'error_response', layouts.header.size, {error_code: ErrorCode.BUSY});
          result.data = new DataView(sealFrame(bytes).buffer);
        }
      }
      if (usb.finalMutation && result.data && !device.started) {
        const bytes = new Uint8Array(result.data.buffer, result.data.byteOffset, result.data.byteLength);
        if (record('header', bytes).kind === FrameKind.GET_STATUS_RESPONSE) {
          writeFields(bytes, 'status_response', layouts.header.size, usb.finalMutation);
          sealFrame(bytes);
          usb.finalMutation = null;
        }
      }
      return result;
    };
    const close = device.close.bind(device);
    device.close = () => { usb.pendingAtClose = device.reads.length; return close(); };
  }, scenario);
  await page.locator('#connect').click();
  await expect(page.locator('#state')).toHaveText('Connected');
}

test('bulk IN stall closes pending reads and reconnect claims a fresh vendor generation', async ({page}) => {
  await mockDevice(page);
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

for (const [name, fields, reason, interrupted] of [
  ['DMA error', {diagnostic_validity: 1n << 30n, adc_dma_error_events: 1n}, /adc_dma_error_events=1/, false],
  ['contradictory drops', {gpio_frames_dropped: 1n, gpio_items_dropped: 4n}, /GPIO.*drops/, true],
]) {
  test('final STATUS ' + name + ' fails export, drains reads and permits reconnect', async ({page}) => {
    await mockDevice(page);
    await page.locator('#display').uncheck();
    await page.locator('#start').click();
    await expect(page.locator('#state')).toContainText('display off');
    const generation = await page.evaluate(fields => {
      navigator.usb.finalMutation = fields;
      return navigator.usb.device.generation;
    }, fields);
    await page.locator('#stop').click();
    await expect(page.getByRole('alert')).toHaveText(reason);
    await expect(page.locator('#connect')).toBeEnabled();
    await expect(page.locator('#state')).toContainText(interrupted ? 'Interrupted' : 'Stopped');
    await expect(page.locator('#items')).toHaveText(/^[1-9]\d*$/);
    await expect(page.locator('#loss')).toHaveText(interrupted ? /Unknown/ : '0');
    const failed = await exportRun(page, undefined, 'physical');
    expect(failed.passed).toBe(false);
    const c = failed.cases[0];
    expect(c).toMatchObject({passed: false, display_enabled: false, transport_closed: true,
      final_state: interrupted ? 'INTERRUPTED' : 'STOPPED', missing_items: interrupted ? null : '0',
      received_items: await page.locator('#items').innerText(), observed_missing_items: '0',
      error: await page.getByRole('alert').innerText()});
    if (!interrupted) expect(c.firmware_status.adc_dma_error_events).toBe('1');
    expect(await page.evaluate(() => navigator.usb.pendingAtClose)).toBeGreaterThan(0);
    expect(await page.evaluate(() => navigator.usb.device.reads.length)).toBe(0);
    await page.locator('#connect').click();
    await page.locator('#start').click();
    await stop(page);
    await expect(page.locator('#error')).toBeEmpty();
    const healthy = await exportRun(page, undefined, 'physical');
    expect(healthy.passed).toBe(true);
    expect(healthy.cases[0].session_generation).toBe(generation + 1);
  });
}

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
    error: expect.stringContaining('gpio_items_dropped='), checksum_errors: 0, parser_errors: 0, waveform_samples_high_water: 128,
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
  for (const [label, hz, ticks, count] of [['2', 2000000, 4, 32], ['4', 4000000, 2, 28], ['8', 8000000, 1, 2]]) {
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

test('page zero follows INFO on reconnect with the same USB IDs and legacy advertisement', async ({page}) => {
  await mockDevice(page, 'experimental-rates');
  for (const version of ['1.4.0', '1.3.1']) {
    await page.locator('#disconnect').click();
    await page.locator('#profile').selectOption('ADC_1MHZ_GPIO_4MHZ');
    await page.evaluate(async version => {
      const {layouts, EXPERIMENTAL_CONFIGURATIONS} = await import('/generated-v3.js');
      const {record, sealFrame, writeFields, unhex} = await import('/protocol.js');
      const device = navigator.usb.device;
      const info = device.fixtures.get('info-response.bin');
      const length = layouts.info_response.fields.firmware_version[2];
      writeFields(info, 'info_response', layouts.header.size,
        {firmware_version: new TextEncoder().encode(version.padEnd(length, '\0'))});
      sealFrame(info);
      device.page = id => EXPERIMENTAL_CONFIGURATIONS.filter(raw => record('settings', unhex(raw)).rate_profile === id);
    }, version);
    await page.locator('#connect').click();
    await expect(page.locator('#identity')).toContainText(version);
    const options = page.locator('#config option');
    await expect(options.filter({hasText: 'GPIO8 + ADC · inputs'})).toHaveCount(version === '1.4.0' ? 0 : 4);
    await expect(options.filter({hasText: 'GPIO8 + ADC · synthetic'})).toHaveCount(4);
    await expect(options.filter({hasText: 'GPIO16 + ADC · inputs'})).toHaveCount(4);
    await expect(options.filter({hasText: 'GPIO8 · inputs'})).toHaveCount(4);
  }
});

for (const [scenario, message] of [
  ['healthy', /Build AUTO.*Path DIRECT.*NO_MATCH.*NONE/],
  ['carrier-buffered', /Build AUTO.*Path BUFFERED.*MATCH.*NONE/],
  ['carrier-legacy', /unavailable/i],
]) {
  test('carrier discovery expires on reconnect: ' + scenario, async ({page}) => {
    await mockDevice(page, scenario);
    const result = page.locator('#carrierResult');
    const reads = scenario === 'carrier-legacy' ? [[1, false]] : [[1, false], [1, true]];
    await page.locator('#carrier').click();
    await expect(result).toHaveText(message);
    for (const run of [1, 2]) {
      if (run === 2) {
        await page.locator('#connect').click();
        await expect(result).toHaveText('—');
      }
      await page.locator('#start').click();
      await expect(page.locator('#items')).toHaveText(/^[1-9]\d*$/);
      const before = Number(await page.locator('#items').innerText());
      await page.locator('#carrier').click();
      await expect(result).toHaveText(run === 1 ? message : /before START/i);
      expect(await page.evaluate(() => navigator.usb.carrierReads)).toEqual(reads);
      await expect.poll(async () => Number(await page.locator('#items').innerText())).toBeGreaterThan(before);
      await stop(page);
      const report = await exportRun(page, undefined, 'physical');
      expect(report.passed).toBe(true);
      expect(report.cases[0].firmware_status.run_id).toBe(run);
    }
  });
}

test('matched carrier rejection is local to the readout', async ({page}) => {
  await mockDevice(page);
  await page.locator('#carrier').click();
  await expect(page.locator('#carrierResult')).toContainText('DIRECT');
  await page.locator('#start').click();
  await page.evaluate(() => { navigator.usb.rejectCarrier = true; });
  await page.locator('#carrier').click();
  await expect(page.locator('#carrierResult')).toHaveText(/rejected.*BUSY/i);
  await expect(page.locator('#state')).toContainText('Capturing');
  await page.locator('#status').click();
  await expect(page.locator('#snapshot')).toContainText('"run_id": 1');
  await stop(page);
  expect((await exportRun(page, undefined, 'physical')).passed).toBe(true);
  expect(await page.evaluate(() => navigator.usb.carrierReads)).toEqual([[1, false], [1, true]]);
});

test('a latched DIR fault survives reconnect and explains the reset', async ({page}) => {
  await page.goto('/?simulate=carrier-fault');
  for (let i = 0; i < 2; i++) {
    await expect(page.locator('#state')).toHaveText('Connected');
    await expect(page.locator('#carrierResult')).toHaveText('—');
    await page.locator('#carrier').click();
    await expect(page.locator('#carrierResult')).toHaveText(/BUFFERED.*DIR.*reset/i);
    await page.locator('#disconnect').click();
    if (!i) await page.locator('#connect').click();
  }
});

test('an unavailable GPIO path still allows ADC capture', async ({page}) => {
  await page.goto('/?simulate=carrier-unavailable');
  await expect(page.locator('#state')).toHaveText('Connected');
  await page.locator('#carrier').click();
  await expect(page.locator('#carrierResult')).toHaveText(/UNAVAILABLE.*CLOCK_UNAVAILABLE.*NONE/);
  const adc = page.locator('#config option').filter({hasText: /^ADC · inputs/}).first();
  await page.locator('#config').selectOption(await adc.getAttribute('value'));
  await page.locator('#start').click();
  await expect(page.locator('#state')).toContainText('Capturing');
  await stop(page);
  const report = await exportRun(page);
  expect(report.passed).toBe(true);
  expect(BigInt(report.cases[0].firmware_status.adc_frames_produced)).toBeGreaterThan(0n);
  expect(BigInt(report.cases[0].firmware_status.gpio_frames_produced)).toBe(0n);
});
