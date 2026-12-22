---
type: report
title: Preloaded D16–D23 patterns during combined acquisition
created: 2026-12-21
tags: [stream131, gpio, dma, usb]
related: ['[[static]]', '[[output_idea]]', '[[protocol-v3]]', '[[hardware-safety]]']
---

# Preloaded D16–D23 patterns during combined acquisition

**Recommendation — defer.** Physical performance is **UNVERIFIED**.
The campaign ran offline because there was no authorized board assignment. No flash, drive,
rig job or recovery took place. The clean pattern image has zero board and
fixture IDs. It cannot arm a physical bank. The extension defaults off.

## What preloading buys

The [[static]] simulator took 1.105 ms median and 1.130 ms p95 over 27 host
writes. Here two one-microsecond segments alternate 0x55 and 0xAA for
605 million steps in the longest replay with one ARM and no per-edge host
transactions. This demonstrates the scheduling benefit proposed in
[[output_idea]]. Neither simulation measures physical latency.

Under [[protocol-v3]], two slots each hold 1,024 segments. Each duration and
the entire cycle must fit 1–4,294,967,295 µs. An idle byte sets the prior state.
Repeat 1 plays once, N plays N times and 0 runs until STOP. Finite duration
times eight must fit an unsigned 64-bit timestamp. COMMIT checks the generation,
segment order, count, duration and checksum before replacing the active slot.

## Linked budgets

| Build | ITCM B | Locals B | Heap B | USB IRQ B | Packet pages | Empty pool ms |
|---|---:|---:|---:|---:|---:|---:|
| ordinary `thingdaq-ddbce6a9a6cad337` | 32,184 | 32,832 | 4,128 | 236 | 200 | 100.800 |
| pattern `thingdaq-d5bdfd02854ae298` | 32,200 | 33,024 | 4,128 | 236 | 192 | 96.768 |

Two diagnostic builds used 33,272 and 33,016 ITCM bytes. A second 32 KiB
bank left just 256 bytes for locals. Moving cold paths including synthetic work
to flash restored the stack floor. The estimated pattern IRQ uses 180 B
against a 256 B budget. These estimates cannot establish worst-case nesting.

Reserving 16 KiB each from DTCM and OCRAM costs eight 4 KiB packet pages.
At 8 MB/s of RAW payload, 4,032 bytes per page gives 4.032 ms less buffering.
This is a capacity bound. Concurrent USB service and stalls remain unmeasured.

PIT1 feeds ADC_ETC and XBARA1 output 1. DMAMUX 31 and eDMA channel 3
are exclusive with GPIO16. The 3 × 1,024 cache-flushed toggle words
require one refill per 1,024 µs on average, or 614,400 shared cycles at
600 MHz. GPIO service also recurs every 604,800 cycles. Output adds at
least 2 million bus beats/s to the 12 million input floor. Arbitration,
refill deadlines and interrupt latency need hardware measurement at full rate.

## Offline acquisition and waveform coverage

The target is 1 MHz output with RAW D6–D13 at 4 MS/s and both ADCs at
1 MS/s each. USB geometry is eight 16 KiB transfers and 64 KiB reads.
The independent C++ observer compared the fake GPIO1 latch against a
separate pin map and segment loop on all **1,185,000,210** emitted ticks.
The simulator checked **53,458** samples across bounded prefixes
(up to 4,096 per run) plus final state and count. Each attempt decoded one
simulated frame of 1,008 ADC pairs and one of 4,032 GPIO samples.

All full-run input counters, rates, CPU and drain metrics in the JSON are
constructed fixtures. They reconcile four snapshots per pair, zero dropped
frames or items and empty queues through STOP. Physical loss, delivery,
edge order, phase, jitter and held levels remain UNVERIFIED.

Windows exclude 5 s warmup. Emissions include warmup. Input totals include
warmup and a constructed STOP tail of 32 ADC pairs and 128 GPIO samples.
Walk advances one bit every 16 µs. Long holds 0x01 for 1,000,003 µs then
0xFF for 2,000,011 µs. Finite and indefinite use 10/5/20 µs at 0x01/05/00.
Finite ends after two plays at timestamp 560 while capture continues.

