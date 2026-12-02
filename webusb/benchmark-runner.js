// stdin carries one immutable request. The parent owns the loopback contract server.
import { chromium } from 'playwright';
import { readFileSync } from 'node:fs';
const req = JSON.parse(readFileSync(0, 'utf8'));
const options = {channel: process.env.WEBUSB_BROWSER_CHANNEL};
const browser = process.argv[3] ? null : await chromium.launch(options);
const context = browser ? await browser.newContext() : await chromium.launchPersistentContext(process.argv[3], options);
try {
  const page = await context.newPage();
  const cdp = await context.browser()?.newBrowserCDPSession();
  await page.exposeFunction('benchmarkProcessStats', async () => {
    if (!cdp) return {};
    const {processInfo} = await cdp.send('SystemInfo.getProcessInfo');
    const cpuByPid = {}, rss = [];
    for (const {id, cpuTime} of processInfo) {
      cpuByPid[id] = Math.round(cpuTime * 1e9);
      try {
        const kb = readFileSync('/proc/' + id + '/status', 'utf8').match(/^VmRSS:\s+(\d+) kB/m);
        if (kb) rss.push(Number(kb[1]) * 1024);
      } catch (err) {
        if (!['ENOENT', 'EACCES'].includes(err.code)) throw err;
      }
    }
    return {cpu_by_pid_ns: cpuByPid, rss_bytes: rss.length === processInfo.length ?
      rss.reduce((sum, value) => sum + value, 0) : null};
  });
  await page.goto(process.argv[2] + '/experiment.json');
  const observation = await page.evaluate(async request => (await import('/benchmark.js')).collect(request), req);
  process.stdout.write(JSON.stringify(observation));
} finally {
  await context.close();
  await browser?.close();
}
