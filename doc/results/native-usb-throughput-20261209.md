---
type: report
title: Native USB RAW throughput experiments on Teensy 4.0
created: 2026-12-09
tags: [usb, firmware, performance, hardware]
related: ['[[native-usb-campaign-20261208]]']
---

# Native USB RAW throughput on Teensy 4.0

Native USB delivered **18.18 MB/s** median verified RAW payload with frame-boundary termination, the existing two 1 KiB device TX slots and eight 16 KiB host reads. Stock CDC delivered **15.31 MB/s**. All three 60-second runs passed on each transport. Native led CDC by **18.7%** and the original four-read native control by **80.8%**. The winning configuration verified 813,733 PRBS frames and recorded zero sample loss, parser errors or host read timeouts during the measurement windows. It used 105.6% of one host core, compared with 72.7% for CDC. [Per-job measurements and raw evidence hashes](native-usb-throughput-20261209.json)

## Capacity measurements

Each run used the same Teensy 4.0 (serial `20428100`), 480 Mb/s link, unpaced xorshift32 source, host verifier, five-second warmup and three-CPU rig allocation. The table reports successful, unthrottled runs. MB denotes 1,000,000 bytes. Mean completion size is total input bytes divided by completed host reads across the passing windows.

| Transport and device configuration | Host reads | Passed / attempted | Median payload MB/s (range) | Host CPU (% of one core) | Mean bytes per host completion |
|---|---:|---:|---:|---:|---:|
| CDC | kernel CDC | 3/3 | 15.31 (15.30–15.35) | 72.7 | — |
| Original native USB | 4 × 16 KiB | 1/1 | 10.06 | 111.3 | 1,023 |
| Original native USB | 8 × 16 KiB | 1/1 | 10.29 | 108.7 | 1,023 |
| Original native USB | 8 × 1 KiB | 1/1 | 8.34 | 109.7 | 585 |
| One 2 KiB slot | 4 × 16 KiB | 1/1 | 13.95 | 109.5 | 2,046 |
| One 2 KiB slot, frame-tail | 4 × 16 KiB | 1/1 | 17.99 | 106.1 | 4,091 |
| Two 1 KiB slots, frame-tail | 4 × 16 KiB | 3/4 | 17.70 (17.64–17.83) | 106.4 | 4,091 |
| Two 1 KiB slots, frame-tail | 8 × 16 KiB | 3/3 | 18.18 (18.16–18.34) | 105.6 | 4,091 |

Across capacity, acquisition and recovery, 17 of 18 jobs passed. All 18 restored the normal Serial firmware and verified its identity. One four-read frame-tail run reported an SDK disconnect after warmup and ended before its 60-second measurement. The worker retained the disconnect message and verified restoration of the Serial image. The underlying backend error was unavailable for that job. Subsequent jobs record the SDK's nested reader error if present. The failure remains in the attempt count.

## Firmware and host changes

The original vendor endpoint enabled automatic zero-length packets after packet-aligned writes. The frame-tail profile disables them and tells the endpoint which write ends a protocol frame. Intermediate 1 KiB writes can then share a host read. If the final write is an exact multiple of the negotiated packet size, the firmware retains its last byte for a separate short write so an idle reader receives the tail. With four host reads and the same two device buffers, mean completion size grew from 1,023 to 4,091 bytes.

The single-slot profile uses one 2 KiB TX buffer and doubles the vendor write limit to 2 KiB. It also uses one RX slot. The two-slot frame-tail capacity image leaves 4,160 bytes free in RAM2 and the single-slot image leaves 4,672. Increasing host queue depth from four to eight with the original firmware gained 0.23 MB/s in the screening runs. Reducing the eight host reads to 1 KiB decreased throughput to 8.34 MB/s.

## Acquisition and restart

At the requested 1 MHz setting, the normal frame-tail image with eight host reads and stock CDC each delivered 6.00 MB/s from the physical ADC and 16-bit GPIO for 60 seconds with no reported loss. Host CPU was 71.8% of one core for native USB and 51.2% for CDC. The physical inputs had no external stimulus or independent timing reference.

With a one-block host queue and a deliberate 650 ms reader pause, the winning configuration reported losses in the interrupted run, drained it, and restarted with zero pending frames. The subsequent 60-second synthetic GPIO16 RAW capture passed at 2.00 MB/s.

## Reproduction

The firmware profiles are on [experiment/raw-usb-throughput at 114fca6](https://github.com/ThingDone/thingdaq/tree/114fca6). The per-job record identifies the firmware source commit, build ID and HEX hash. Build the winner with the experiment's `firmware/tools/build_composite_usb.py --profile composite --buffer-profile frame-tail --capacity --working <directory>`. Omit `--capacity` for normal acquisition.

Use `firmware/tools/run_native_usb_benchmark.py` from main with the normal Serial rollback manifest, the experiment checkout and the selected capacity build manifest. For the winning configuration select `--transport usb --capacity --in-transfers 8 --transfer-bytes 16384 --duration 60 --warmup 5`. The CDC control uses `--transport serial --capacity` and the Serial capacity diagnostic image. [December 8 baseline](native-usb-campaign-20261208.md)