| Program | Window s | Rep | Emitted | Held | ADC pairs | GPIO samples | Attempt |
|---|---:|---:|---:|---:|---:|---:|---|
| off | 10 | 1 | 0 | inputs | 15,000,032 | 60,000,128 | attempt-e3uz17xm |
| off | 60 | 1 | 0 | inputs | 65,000,032 | 260,000,128 | attempt-q7pojv3b |
| off | 60 | 2 | 0 | inputs | 65,000,032 | 260,000,128 | attempt-rf3hpdtm |
| walk | 10 | 1 | 15,000,000 | 0x08 | 15,000,032 | 60,000,128 | attempt-uictjlve |
| walk | 60 | 1 | 65,000,000 | 0x08 | 65,000,032 | 260,000,128 | attempt-rtr0w0x5 |
| walk | 60 | 2 | 65,000,000 | 0x08 | 65,000,032 | 260,000,128 | attempt-jovyocak |
| long | 10 | 1 | 15,000,000 | 0xFF | 15,000,032 | 60,000,128 | attempt-63mrdid6 |
| long | 60 | 1 | 65,000,000 | 0xFF | 65,000,032 | 260,000,128 | attempt-_fitg4nq |
| long | 60 | 2 | 65,000,000 | 0xFF | 65,000,032 | 260,000,128 | attempt-3g5nh3md |
| every | 10 | 1 | 15,000,000 | 0xAA | 15,000,032 | 60,000,128 | attempt-ltjfr2ot |
| every | 60 | 1 | 65,000,000 | 0xAA | 65,000,032 | 260,000,128 | attempt-sq9uttg3 |
| every | 60 | 2 | 65,000,000 | 0xAA | 65,000,032 | 260,000,128 | attempt-u0lmdzus |
| every | 600 | 1 | 605,000,000 | 0xAA | 605,000,032 | 2,420,000,128 | attempt-3irqg9x6 |
| finite | 10 | 1 | 70 | 0x00 | 15,000,032 | 60,000,128 | attempt-82kz7m55 |
| finite | 60 | 1 | 70 | 0x00 | 65,000,032 | 260,000,128 | attempt-_57pmeth |
| finite | 60 | 2 | 70 | 0x00 | 65,000,032 | 260,000,128 | attempt-eijp6z5i |
| indefinite | 10 | 1 | 15,000,000 | 0x05 | 15,000,032 | 60,000,128 | attempt-c28attwr |
| indefinite | 60 | 1 | 65,000,000 | 0x00 | 65,000,032 | 260,000,128 | attempt-9f_tz753 |
| indefinite | 60 | 2 | 65,000,000 | 0x00 | 65,000,032 | 260,000,128 | attempt-au9ezhem |

## Separate every-tick probes

| Probe | Emitted | Held | Fault | Released |
|---|---:|---:|---:|---|
| stall | 2,000,000 | 0xAA | 0 | True |
| underrun | 3,072 | 0xAA | 1 | True |
| dma | 2,049 | 0x55 | 2 | True |
| acquisition | 3,333 | 0x55 | 3 | True |
| restart | 12,289 | 0x55 | 0 | True |

Stall skips host polling with healthy refill. It does not model USB saturation.
With refill suppressed the ring stops after three blocks. STOP and faults
disable triggers before retiring DMA and reading the actual latch. CLEAR
returns the pins to inputs. After each register replay the same peer rejected
a stale completion and emitted a fresh one-tick program. Lease loss releases
the bank. Reconnect requires explicit upload and ARM. Reset and power loss
carry no hold guarantee.

Before adoption, require a bound bare board and protected or isolated loads
under [[hardware-safety]]. Match an independent trace to START and check
four GPIO samples per interval, a 1,000 ns period, ±50 ns edge error,
±125 ns phase error and zero state errors outside edge bands. Repeat the
full schedule with the same inputs and measure USB stalls and drain.

## Evidence

Tested source `54e49a52ae82e37420d14a17b9cd18d848e34bb3` against release `fddfd6ad15d01d004cd3942965784223f531aa91`.
The [JSON report](pattern.json) includes build hashes, flags, settings,
SDK and runner identities, per-stream accounting and unranked verdicts.

