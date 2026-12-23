// The owned worker supplies a dedicated profile with an existing localhost grant.
const {readFile} = require('node:fs/promises');

const observations = {};

async function main() {
  const [action, profile, serial, build] = process.argv.slice(2);
  let chromium;
  try { ({chromium} = require('playwright')); }
  catch (error) {
    if (error.code !== 'MODULE_NOT_FOUND') throw error;
    throw Object.assign(new Error('Playwright unavailable on worker'), {unavailable: true});
  }
  const context = await chromium.launchPersistentContext(profile, {channel: process.env.WEBUSB_BROWSER_CHANNEL});
  try {
    const page = await context.newPage();
    page.setDefaultTimeout(5000);
    await page.goto('http://localhost:8000/');
    await page.locator('#mode').selectOption('usb');
    if (!await page.evaluate(() => typeof navigator.usb?.getDevices === 'function'))
      throw Object.assign(new Error('WebUSB unavailable on worker'), {unavailable: true});
    const devices = await page.evaluate(async () => {
      const {usb_descriptors: {vid, pid}} = await (await fetch('/experiment.json')).json();
      return (await navigator.usb.getDevices())
        .filter(d => d.vendorId === vid && d.productId === pid).map(d => d.serialNumber);
    });
    if (!devices.includes(serial)) throw Object.assign(new Error('No prior grant for this serial'), {unavailable: true});
    if (devices.filter(s => s === serial).length !== 1) throw new Error('Ambiguous board serial');
    const option = page.locator('#permitted option').filter({hasText: new RegExp('(?:^| · )' + serial + '$')});
    await page.locator('#permitted').selectOption(await option.getAttribute('value'));
    const connect = async () => {
      await page.locator('#connect').click();
      await page.waitForFunction(() => !document.querySelector('#start').disabled ||
        document.querySelector('#error').textContent);
    };
    await connect();
    if (action === 'compete') {
      const error = await page.locator('#error').innerText();
      if (!/interface busy|session busy/i.test(error)) throw new Error('Competing claim: ' + error);
      return {serial, rejected: error};
    }
    const identify = async () => {
      const id = await page.locator('#identity').innerText();
      if (!id.includes(serial) || !id.includes(build) || id.includes('Simulated')) throw new Error('Wrong browser INFO: ' + id);
    };
    await identify();
    if (action === 'claim') {
      await page.locator('#disconnect').click();
      return {serial, build};
    }
    async function capture() {
      await page.locator('#start').click();
      await page.waitForFunction(() => Number(document.querySelector('#items').textContent) > 0);
    }
    async function report() {
      await page.waitForFunction(() => !document.querySelector('#connect').disabled &&
        !document.querySelector('#export').disabled);
      const download = page.waitForEvent('download');
      await page.locator('#export').click();
      return JSON.parse(await readFile(await (await download).path(), 'utf8'));
    }
    await capture();
    await page.locator('#stop').click();
    const foreground = observations.foreground = await report();
    if (!foreground.passed || foreground.evidence_kind !== 'physical') throw new Error('Foreground capture failed');
    await connect();
    await identify();
    await capture();
    const cdp = await context.newCDPSession(page);
    await cdp.send('Page.setWebLifecycleState', {state: 'frozen'});
    await new Promise(resolve => setTimeout(resolve, 5500));
    await cdp.send('Page.setWebLifecycleState', {state: 'active'});
    await page.waitForFunction(() => document.querySelector('#state').textContent.includes('Interrupted'));
    const suspended = observations.suspended = await report();
    const cell = suspended.cases[0];
    if (cell.final_state !== 'INTERRUPTED' || !cell.transport_closed || suspended.evidence_kind !== 'physical')
      throw new Error('Suspended capture failed to release the physical device');
    await connect();
    await identify();
    await capture();
    await page.locator('#stop').click();
    const restarted = observations.restarted = await report();
    if (!restarted.passed || restarted.cases[0].session_generation === cell.session_generation) throw new Error('Capture after resume failed');
    // Interrupted exports can lack final device counters. Keep that gap visible.
    const stop = cell.firmware_status;
    const accounted = stop?.state === 1 && stop.pending_frames === 0 && cell.received_items != null &&
      cell.missing_items != null && BigInt(stop.gpio_items_produced) + BigInt(stop.adc_items_produced) ===
      BigInt(cell.received_items) + BigInt(cell.missing_items);
    return {foreground, suspended, restarted, accounted};
  } finally { await context.close(); }
}
main().then(result => console.log(JSON.stringify(result))).catch(error => {
  console.log(JSON.stringify(observations));
  console.error(error.message);
  process.exitCode = error.unavailable || /Executable doesn't exist/.test(error.message) ? 2 : 1;
});
