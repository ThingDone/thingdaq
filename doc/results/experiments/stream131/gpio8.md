---
type: report
title: Stream131 USB gpio8
created: 2026-12-21
tags: [usb, stream131, gpio]
related: ['[[protocol-v3]]', '[[gpio8-8msps-20261209]]', '[[control]]']
---

# Stream131 USB gpio8

**Recommendation — defer.**

## RAW GPIO8 limit

**Physical ceiling UNVERIFIED.** No rate has a qualifying hardware screen, two independent repeats and a soak.
There is no measured delivery range or observed upper failure.

The input bank is D6–D13 only. ADC and auxiliary capture are off. Both builds use RAW, Adler-32, 600 MHz and frame-tail Composite USB. The plan uses a 480 Mb/s link, eight 16 KiB reads and 5 s warmup.

| MS/s | PIT divider | LDVAL | CPU cycles/sample | DMA MB/s | Frame µs | Protocol MB/s | ACK budget (IPG cycles) |
|---:|---:|---:|---:|---:|---:|---:|---:|
| 8 | 3 | 2 | 75 | 32 | 504 | 8.119048 | 18.75 |
| 12 | 2 | 1 | 50 | 48 | 336 | 12.178571 | 12.5 |

One 4,032-sample frame occupies 4,092 protocol bytes. Page 6 uses one 8 MHz tick per sample. Page 7 uses a START-relative 64-bit sample index, with time equal to index / 12,000,000 s. The replay checked 12,133 known samples per rate, including a 37-sample tail.

