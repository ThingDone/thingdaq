---
type: analysis
title: Stream131 capture limits and output decisions for the next revision
created: 2026-12-21
tags: [stream131, teensy, usb, gpio, evidence]
related: ['[[control]]', '[[gpio8]]', '[[zero]]', '[[rle]]', '[[gpio4]]', '[[flexio4]]', '[[static]]', '[[pattern]]']
---

# Stream131 next-revision decisions

| Experiment | Branch vote | Decision | Decisive evidence | Open risk | Smallest follow-up |
|---|---|---|---|---|---|
| [control](control.md) | defer | **defer** | Retain the v1.3.1 baseline. The earlier Composite run is historical. | Current board and USB service unknown. | Screen 8 MS/s for 10 s through STOP and Serial restore. |
| [gpio8](gpio8.md) | defer | **defer** | PIT admits 8 and 12 MS/s. The 12 MS/s replay uses sample indices. | Trigger rearm and service margin at 12 MS/s. | After the matched 8 MS/s control, screen 12 MS/s with a clocked counter. |
| [zero](zero.md) | defer | **reject** | The zero trailer accepted an altered byte and saved no wire bytes. | Silent payload corruption. | Keep Adler. Measure checksum cycles on identical full frames before pursuing optimization. |
| [rle](rle.md) | defer | **defer** | Long runs shrink. Dense frames fall back to RAW. | Selection cost and backlog across bursts. | Measure one alternating burst and drain at 12 MS/s after a constant background. |
| [gpio4](gpio4.md) | defer | **defer** | Packing halves payload while retaining a page and one DMA read per snapshot. | Unpack cost and loss of four lanes. | Compare both widths at 8 MS/s on identical upper bits and record host CPU. |
| [flexio4](flexio4.md) | defer | **defer** | Eight snapshots per request reduce modeled DMA traffic. | Lane order, missed edges and shared clock contention. | Compare GPIO2 and FlexIO2 at 8 MS/s against one independent four-bit counter. |
| [static](static.md) | defer | **defer** | Masked updates and release passed in simulation. | Pin levels, write latency and input loss under load. | Trace a walking bit through STOP and release against a no-drive control. |
| [pattern](pattern.md) | defer | **defer** | Register replay exercised wrap, STOP and refill faults. | Jitter, START phase, bus contention and reduced buffering. | Trace two 35 µs plays against START with both ADCs and GPIO8 active. |

The campaign retained 112 distinct attempts. The grader excluded 112 from hardware rankings and recorded 0 verified failures.

**Physical delivery is UNVERIFIED.** All attempts used simulated counters. No qualifying 10 s screen, pair of 60 s repeats or 600 s confirmation establishes a rate per pin. No reproducible hardware failure bounds the range. The campaign lacked an authorized fixture. Keep v1.3.1 unchanged.

## Acquisition

