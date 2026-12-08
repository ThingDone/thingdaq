---
type: report
title: Native bulk USB versus USB Serial on the updated rig
created: 2026-12-08
tags: [usb, firmware, performance, hardware]
related: ['[[native-usb-rig-interface-20261205]]', '[[native-usb-retest-20261204]]']
---

# Native bulk USB versus USB Serial on the updated rig

The first matched unpaced run on Teensy 4.0 serial `20428100` delivered **9.88 MB/s** over vendor bulk USB and **15.28 MB/s** over USB Serial (CDC ACM). Both runs passed payload verification, loss accounting and Serial firmware restoration. This checkpoint covers one matched pair.

| 60-second PRBS window | Payload MB/s | Framed MB/s | Host CPU (% of one core) | PRBS frames verified |
|---|---:|---:|---:|---:|
| USB Serial | 15.278 | 15.506 | 73.3 | 227,370 |
| Vendor bulk USB | 9.885 | 10.032 | 110.9 | 147,099 |

Both arms negotiated 480 Mb/s, warmed up for five seconds and ran with three host CPUs available. Neither job was throttled. MB denotes 1,000,000 bytes. Framed throughput counts host-read protocol bytes and excludes USB bus overhead. The unpaced diagnostic generates pseudorandom GPIO payloads on the Teensy and the host verifies the data against the expected sequence.

The first vendor run requested four 16 KiB reads. All 588,455 completions during the measured window were short, averaging 1,023 bytes. Firmware reported at most two pending transfers totaling 2,048 bytes. This supports the earlier small-transfer hypothesis. The counters alone cannot attribute the gap to zero-length packets.

The six capacity jobs were brought forward so the first result would answer the peak-throughput question. Each repeat retains its sealed Serial/vendor ordering. The full schedule also covers 1 MHz paced GPIO and ADC acquisition and a 650 ms reader stall. The updated rig retained each job's identity and verified the normal Serial build over CDC after its cleanup flash. [Per-job results and raw evidence hashes](native-usb-campaign-20261208.json) · [Sealed schedule and rig configuration](native-usb-rig-interface-20261205.md)
