---
type: report
title: Native USB RAW throughput experiments on Teensy 4.0
created: 2026-12-09
tags: [usb, firmware, performance, hardware]
related: ['[[native-usb-campaign-20261208]]']
---

# Native USB RAW throughput on Teensy 4.0

In the first matched 60-second unpaced runs, the frame-tail firmware delivered 17.70 MB/s of verified RAW payload. The original native USB firmware delivered 10.06 MB/s and stock USB Serial (CDC ACM) delivered 15.35 MB/s. All three used the same physical Teensy 4.0, host worker, generator, PRBS verifier, five-second warmup and 480 Mb/s link. MB denotes 1,000,000 bytes. [Per-job records](native-usb-throughput-20261209.json)

A second frame-tail capacity run disconnected after warmup. It produced no 60-second throughput result and restored Serial successfully. The original worker retained the SDK disconnect message without its underlying backend exception. The 2 KiB single-slot firmware completed its first run at 13.95 MB/s.

## Transfer termination

The original vendor endpoint enabled automatic zero-length packets after packet-aligned device transfers. The frame-tail profile disables them. The firmware tells the endpoint which write finishes a protocol frame. Intermediate 1 KiB writes can share a host read. If the final write is an exact multiple of the negotiated packet size, the firmware retains its last byte for the next write so even an isolated response terminates a host read. The two 1 KiB TX buffers, 8 KiB transmit budget per visit and four 16 KiB host reads are identical in both runs. The capacity images each leave 4,160 bytes free in RAM2.

The first frame-tail run averaged 4,091 bytes per host completion. The original firmware averaged 1,023. Increasing host read depth to eight on the original firmware produced 10.29 MB/s. Reducing those eight reads to 1 KiB each produced 8.34 MB/s.

The experimental profiles are on [experiment/raw-usb-throughput at f70d282](https://github.com/ThingDone/thingdaq/tree/f70d282). Build with the experiment's `firmware/tools/build_composite_usb.py --profile composite --buffer-profile frame-tail --capacity --working <directory>`. Omit `--capacity` for normal acquisition. The comparison uses `firmware/tools/run_native_usb_benchmark.py` from main and the normal Serial rollback image. [December 8 baseline](native-usb-campaign-20261208.md)