The [earlier Composite run](https://github.com/ThingDone/thingdaq/blob/70fa15fb20b4daac4cc34cad915a68d52b507203/doc/results/release-1.3.1.md) delivered 480,037,824 GPIO8 snapshots in 60.0044 s (about 8.000 MS/s per pin). It is outside this comparison. The matched control and candidate both request 8 MS/s. No measured improvement follows from a higher setting.

**Full-frame model.** Each 4,032-snapshot frame adds 60 bytes. Rates exclude USB link overhead. Useful bits count all active pins. Host CPU, independent timing and pin fidelity require a live trace.

| Path | Target MS/s per pin | Useful Mbit/s | Wire MB/s | DMA MB/s | Source case |
|---|---:|---:|---:|---:|---|
| flexio4 | 8 | 32 | 4.119 | 4 | [b63db8f1066f](flexio4.json) |
| flexio4 | 12 | 48 | 6.179 | 6 | [0cddcdd025e8](flexio4.json) |
| flexio4 | 16 | 64 | 8.238 | 8 | [eac5663ffbab](flexio4.json) |
| flexio4 | 20 | 80 | 10.298 | 10 | [268601236d78](flexio4.json) |
| flexio4 | 24 | 96 | 12.357 | 12 | [9513e2c418fb](flexio4.json) |
| gpio4 | 8 | 32 | 4.119 | 32 | [02c1620fc342](gpio4.json) |
| gpio4 | 12 | 48 | 6.179 | 48 | [a969f871882e](gpio4.json) |
| gpio8 | 8 | 64 | 8.119 | 32 | [d7e7ac3c3701](gpio8.json) |
| gpio8 | 12 | 96 | 12.179 | 48 | [8d1af851dbf3](gpio8.json) |

GPIO2 samples D6–D13. The 24 MHz PIT divides by three or two. It cannot generate 16 MHz exactly and divide-by-one lacks proven rearm. Page 6 uses ticks, higher pages use sample indices. Neither proves edge timing.

[Packed GPIO4](gpio4.json) retains D10–D13 (GPIO2 bits 0,2,1,3). The frame falls from 4,092 to 2,076 bytes. At the 8 MS/s setting, host payload decode alone ran at 1014.9 versus 314.5 MS/s for eight versus four pins. Those microbenchmarks exclude USB, packing and application work.

FlexIO2 swaps the middle lanes of D10/D12/D11/D13. SHIFTBUF3 uses DMAMUX 65 and eDMA 2. Only 8 and 12 MS/s have GPIO2 peers. Higher targets depend on an exact shared root. Check D13 loading on the bare board. FlexIO2 host load remains unmeasured.

## Integrity and compression

[Zero trailer](zero.json) kept four trailer bytes and saved zero wire bytes. Of 8 matched pairs, 0 eligible repeats support a CPU or rate delta. The gain is unknown. At offset 73, sample 17 changed from 0x57 to 0x56. Adler rejected the frame and zero accepted it. Sequence and length survived. Reject unchecked delivery for production.

[Synthetic RLE](rle.json) helps when the frame averages more than three samples per run. Constant input fell from 12,373 to 252 wire bytes. Noise still needed 12,373. Workload-independent streaming must budget for RAW plus selection work.

**Burst simulation** at 12 MS/s assumes 10 MB/s service. Three dense bursts alternate with constant recovery. The shortest recovery leaves backlog. Neither sustained physical RLE delivery nor a physical burst limit was measured.

| Recovery ms | Longest clean ms | First loss ms |
|---:|---:|---:|
| 5.376 | 86.016 | 172.032 |
| 43.008 | 172.032 | 344.064 |
| 172.032 | 172.032 | 344.064 |

## D16–D23 during acquisition

Both APIs default off. Require a board-bound bare Composite build and a protected or isolated fixture. Exclude buffered Rev C, ambiguous carriers and GPIO16 input. The retained images authorize no drive. Both arms request D6–D13 RAW at 4 MS/s and two 1 MS/s ADCs. Physical input interference, drive, mapping, held levels, release, latency, phase and jitter remain **UNVERIFIED**.

| Active build | ITCM B | Locals free B | Heap free B |
|---|---:|---:|---:|
| [static `thingdaq-6a19023605d7bc18`](inputs.json) | 32,344 | 32,832 | 4,128 |
| [pattern `thingdaq-d5bdfd02854ae298`](inputs.json) | 32,200 | 33,024 | 4,128 |

[Static](static.json) uses enable, masked write, status and release. Each write toggles GPIO1 once. STOP holds the latch. The host simulator recorded 27 writes with median 1.105 ms and p95 1.130 ms. Simulated drain succeeded.

[Preloaded](pattern.json) adds program, upload, arm, progress and clear. PIT1 drives a 1 µs schedule via XBAR, DMAMUX 31 and eDMA 3. Two 1,024-segment slots and three 1,024-word DMA blocks reduce linked packet capacity from 200 to 192 pages versus its ordinary build. The fake register observer checked 1,185,000,210 ticks. Verify actual edges and refill margin under USB load.

## Reproduction and provenance

Each branch stands alone. Use its report commit for tooling and the recorded source for firmware (the control uses v1.3.1). Each source already contains its parent. Use the branch-local SDK and the matching build flags and HEX digests in [inputs.json](inputs.json) and the case records. Do not add gains across branches.

| Branch | Parent | Source | Report | Snapshots |
|---|---|---|---|---|
| `experiment/stream131-lab` | [c50731f6c8](https://github.com/ThingDone/thingdaq/commit/c50731f6c8378a04e3018b18d33b7e77ebf0d5c5) | [c50731f6c8](https://github.com/ThingDone/thingdaq/commit/c50731f6c8378a04e3018b18d33b7e77ebf0d5c5) | [d7e4c9192d](https://github.com/ThingDone/thingdaq/commit/d7e4c9192d94276dcf2cf937f8a86f0439d74f5e) | [[control]] · [MD](control.md) · [JSON](control.json) |
| `experiment/stream131-gpio8` | [c50731f6c8](https://github.com/ThingDone/thingdaq/commit/c50731f6c8378a04e3018b18d33b7e77ebf0d5c5) | [a5e317be54](https://github.com/ThingDone/thingdaq/commit/a5e317be546cf7fbf6b6d8c1348c87d8c5952e33) | [e64ccaa8ba](https://github.com/ThingDone/thingdaq/commit/e64ccaa8ba990d5328428e792bef0fa3a71bd612) | [[gpio8]] · [MD](gpio8.md) · [JSON](gpio8.json) |
| `experiment/stream131-zero` | [a5e317be54](https://github.com/ThingDone/thingdaq/commit/a5e317be546cf7fbf6b6d8c1348c87d8c5952e33) | [adbbcd0179](https://github.com/ThingDone/thingdaq/commit/adbbcd01791dc2e42604a747fff2e57e2f65319b) | [dbb36983ba](https://github.com/ThingDone/thingdaq/commit/dbb36983ba5a8525eb7d37a3975505a58d14b307) | [[zero]] · [MD](zero.md) · [JSON](zero.json) |
| `experiment/stream131-rle` | [a5e317be54](https://github.com/ThingDone/thingdaq/commit/a5e317be546cf7fbf6b6d8c1348c87d8c5952e33) | [e5e3e91387](https://github.com/ThingDone/thingdaq/commit/e5e3e9138798686be5a234754cfa84749bd173c0) | [41cf991deb](https://github.com/ThingDone/thingdaq/commit/41cf991deba016267f0f035ed5953a6bcc2df6cb) | [[rle]] · [MD](rle.md) · [JSON](rle.json) |
| `experiment/stream131-gpio4` | [a5e317be54](https://github.com/ThingDone/thingdaq/commit/a5e317be546cf7fbf6b6d8c1348c87d8c5952e33) | [62f991e002](https://github.com/ThingDone/thingdaq/commit/62f991e002722a4aea7fa39030ad8b1311bdc9f4) | [4361b31490](https://github.com/ThingDone/thingdaq/commit/4361b31490fbaa0e5bd27b08203550919788f25b) | [[gpio4]] · [MD](gpio4.md) · [JSON](gpio4.json) |
| `experiment/stream131-flexio4` | [62f991e002](https://github.com/ThingDone/thingdaq/commit/62f991e002722a4aea7fa39030ad8b1311bdc9f4) | [4a2275d384](https://github.com/ThingDone/thingdaq/commit/4a2275d3841d9054ea0989ec63e17fd5f8b36820) | [73b39782a9](https://github.com/ThingDone/thingdaq/commit/73b39782a9737febc3889a9cef736d6da88c0824) | [[flexio4]] · [MD](flexio4.md) · [JSON](flexio4.json) |
| `experiment/stream131-static` | [c50731f6c8](https://github.com/ThingDone/thingdaq/commit/c50731f6c8378a04e3018b18d33b7e77ebf0d5c5) | [d85fff859c](https://github.com/ThingDone/thingdaq/commit/d85fff859cc144c57bdf99145639aede3b1a05cd) | [f20d156f22](https://github.com/ThingDone/thingdaq/commit/f20d156f22c58dd35a2541684eb8dd92f79efcc5) | [[static]] · [MD](static.md) · [JSON](static.json) |
| `experiment/stream131-pattern` | [d85fff859c](https://github.com/ThingDone/thingdaq/commit/d85fff859cc144c57bdf99145639aede3b1a05cd) | [54e49a52ae](https://github.com/ThingDone/thingdaq/commit/54e49a52ae82e37420d14a17b9cd18d848e34bb3) | [b6d0ee0fbe](https://github.com/ThingDone/thingdaq/commit/b6d0ee0fbede213ba5d0fbf65f1b679235e95eee) | [[pattern]] · [MD](pattern.md) · [JSON](pattern.json) |

With the eight branch histories fetched, run from the results root using the SDK environment.

```bash
PYTHONPATH=daq_api/src:. "$PY" -m firmware.tools.stream131 compare --check
```

The [comparison data](comparison.json) retains attempt IDs, case hashes, exclusions, separate duration statistics, matched arms and bounds. Null means unverified. Each confirmed rate requires a screen, two independent repeats and a soak with full recovery. Pass `--index` with the private campaign index to regrade the original counters. Snapshot navigation redirects two cross-branch references to pinned documents.
