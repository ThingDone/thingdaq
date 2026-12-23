// stdin carries one immutable request. The parent owns the loopback contract server.
import { execFile } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { promisify } from 'node:util';
// As in lifecycle-runner, the owned worker can supply Playwright via NODE_PATH.
const {chromium} = createRequire(import.meta.url)('playwright');
const req = JSON.parse(readFileSync(0, 'utf8'));
const options = {channel: process.env.WEBUSB_BROWSER_CHANNEL};
const browser = process.argv[3] ? null : await chromium.launch(options);
const context = browser ? await browser.newContext() : await chromium.launchPersistentContext(process.argv[3], options);
try {
  const page = await context.newPage();
  if (req.webusb_release && !req.simulate) {
    // The page cannot select a port or supply command arguments. Run the
    // read-only SDK probe asynchronously while bulk reads and renewals continue.
    await page.exposeFunction('benchmarkCdcStatus', async () => {
      const {stdout} = await promisify(execFile)(process.env.THINGDAQ_PYTHON,
        ['-m', 'firmware.tests.rig_native_usb_benchmark', '--cdc-status'], {timeout: 8000});
      return JSON.parse(stdout);
    });
  }
  const cdp = await context.browser()?.newBrowserCDPSession();
  await page.exposeFunction('benchmarkProcessStats', async () => {
    const stats = {};
    if (req.webusb_release) {
      const stat = readFileSync('/sys/fs/cgroup/cpu.stat', 'utf8').match(/^nr_throttled (\d+)$/m);
      if (stat) stats.throttled_periods = Number(stat[1]);
    }
    if (!cdp) return stats;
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
    return {...stats, cpu_by_pid_ns: cpuByPid, rss_bytes: rss.length === processInfo.length ?
      rss.reduce((sum, value) => sum + value, 0) : null};
  });
  await page.goto(process.argv[2] + '/experiment.json');
  const observation = await page.evaluate(async request => (await import('/benchmark.js')).collect(request), req);
  process.stdout.write(JSON.stringify(observation));
} finally {
  await context.close();
  await browser?.close();
}
