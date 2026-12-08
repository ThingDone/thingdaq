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

The six capacity jobs were brought forward so the first result would answer the peak-throughput question. Each repeat retains its sealed Serial/vendor ordering. The full schedule also covers 1 MHz paced GPIO and ADC acquisition and a 650 ms reader stall. The updated rig retained each job's identity and verified the normal Serial build over CDC after its cleanup flash. [Per-job results and raw evidence hashes](native-usb-campaign-20261208.json) · [Sealed schedule and rig configuration](native-usb-rig-interface-20261205.md)