The 24 MHz PIT cannot produce 16 MHz exactly. Divide-by-one has no proven low interval to rearm the rising edge. No exact intermediate divider exists between 3 and 2. The [RT1060 reference manual](https://www.pjrc.com/teensy/IMXRT1060RM_rev3.pdf#page=3037) (§§53.4–6 and 61.3.5) describes PIT reload and the XBAR request latch. DMA acknowledgement must clear that latch before the next edge.

## Builds

- Page 6 · `thingdaq-073ab87b5d29e944` · `a5e317be546cf7fbf6b6d8c1348c87d8c5952e33`
  - ITCM 32,712 B, locals 32,832 B, heap 4,128 B, IRQ 236/256 B.
- Page 7 · `thingdaq-dc1f87b341d87300` · `a5e317be546cf7fbf6b6d8c1348c87d8c5952e33`
  - ITCM 32,696 B, locals 32,832 B, heap 4,128 B, IRQ 236/256 B.

## Limits of the evidence

No board or CPU allocation was assigned. Fixture counters model the requested windows. PIT and DMA progress, ring occupancy, pack and checksum cycles, USB backpressure, host queues and CPU were unmeasured. The first limiting stage remains unknown. No timing or pin reference was available. A missed trigger can leave sequence and sample counts continuous. Keep the profile opt-in until a physical sweep with an independent reference establishes the limit.

Only offline counter fixtures ran. They exercise accounting and cannot establish hardware throughput. No physical result is available for comparison. An authorized board assignment and a rig service are required for the live screen and both repeats.

Each window excludes warmup and STOP. Loss checks span START through drain. Unstimulated inputs leave independent cadence and pin values unverified.

| Attempt | Evidence | Window | Repetition | Fixture | Delivery | Cadence | Pin values | Rankable |
|---|---|---:|---:|---|---|---|---|---|
| 8 MS/s · attempt-f5kreanx | simulation | 10 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 8 MS/s · attempt-arod_45a | simulation | 60 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 8 MS/s · attempt-qb3zcrrz | simulation | 60 s | 2 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 8 MS/s · attempt-9t3u2mk4 | simulation | 600 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 12 MS/s · attempt-o1nbyjpc | simulation | 10 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 12 MS/s · attempt-rqi3dh6b | simulation | 60 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 12 MS/s · attempt-1gof325x | simulation | 60 s | 2 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 12 MS/s · attempt-yrut4s1y | simulation | 600 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |

## Evidence

### attempt-f5kreanx

- Case `d7e7ac3c3701c29bd78381bee7a6e4e7b69bb93e8a297a1822f4ca09fc3e6bd9`
- Evidence SHA-256 `05da35f6d72d3507e0be29ca52593c338fb6ad26c9557be056e18f0b1efcd4cb`
- Native arguments `--transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 10 --repetition 1`
- no authorized board assignment

### attempt-arod_45a

- Case `64957dbad68ac6399da196e17f24e54606784eadb9859e7bfb555f41d7f9b6e0`
- Evidence SHA-256 `66e3c625bc69460784a13f95c77919bc05d4724209e213bfebe0fcfdccadc705`
- Native arguments `--transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 1`
- no authorized board assignment

### attempt-qb3zcrrz

- Case `88847dbf1ce4e7e5ef304826c3f0dbd59552652828b807da0cb7606ee25677d8`
- Evidence SHA-256 `5e7d2cb775f3d3b81e559b62b041b171a159ac741ac35727db7ec68ade3d5798`
- Native arguments `--transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 2`
- no authorized board assignment

### attempt-9t3u2mk4

- Case `5d8f6d0640875dccfc9329cd10caa05e0ba900d738894f2c317924254d115b68`
- Evidence SHA-256 `b37b8de0531bba66c9399938015a93edb7dc49e21ec2b5d8cc897cbf00da2b77`
- Native arguments `--transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 600 --repetition 1`
- no authorized board assignment

### attempt-o1nbyjpc

- Case `8d1af851dbf3c9eb5d12984eaca0f3ac2ad5316f235bf22ccceeefd12833cd78`
- Evidence SHA-256 `55299a7868b5146ab3e46e05b117908f008719a3836a2454cad8d7a6fe48a3d3`
- Native arguments `--transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 10 --repetition 1`
- no authorized board assignment

### attempt-rqi3dh6b

- Case `fcd7c52af3d548e74c4704d5bf2015420e60e2574be31bd5615b9aaa99c5283e`
- Evidence SHA-256 `3ddcee2ba3b5285195db9a093b0476c8972361fd66c53db09a6412566188667a`
- Native arguments `--transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 1`
- no authorized board assignment

### attempt-1gof325x

- Case `2db30ca190e75276872bb65c01ff3105efd112f82b19844dfe1bc297e4488f98`
- Evidence SHA-256 `7c5376d1c5cc185482eaf6016ef919a052a3eaf7bb57e6be009dddc04bcb1498`
- Native arguments `--transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 2`
- no authorized board assignment

### attempt-yrut4s1y

- Case `ca1f099f9257eab887238a1ae34a072f0634566f991a6cba21a9861631023820`
- Evidence SHA-256 `61d1bad98a748b55742cca893738a40e378971a1c45945ead6007adfd615a046`
- Native arguments `--transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 600 --repetition 1`
- no authorized board assignment

## Reproduction

Use the recorded tooling revision and set `WORKING` to the campaign directory. Run `report --check` with the same arguments to verify the saved pair. A new run adds attempts.

```bash
python -m firmware.tools.stream131 rates
python -m firmware.tools.stream131 build
python -m firmware.tools.stream131 build --gpio8-index
python -m firmware.tools.stream131 plan --experiment gpio8 --manifest "$MANIFEST" --cell "$CELL"
python -m firmware.tools.stream131 run --experiment gpio8 --manifest "$MANIFEST" --cell "$CELL" --working "$WORKING"
python -m firmware.tools.stream131 report --experiment gpio8 --working "$WORKING"
```

Related work includes [[protocol-v3]], [release-1.3.1](https://github.com/ThingDone/thingdaq/blob/70fa15fb20b4daac4cc34cad915a68d52b507203/doc/results/release-1.3.1.md), [[gpio8-8msps-20261209]], [[control]].
