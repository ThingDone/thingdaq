---
type: report
title: Native bulk USB versus USB Serial on the updated rig
created: 2026-12-08
tags: [usb, firmware, performance, hardware]
related: ['[[native-usb-rig-interface-20261205]]', '[[native-usb-retest-20261204]]']
---

# Native bulk USB versus USB Serial on the updated rig

Across three matched 60-second unpaced runs on Teensy 4.0 serial `20428100`, vendor bulk USB delivered **9.94 MB/s** median verified payload versus **15.28 MB/s** for USB Serial (CDC ACM), **35.0% lower**. All six capacity jobs passed with zero parser errors or reported losses.

The rig executed all 24 scheduled jobs. Vendor USB passed **54/54** cases and Serial passed **50/54**. The four failures comprise one paced Serial host-queue overflow and three Serial restart checks. Each job restored the normal Serial build and verified its identity over CDC. No job experienced cgroup CPU throttling.

| Cases passed | USB Serial | Vendor bulk USB |
|---|---:|---:|
| Unpaced PRBS capacity | 3/3 | 3/3 |
| Paced synthetic source | 24/24 | 24/24 |
| Paced physical inputs | 23/24 | 24/24 |
| 650 ms reader stall and restart | 0/3 | 3/3 |

## Unpaced capacity

| Unpaced PRBS workload | Payload MB/s, median (range) | Framed MB/s, median | Host CPU, median (% of one core) | PRBS frames verified, total |
|---|---:|---:|---:|---:|
| USB Serial | 15.278 (15.257–15.340) | 15.506 | 72.7 | 682,741 |
| Vendor bulk USB | 9.938 (9.885–9.950) | 10.086 | 111.0 | 443,065 |

Both arms negotiated 480 Mb/s, warmed up for five seconds and ran with three host CPUs available. MB denotes 1,000,000 bytes. Framed throughput counts host-read protocol bytes and excludes USB bus overhead. The diagnostic generates unpaced pseudorandom GPIO payloads on the Teensy and the host verifies the data against the expected sequence.

The vendor arm requested four 16 KiB reads. All 1,772,423 completions during the measured windows were short, averaging 1,023 bytes each, with zero read timeouts. Firmware reported at most two pending transfers totaling 2,048 bytes in every run. This supports the earlier small-transfer hypothesis. The counters alone cannot attribute the throughput gap to zero-length packets.

## Paced acquisition

Across three repeats, 95 of 96 paced windows passed. Both arms delivered 1, 2, 5 and 6 MB/s of decoded data at the requested 1 MHz settings. In the second compressed physical ADC + 16-bit GPIO Serial run, the host queue grew from a high-water mark of 62 blocks at the end snapshot to its 64-block limit at final accounting. The host dropped eight ADC blocks (8,064 pairs) and four GPIO blocks (8,064 samples) after that snapshot. The rig reported zero device drops, parser errors and CPU throttling. All three corresponding vendor USB windows and the other two Serial repeats passed. Physical inputs had no external stimulus or independent timing reference.

The tables give medians over matched repeats where both jobs passed without throttling. The physical-input medians use repeats 1 and 3 because the sealed runner graded the entire second Serial job as failed. The evidence file retains every cell. CDC denotes USB Serial and USB denotes the vendor bulk interface.

### Synthetic inputs

| GPIO bits | Streams | Codec | Paired repeats | Payload MB/s (CDC / USB) | Framed MB/s (CDC / USB) | Host CPU % (CDC / USB) |
|---:|---|---|---:|---:|---:|---:|
| 8 | GPIO | RAW | 3 | 1.000 / 1.000 | 1.015 / 1.015 | 14.6 / 33.3 |
| 8 | GPIO | COMPRESSED | 3 | 1.000 / 1.000 | 0.516 / 0.516 | 15.1 / 33.0 |
| 8 | ADC + GPIO | RAW | 3 | 5.000 / 5.000 | 5.075 / 5.075 | 47.0 / 84.1 |
| 8 | ADC + GPIO | COMPRESSED | 3 | 5.000 / 5.000 | 3.575 / 3.575 | 47.9 / 80.7 |
| 16 | GPIO | RAW | 3 | 2.000 / 2.000 | 2.030 / 2.030 | 23.8 / 57.5 |
| 16 | GPIO | COMPRESSED | 3 | 2.000 / 2.000 | 1.031 / 1.031 | 23.3 / 49.4 |
| 16 | ADC + GPIO | RAW | 3 | 6.000 / 6.000 | 6.090 / 6.090 | 51.5 / 86.3 |
| 16 | ADC + GPIO | COMPRESSED | 3 | 6.000 / 6.000 | 4.091 / 4.091 | 50.1 / 82.6 |

### Hardware inputs

| GPIO bits | Streams | Codec | Paired repeats | Payload MB/s (CDC / USB) | Framed MB/s (CDC / USB) | Host CPU % (CDC / USB) |
|---:|---|---|---:|---:|---:|---:|
| 8 | GPIO | RAW | 2 | 1.000 / 1.000 | 1.015 / 1.015 | 14.9 / 33.5 |
| 8 | GPIO | COMPRESSED | 2 | 1.000 / 1.000 | 0.016 / 0.016 | 14.8 / 30.2 |
| 8 | ADC + GPIO | RAW | 2 | 5.000 / 5.000 | 5.075 / 5.075 | 47.2 / 81.6 |
| 8 | ADC + GPIO | COMPRESSED | 2 | 5.000 / 5.000 | 3.076 / 3.076 | 48.0 / 77.3 |
| 16 | GPIO | RAW | 2 | 2.000 / 2.000 | 2.030 / 2.030 | 24.0 / 57.7 |
| 16 | GPIO | COMPRESSED | 2 | 2.000 / 2.000 | 0.032 / 0.032 | 23.2 / 50.6 |
| 16 | ADC + GPIO | RAW | 2 | 6.000 / 6.000 | 6.090 / 6.090 | 51.3 / 86.2 |
| 16 | ADC + GPIO | COMPRESSED | 2 | 6.000 / 6.000 | 3.092 / 3.092 | 49.2 / 80.9 |

## Reader-stall recovery

After a 650 ms pause, both transports accounted for lost samples and drained the interrupted run on all three repeats. Vendor USB restarted and passed all three following 60-second captures. Serial failed the first-block check after START on all three repeats, before the post-restart measurement.

A separate diagnostic repeated the Serial failure with the same firmware, settings and one-block host queue. It recorded the first item from run 2 as `HostQueueLoss` for 28,224 GPIO samples. The very next item was a valid run-2 block containing 2,016 verified samples. Serial therefore restarted on this diagnostic run, with data loss at the start of the new run. The original first-block check still failed. This diagnostic added observations to the worker and is excluded from the 108 campaign cases.

## Execution

The six capacity jobs were brought forward so the first result would answer the peak-throughput question. Each repeat retains its sealed Serial/vendor ordering. All firmware images, worker bundles and capture settings matched the sealed schedule. Of 108 scheduled cases, 105 reached the 60-second measurement. The three Serial restart failures ended earlier. [Per-job results and raw evidence hashes](native-usb-campaign-20261208.json) · [Sealed schedule and rig configuration](native-usb-rig-interface-20261205.md)