| Attempt | Case ID | Fixture SHA-256 |
|---|---|---|
| attempt-e3uz17xm | `3adaffd7d41fef022e2bd891564cf4fc3deae9d6bf0dcd497e3b3474eb769abe` | `e4167fc9d78d7165ef9ea474f390d4d89d282326fb40f01274924feda22c02f2` |
| attempt-q7pojv3b | `96ace0549be30c3a6c9d91bd0571d138f674417f29bce4728492e50f69ad8833` | `6ac7e91afa0d6f8a3465c3d3534893c026849051b91424636bf1bb3d3b871bee` |
| attempt-rf3hpdtm | `f76185f59dc99f55bc7f1d8de97f340781069d5f739cd85036e8b0ed318ade0b` | `1a53fca22da7ef61ab481fb95b6816cdf84dcb0001b59dbdc3515318de91808a` |
| attempt-uictjlve | `7ce456bed39071af8cee1a9b201c877955287feb68823ae9c36c943009ea7659` | `f72e49ddac9ef5697c8d36a4129141e3ded8baf9ecf43a0ca605af5e0e60f88f` |
| attempt-rtr0w0x5 | `090957462d3039742208e4d381e6e6e59517276e1acda87dfa35ad4d59725f3e` | `7196f2ce7372494e378ef860f4626ae4ad341657010017529395544cf0a6540c` |
| attempt-jovyocak | `24cdf66fba12445571b90b13b1894dccaa92579a3be496a84c2fed943fbe555b` | `eb15ca0cd56214d36c4639b59b3437b2fe5a00d0739ad3ce8742820a69c7eb1d` |
| attempt-63mrdid6 | `631b11bab4ec2fd57027449622a254ead91da893556b4694e5774bf0e40de9f0` | `ffb082f4c6fe411fdb82fad264126058cc23d30c8b735d4765063f1a4927217a` |
| attempt-_fitg4nq | `9d79f0ecfadc66e97082fe330be9fae4f0cbf75ef470f217cd79bb344e009955` | `59a330837fadb783dca2ff939bbdd12e2e2c52a06a1b91486c2713fd25f8f063` |
| attempt-3g5nh3md | `b148b4bbd486253c8544b5f7b39526cd48237c551fc8dade6ebc6d029225bf51` | `34dc518c57956385535de7926513f9425ca8762dbaf172703c224edf3f8c4e4a` |
| attempt-ltjfr2ot | `a1c3dee25bbcc0dba3480074609bbacde2a937c4b67325b987057f41ecad9050` | `7918933fc02b1f27b7f7fbcde45c91f1bbafd281744a13e36127f3a4f582189d` |
| attempt-sq9uttg3 | `3751bf0f9b13d40ee4df8c51fea9a01dc005db982b33c9bc406687c2ed23f362` | `9fd115a2bfd57a8177c2916ec21d26bb7c519419bfc8da3a8cfa758fa921845e` |
| attempt-u0lmdzus | `082f00c41d71c42f4d45b0f3f7c618ea4fec9f793b533b053f0e2f6f87b67168` | `262f4e6782a919701ff5a88319ee4f2996fdd51aab10c8946c226e0fe9f17388` |
| attempt-3irqg9x6 | `7d77a9641ae4dc686a84636eba1e1d9a886b431bfa8d60f378af204ec2db895d` | `6f53cc11f532ef5acdd498a6be9214b43e56230194c9ce9132c02452e4b509ec` |
| attempt-82kz7m55 | `e51763e343aca221f54ff17417d4e5319038640fa318a1a80fcd640e10a9dece` | `2cf1cc143fb73aa99476a00658ed13ba10e7e155a9375e685d0887cac269cec0` |
| attempt-_57pmeth | `f41088b787872859edf3a1ca9a96c0adc02f7fd48d56f484e92689f7230b0644` | `fa98a2d5faa25b27e17eb6117f6445e8ca116306f5abb27840ffef89954f9b15` |
| attempt-eijp6z5i | `4cff71cd3d2cc8fcb1da2a9bf4a29c6c3e9f3cf36ae90b7b1267bce8e7fbd34f` | `1442ecea55e01b249f707c0e425e5e151ebb42d11c9300efb06b8fb4fdf1fbad` |
| attempt-c28attwr | `509aa8322590df357e7d5d63a5f421164c8a8dc2a4dbf6f5a45f0f76dffecef4` | `290a0d32f6203718acaee07152f14e9e3c88ff7de4f6fe5be6b3bd1b4de95e5c` |
| attempt-9f_tz753 | `cef50674f124c40f00f54a50f6b38fc34c450731d17822ceac5de9ae962dff8b` | `279f912cb3b4c96a87b227c2559a0e69540bdd82f3ffa80a6faae14d12a5b347` |
| attempt-au9ezhem | `b28add9747684db7dffb23ea931bef9d5ccca19624db7453699297f628a9e3fe` | `aff7b986b3e500728666c37eae1713ecab43116189b7072b9cac983cf327d93a` |

## Reproduction

Use the tested source for the first three commands in a fresh WORKING directory.
Set MANIFEST and ORDINARY to the first and second build manifest paths respectively.
Use the report revision for the last two commands. With retained artifacts append
`--check` to each of the last two commands to verify the index and report pair.

```bash
python -m firmware.tools.stream131 build --pattern --static-bank 0 0
python -m firmware.tools.stream131 build
python -m firmware.tools.stream131_pattern --working "$WORKING" --manifest "$MANIFEST"
python -m firmware.tools.stream131_pattern_report --working "$WORKING" --manifest "$MANIFEST" --ordinary "$ORDINARY"
python -m firmware.tools.stream131 report --experiment pattern --working "$WORKING"
```
