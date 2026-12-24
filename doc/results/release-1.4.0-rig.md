---
type: report
title: ThingDAQ 1.4.0 internal rig qualification
created: 2026-12-23
tags: [thingdaq, firmware, release, usb, dma]
related:
  - '[[firmware-backlog]]'
  - '[[release-1.3.1]]'
  - '[[composite-usb-descriptors]]'
  - '[[composite-usb-platforms]]'
---

# ThingDAQ 1.4.0 internal rig qualification

**29 of 33 final jobs passed host delivery. Production HOLD.** The four
combined ADC + GPIO8 jobs at 4 MS/s (ordinals 23–26) are **UNRESOLVED**.
The grader frozen with the internal images at
`53a3126014fcfcb6546fc44e4f72828f81c00370` recorded PASS for each.
All four fail the [shared-clock count check](#dma-and-stop-accounting)
added after the freeze. The stored grades and sealed qualification are unchanged.

The rig verified restoration of the original Serial image after all 67
distinct jobs. Use the
[v1.3.1 downloads](https://github.com/ThingDone/thingdaq/releases/tag/v1.3.1)
for recovery.

| Transport | v1.3.1 control build ID | Internal 1.4.0 build ID | USB VID:PID |
| --- | --- | --- | --- |
| Stock Serial | `thingdaq-ccc054958b7f55a3` | `thingdaq-76387f830e5043ef` | `16c0:0483` |
| Composite | `thingdaq-786d3f00aba010c3` | `thingdaq-b1ee88f9bcd1ba47` | `16c0:04f2` |

**Gate 08** requires a reviewed [production allocation](../architecture/composite-usb-descriptors.md#device-identity-and-allocation)
covering ThingDAQ distribution. Composite remains `internal-experiment` with
no allocation. **Gate 12** remains open because this freeze is internal.
After approval, pin the allocation record, update firmware and host IDs,
rebuild both images and qualify a new production freeze.

> **2026-12-23 scope change for the next freeze.** The
> [1.4.0 release plan](../firmware-backlog.md#140-release-scope) uses the
> temporary Composite USB policy and excludes hardware ADC + GPIO8 at
> 4 MS/s across all four codec pairs. The four matching candidates and
> historical finals 23–26 remain **UNRESOLVED**. The internal verdict stays
> **29/33, HOLD**. The new schedule requires 8 v1.3.1 controls, 22 candidates
> and 29 finals, including all four combined 2 MS/s cases and standalone
> GPIO8 at 4 and 8 MS/s. Those jobs require fresh evidence.

## Final host delivery

The 34 comparison jobs are excluded from the final counts and times.
Six v1.3.1 acquisition controls passed and both v1.3.1 transition jobs
failed. All 26 candidates have stored PASS grades. The four matching
combined 4 MS/s candidates also fail the shared-clock check and remain
**UNRESOLVED**. Across nine matched acquisition windows,
the largest absolute changes in host throughput from v1.3.1 to the final
pair were 0.01811% for ADC pairs and 0.01139% for GPIO snapshots.

| Final checks | Stored PASS grades | Measured intervals | Host time (s) |
| --- | ---: | ---: | ---: |
| Serial and Composite acquisition | 24/24 | 27 windows | 1,240.210301704 |
| Composite GPIO8 RAW endurance | 4/4 | 4 windows | 730.022552921 |
| Fresh synthetic GPIO16 captures after USB faults | 3/3 | 3 windows | 30.013582550 |
| First START transitions | 2/2 | 160 legs | 162.381234514 |

The 34 windows total **2,000.246437175 s**. Including the separately timed
transition legs gives **2,162.627671689 s**. Each interval uses the difference
between host timestamps at its boundaries. Queue residence, flashing, warmup,
fault injection, STOP drain and restoration are excluded.

Serial covered four combined 1 MS/s windows in one job, with GPIO8 and
GPIO16 in RAW and compressed modes. The five Composite windows matched
to controls covered combined GPIO16 at 1 MS/s and standalone GPIO8 at
2, 4 and 8 MS/s. Composite added ten standalone or combined 1 MS/s cases
and eight combined GPIO8 cases at 2 and 4 MS/s. At both higher rates the
rig tested RAW and RLE_AUTO GPIO with each ADC policy (RAW and PACK12)
at 1 million pairs/s.

| Selected Composite windows | Measured seconds | ADC pairs | GPIO snapshots |
| --- | ---: | ---: | ---: |
| Combined RAW, 2 MS/s | 60.005333131 | 60,005,232 | 120,012,480 |
| Combined RAW, 4 MS/s (**UNRESOLVED**) | 60.007478304 | 60,006,240 | 240,024,960 |
| GPIO8 RAW endurance, 8 MS/s | 10.005737217 | Off | 80,047,296 |
| First 60 s repeat | 60.004636257 | Off | 480,037,824 |
| Second 60 s repeat | 60.005718114 | Off | 480,045,888 |
| Uninterrupted 600 s run | 600.006461333 | Off | 4,800,051,648 |

The uninterrupted run delivered 7,999,999.93 snapshots/s. Including warmup
and shutdown, capture, transmission, receipt and decode totals all reached
4,840,141,824 snapshots with zero gaps or queue drops. Only this run logged
die temperature, at 40.351 °C before, 56.316 °C during and 56.316 °C after.

Inputs were unstimulated. These host counts establish no new sample rate.
External pin values, sampling cadence against an independent clock, analog
accuracy, signal quality and physical WebUSB remain unverified. See the
[bench follow-ups](../firmware-backlog.md#independent-follow-ups).

## First START regression

The [transition matrix](../../firmware/tools/native_transitions.py) visits
every ordered change between ADC, GPIO8, GPIO16, ADC+GPIO8 and ADC+GPIO16
twice at 1 MS/s RAW. Each pair starts the source, captures for one second,
drains through STOP, then does the same for the destination. A refused
source leaves the destination unattempted. A retry fails the case.

| Image | Serial rig job | Composite rig job | Result per transport |
| --- | --- | --- | --- |
| v1.3.1 control | `05bdbd09-6569-46d3-bd54-2c0fb3dc319a` | `021bc937-8ec0-4b64-8c76-db050954b998` | FAIL, 26/40 pairs, 60 successful STARTs, 14 refusals, 6 unattempted |
| 1.4.0 final | `c0e5c4b2-a31d-4702-8a39-93490de56834` | `40af26ed-f60a-4fe0-97a3-40ca8c8c374d` | PASS, 40/40 pairs, 80/80 first STARTs |

On both control images, ADC-only → ADC+GPIO8 and ADC-only → ADC+GPIO16
failed at the destination in both passes. After each successful ADC-only
run, the next START requesting ADC failed. Across both transports, 24 of
these requests were for ADC+GPIO and four were for ADC alone. GPIO-only
runs intervened in 12 of the 28 cases.

Each refused START returned `INTERNAL_ERROR` despite matching settings.
The run ID stayed unchanged and STATUS showed STOPPED with one ADC start
error and no resource conflicts. After each refusal, the next START
requesting ADC succeeded in a separate matrix leg (16 combined, 12 ADC-only).

The final pair passed all 160 first STARTs and STOPs without retries.

Standalone ADC STOP disables DMA requests at a buffer boundary using DREQ
before stopping PIT. A stale ADC_ETC trigger-4 pulse can survive flag clearing
until eDMA acknowledges it. During the next START this can advance the DMA
descriptor before PIT is armed, failing the initial state check.
With triggers still stopped, [the firmware](../../firmware/src/adc_dma_capture_teensy.cpp)
now recognizes a single pending transfer, rewinds the destination and
iteration count, and lets the first real conversion overwrite the slot.
[Register tests](../../firmware/tests/dma_fault_runtime_test.cpp) inject
one pulse and verify that two unsolicited transfers still fail admission.
The rig measured START behavior without probing the pulse directly.

## DMA and STOP accounting

- **Combined 4 MS/s GPIO.** The [shared-clock check](../../firmware/tools/composite_usb_native_window.py)
  compares both eDMA counters at STOP, including warmup and shutdown.
  With `k = GPIO sample rate / ADC pair rate`, Composite primes PIT1 to
  fire on GPIO edge zero and every `k` edges thereafter. The residual
  `r = k × ADC pairs captured − GPIO samples captured` must lie between
  0 and `k − 1` inclusive. At 1 MS/s, r was 0. At 2 MS/s, r was 0 or 1.
  All four 4 MS/s finals exceeded the permitted range of 0–3.

  | Final ordinal | GPIO / ADC policy | k | ADC pairs captured | GPIO samples captured | r |
  | ---: | --- | ---: | ---: | ---: | ---: |
  | 23 | RAW / RAW | 4 | 65,012,714 | 260,050,131 | 725 |
  | 24 | RAW / PACK12 | 4 | 65,013,823 | 260,048,031 | 7,261 |
  | 25 | RLE_AUTO / RAW | 4 | 65,010,781 | 260,042,459 | 665 |
  | 26 | RLE_AUTO / PACK12 | 4 | 65,009,929 | 260,039,012 | 704 |

  The eight combined 2 and 4 MS/s windows reported zero ADC DMA errors,
  completion mismatches or sequence errors. The paired DMA minor loop
  that reads `ADC1_R0` then `ADC2_R0` on the acknowledged ADC_ETC trigger-4
  request remains unverified at 4 MS/s. The faulty counter and cause are
  undetermined. Standalone GPIO at 4 and 8 MS/s has no ADC count reference
  and falls outside this check.
- **Dual-bank GPIO16.** [Standalone STOP](../../firmware/src/gpio_dual_bank_capture_teensy.cpp)
  halts PIT and waits for both DMA banks to settle before reading their
  progress. The [grader](../../firmware/tools/composite_usb_native_window.py)
  reconciles captured samples against transmitted samples, bounded unframed
  tails and packer residuals. The RAW and RLE_AUTO runs ended with 1,347
  and 673 unframed samples respectively. Neither had unexplained loss.
- **Post-fault drain.** After a read pause, lease expiry or bus reset, the
  worker keeps the fresh capture's bounded queue active through STOP and
  drains in-flight frames against final STATUS. The three fresh runs decoded
  30,012,192 samples in the measured windows and 45,031,392 through STOP
  including warmup, with zero pending frames. Loss during fault injection
  belongs to the interrupted sessions.

## Evidence references

| Representative rig job | ID |
| --- | --- |
| GPIO16 RAW | `620be413-4782-483f-a412-5c723e0a1e44` |
| Combined RAW, 2 MS/s | `546b9a6a-22c1-4fc6-b81c-ddaf22aab89c` |
| Combined RAW, 4 MS/s (**UNRESOLVED**) | `d3b9271f-34ba-48dc-a28d-78012bda8517` |
| GPIO8 RAW, 600 s | `23bd6d2c-aca5-4ba5-9463-fbbdb8a7869a` |
| Reset and reconnect | `2b11bfbe-dea5-48e7-bfbb-161c896dc549` |

Job evidence hashes use the [canonical JSON](../../firmware/tools/release140_cases.py)
fingerprint of each job summary. Other hashes cover the sealed files and
the separate shared-clock addendum.

| Retained record | SHA-256 |
| --- | --- |
| Internal freeze | `400ec300a6da21ca64c56c442e89bdd205f9cd2bbd2c24b6da65855c72afbb8f` |
| Comparison results | `c44f2b44a299d44a50e9c7f009e676511130301405dceb712680f0738b9ff098` |
| Serial control transition evidence | `5d42f7fbc8676b4b65df67cd05132f4eff08c7c4e6194b5a4fa6c0d0cc694d62` |
| Composite control transition evidence | `2a84b202addc91e609fc5cb5de38d8f854afc1365943417c2532a118c097e816` |
| GPIO8 RAW, 600 s evidence | `792b4ad0ccb144f3f36d83c48765426626e89b59c59f3378579519e47da35fcb` |
| Host qualification | `713527b6998ea90ea5eb99ddf1257d3eea74d9cf8121747eb36d4ffb13ecddf8` |
| Production verdict | `1d647dc95d9ea6984baecd95d2eb92b3a348397a5ed91fc0b6e294559c66d397` |
| Shared-clock addendum (`shared-clock.json`) | `f47fa26c131fef0affe21a47fd405485e2501de832e949c496351c90a650cf8d` |
