---
type: report
title: Simulated composite USB acquisition · PASS
created: 2026-12-02
tags: [usb, protocol-v3, simulation]
related:
  - '[[composite-usb-experiment]]'
---

# Simulated composite USB acquisition · PASS

Hardware USB speed, device CPU load, and physical timing are unmeasured.

GPIO totals count delivered snapshots. ADC totals count delivered pairs. Queue columns give peak occupancy and capacity.

| Chunk policy | Scenario | Passed/runs | GPIO samples | ADC pairs | Byte queue peak/cap | Block queue peak/cap | Checksum errors | Sequence errors | GPIO lost | ADC pairs lost | Result |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| packet-fragmented | healthy | 8/8 | 582912 | 64768 | 513/65536 | 4/64 | 0 | 0 | 0 | 0 | PASS |
| packet-fragmented | slow-consumer | 1/1 | 4048 | 0 | 513/65536 | 1/1 | 0 | 0 | 8096 | 0 | PASS |
| batched | healthy | 8/8 | 582912 | 64768 | 16384/65536 | 4/64 | 0 | 0 | 0 | 0 | PASS |
| batched | slow-consumer | 1/1 | 4048 | 0 | 12324/65536 | 1/1 | 0 | 0 | 8096 | 0 | PASS |

The slow consumer uses a one-block queue. Its verdict includes reconciliation of declared losses against device production.

## Reproduce

Source revision `735d66c48fe0122b64d0f4e03d3ab0e2e3bdc49d`. See [[composite-usb-experiment]] for environment setup.

```bash
python firmware/tools/composite_usb_probe.py --simulate --output ../../../teensy_daq/.maestro/playbooks/2026-12-02-Teensydaq/Working/demo-result --seed 0 --frame-count 32 --queue-capacity 65536 --markdown doc/results/composite-usb-prototype.md
```
