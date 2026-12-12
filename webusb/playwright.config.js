import { defineConfig } from '@playwright/test';

const baseURL = 'http://127.0.0.1:8173';

export default defineConfig({
  testDir: './e2e',
  outputDir: './build/test-results',
  workers: 1,
  use: {baseURL, channel: process.env.WEBUSB_BROWSER_CHANNEL},
  webServer: {
    command: 'python3 serve.py --port 8173',
    url: baseURL + '/experiment.json',
    reuseExistingServer: false,
  },
});
