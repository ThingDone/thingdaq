---
type: report
title: Browser WebUSB validation
created: 2026-12-02
tags: [webusb, protocol-v3, simulation, validation]
related:
  - '[[composite-usb-browser-guide]]'
  - '[[composite-usb-experiment]]'
---

# Browser WebUSB validation

At `17c9eb352efc72e746d2d96b52c0c02aaf47c487`, all 28 Node tests and nine headless browser tests passed on Linux with Node 24.13.0, Playwright 1.59.1 and Chrome 152.0.7977.75. All 143 protocol generator outputs matched. JavaScript syntax checks and Ruff lint and format checks for the loopback server and generator passed.

**Physical WebUSB remains unverified.** Linux USB inventory contained no device matching experimental VID/PID `16c0:04f2`. Both exports identify the fixture backend and leave negotiated speed unknown. Rates below measure local replay.

## Capture results

| Final measurement | Healthy | Slow consumer with 45 ms per draw |
| --- | ---: | ---: |
| Elapsed (s) | 1.10 | 60.47 |
| Fixture items produced | 264 | 43,524 |
| Items received | 264 | 14,508 |
| Missing items | 0 | 29,016 |
| Sequence events | 0 | 4,834 |
| Checksum / parser errors | 0 / 0 | 0 / 0 |
| Measured items/s | 240.9 | 239.9 |
| Peak worker queue (bytes / blocks) | 432 B / 1 | 432 B / 1 |
| STOP through final STATUS (ms) | 13.5 | 15.6 |

The healthy test verified nontransparent trace pixels past the plot midpoint, captured the live waveform, then compared the stopped DOM count with the downloaded JSON and final device production. Both runs reached STOPPED and released Interface 2. Each used four 16 KiB IN requests, a 65,536-byte / four-block queue limit and a 128-sample plot.

The slow fixture discarded two of every three batches. The exported loss matched both the final device drop counters and the difference between production and receipt. Both streams reported one sequence event per gap. The export recorded `passed=false` as expected. Final DOM item, loss, sequence, checksum and queue counts matched the export.

Across 60.1 s and 601 waveform draws, each 15-second observation showed progress. Five post-GC measurements of the page's JavaScript heap ranged from 1,697,616 to 1,976,236 bytes. Worker queue peaks are measured separately above. The STOP click through visible session release took 166.3 ms. Reconnecting opened generation 2 and captured 42 new items before another clean STOP.

## Settings and reproduction

The replay advertised one combined GPIO8 and ADC setting at 600 MHz, requesting 1 million GPIO snapshots/s and 1 million ADC pairs/s. Its RLE-auto policy accepted RAW GPIO frames and its ADC stream used PACK12. Applied settings bytes were `030001030104000801010c0040420f0040420f00`. The monitor accepts advertised v3 configurations, supports RAW/RLE GPIO and RAW/PACK12 ADC, and offers 1–8 IN requests with 512, 4,096, 16,384 or 65,536 bytes per request. Display polling is selectable. The retained runs used the 512-byte endpoint persona and enabled the display.

From the experiment root, run the following with an installed Google Chrome. Playwright starts its own loopback server. For the interactive monitor, use `npm start` from `webusb/` as described in [[composite-usb-browser-guide]].

```sh
python3 tools/generate_protocol.py --check
cd webusb
npm ci
npm test
WEBUSB_BROWSER_CHANNEL=chrome npm run test:e2e
```

## Evidence fingerprints

The retained artifacts are under the Phase 05 playbook's `Working/browser-validation-17c9eb3/` directory. A normal replay writes fresh files under `webusb/build/test-results/`. Wall-clock timings and artifact hashes vary on replay.

| Input | SHA-256 |
| --- | --- |
| Served client, server and fixture binaries | `a098bfed5e49614f3928e26f18509ee793b4c543860b66a28bbea9dc79368036` |
| Experiment configuration | `7780232cddb21ba4798e827038cfc557e5fbafbbac75ecd1367144491d2c7b7a` |
| Browser tests and test configuration | `9391fe020e561d0409fdaa4eadd1120c0d14149ae2fbc9409999e5cbd91ecb7e` |

The client and test digests use `firmware.tools.build_firmware.source_fingerprint` with repository-relative paths. The test input set is `webusb/test/*.js`, `webusb/e2e/*.js`, `webusb/playwright.config.js`, `webusb/package.json` and `webusb/package-lock.json`. The configuration and artifact digests cover exact file bytes.

| Retained artifact | SHA-256 |
| --- | --- |
| `results/monitor-simulated-startup--1c344-xports-all-received-samples/waveform.png` | `f4eeb4df8e5d91aeb9e41be51fc091d7afdb336c9edc0f2f9ed41d289654f7ab` |
| `results/monitor-simulated-startup--1c344-xports-all-received-samples/healthy.json` | `f80b6df2cfcc2e5b8aa9b9f8b3737af84d19dfce4a179fbb0d2e725fcbcbcd11` |
| `results/monitor-sustained-slow-ren-d46f0-pped-batches-and-reconnects/slow-consumer.json` | `74b719931394616e9dc3c4e05277f048ad48fc0c028b4886e40e473350e649d0` |
| `results/monitor-sustained-slow-ren-d46f0-pped-batches-and-reconnects/observations.json` | `251c324c7cad89a812498e3a9a205058e3245e113b03c85f826d3a1ab2a6c38c` |
