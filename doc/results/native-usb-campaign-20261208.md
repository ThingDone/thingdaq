---
type: report
title: Native bulk USB versus USB Serial on the updated rig
created: 2026-12-08
tags: [usb, firmware, performance, hardware]
related: ['[[native-usb-rig-interface-20261205]]', '[[native-usb-retest-20261204]]']
---

# Native bulk USB versus USB Serial on the updated rig

Across three matched 60-second unpaced runs on Teensy 4.0 serial `20428100`, vendor bulk USB delivered **9.94 MB/s** median verified payload versus **15.28 MB/s** for USB Serial (CDC ACM), **35.0% lower**. All six jobs passed with zero parser errors, reported losses or CPU throttling. All six restored the normal Serial firmware and verified its identity over CDC.

| Unpaced PRBS workload | Payload MB/s, median (range) | Framed MB/s, median | Host CPU, median (% of one core) | PRBS frames verified, total |
|---|---:|---:|---:|---:|
| USB Serial | 15.278 (15.257–15.340) | 15.506 | 72.7 | 682,741 |
| Vendor bulk USB | 9.938 (9.885–9.950) | 10.086 | 111.0 | 443,065 |

Both arms negotiated 480 Mb/s, warmed up for five seconds and ran with three host CPUs available. MB denotes 1,000,000 bytes. Framed throughput counts host-read protocol bytes and excludes USB bus overhead. The diagnostic generates unpaced pseudorandom GPIO payloads on the Teensy and the host verifies the data against the expected sequence.

The vendor arm requested four 16 KiB reads. All 1,772,423 completions during the measured windows were short, averaging 1,023 bytes each, with zero read timeouts. Firmware reported at most two pending transfers totaling 2,048 bytes in every run. This supports the earlier small-transfer hypothesis. The counters alone cannot attribute the throughput gap to zero-length packets.

## Paced acquisition

Across two repeats, 63 of 64 paced windows passed. Both arms delivered 1, 2, 5 and 6 MB/s of decoded data at the requested 1 MHz settings. In the second compressed physical ADC + 16-bit GPIO Serial run, the host queue grew from a high-water mark of 62 blocks at the end snapshot to its 64-block limit at final accounting. The host dropped eight ADC blocks (8,064 pairs) and four GPIO blocks (8,064 samples) after that snapshot. The rig reported zero device drops, parser errors and CPU throttling. The corresponding vendor USB window passed. Physical inputs had no external stimulus or independent timing reference.

Rates below are decimal MB/s. CDC denotes USB Serial and USB denotes the vendor bulk interface. Each table includes a repeat only if both jobs passed and neither was throttled.

### Synthetic inputs

| GPIO bits | Streams | Codec | Paired repeats | Payload MB/s (CDC / USB) | Framed MB/s (CDC / USB) | Host CPU % (CDC / USB) |
|---:|---|---|---:|---:|---:|---:|
| 8 | GPIO | RAW | 2 | 1.000 / 1.000 | 1.015 / 1.015 | 14.6 / 33.4 |
| 8 | GPIO | COMPRESSED | 2 | 1.000 / 1.000 | 0.516 / 0.516 | 15.0 / 33.4 |
| 8 | ADC + GPIO | RAW | 2 | 5.000 / 5.000 | 5.075 / 5.075 | 46.6 / 84.2 |
| 8 | ADC + GPIO | COMPRESSED | 2 | 5.000 / 5.000 | 3.575 / 3.575 | 47.7 / 80.6 |
| 16 | GPIO | RAW | 2 | 2.000 / 2.000 | 2.030 / 2.030 | 23.8 / 57.3 |
| 16 | GPIO | COMPRESSED | 2 | 2.000 / 2.000 | 1.031 / 1.031 | 23.3 / 49.2 |
| 16 | ADC + GPIO | RAW | 2 | 6.000 / 6.000 | 6.090 / 6.090 | 51.3 / 86.4 |
| 16 | ADC + GPIO | COMPRESSED | 2 | 6.000 / 6.000 | 4.091 / 4.091 | 50.3 / 83.4 |

### Hardware inputs

| GPIO bits | Streams | Codec | Paired repeats | Payload MB/s (CDC / USB) | Framed MB/s (CDC / USB) | Host CPU % (CDC / USB) |
|---:|---|---|---:|---:|---:|---:|
| 8 | GPIO | RAW | 1 | 1.000 / 1.000 | 1.015 / 1.015 | 14.8 / 33.4 |
| 8 | GPIO | COMPRESSED | 1 | 1.000 / 1.000 | 0.016 / 0.016 | 14.8 / 30.0 |
| 8 | ADC + GPIO | RAW | 1 | 5.000 / 5.000 | 5.075 / 5.075 | 47.0 / 81.1 |
| 8 | ADC + GPIO | COMPRESSED | 1 | 5.000 / 5.000 | 3.076 / 3.076 | 48.1 / 77.3 |
| 16 | GPIO | RAW | 1 | 2.000 / 2.000 | 2.030 / 2.030 | 24.3 / 58.1 |
| 16 | GPIO | COMPRESSED | 1 | 2.000 / 2.000 | 0.032 / 0.032 | 23.3 / 51.0 |
| 16 | ADC + GPIO | RAW | 1 | 6.000 / 6.000 | 6.090 / 6.090 | 51.6 / 86.1 |
| 16 | ADC + GPIO | COMPRESSED | 1 | 6.000 / 6.000 | 3.092 / 3.092 | 49.3 / 80.8 |

## Reader-stall recovery

With the reader stalled for 650 ms, both transports accounted for samples lost during the pause and drained the interrupted run in both repeats. Vendor USB restarted and passed both following 60-second captures. Serial failed the first-block check after START on both repeats, before the post-restart measurement. The sealed worker does not report the type or run ID of the item that failed that check.

## Execution

The six capacity jobs were brought forward so the first result would answer the peak-throughput question. Each repeat retains its sealed Serial/vendor ordering. The full schedule also covers 1 MHz paced GPIO and ADC acquisition and a 650 ms reader stall. The updated rig retained each job's identity and verified the normal Serial build over CDC after its cleanup flash. [Per-job results and raw evidence hashes](native-usb-campaign-20261208.json) · [Sealed schedule and rig configuration](native-usb-rig-interface-20261205.md)
