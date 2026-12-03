---
type: report
title: Controlled composite USB baseline at 1 MS/s
created: 2026-12-02
tags: [usb, benchmark, qualification]
related:
  - '[[composite-usb-firmware]]'
  - '[[composite-usb-local-validation]]'
  - '[[composite-usb-platforms]]'
---

# Controlled composite USB baseline at 1 MS/s

**Insufficient physical coverage.** The rig completed zero throughput windows and zero matched Serial/vendor comparisons. Improvement, equivalence and regression remain undetermined for both transport capacity and GPIO acquisition. The experiment remains unqualified for promotion or a higher sampling rate. [Machine-readable results and evidence hashes](composite-usb-baseline.json)

## Physical qualification

| Check | Grade | Observation |
| --- | --- | --- |
| Linux composite CDC identity at 480 Mb/s | PASS | CDC INFO matched frozen composite build and board 20428100 on hub port 15. |
| Linux vendor binding and concurrent CDC | UNVERIFIED | Worker lacked the raw USB node and Python libusb binding. |
| Matched Serial rollback | FAIL | Loader 2.2 timed out waiting for HalfKay after 75 s, before programming. |
| Windows COM and MI_02 WinUSB binding | UNVERIFIED | No configured Windows Teensy worker for first or repeat enumeration. |
| WebUSB display off / on | UNVERIFIED | No compatible browser with a prior grant for this board. |
| Physical 1 MS/s acquisition | UNVERIFIED | All 32 baseline cells lack a measured window. No declared per-pin reference. |
| Physical synthetic transport capacity | UNVERIFIED | Neither native path completed a capacity window at either requested speed. |

The physical index covers 32 baseline cells and 204 workload cells. The latter include 64 each for disconnected, static and high-transition inputs, four each for capacity and read-pause, and two each for lease expiry and reset/reconnect. All 236 are **UNVERIFIED**, including RAW/high-transition and compression. Only the composite CDC preflight established negotiated high speed. Full-speed enumeration, physical sample cadence and loss remain unverified. [Cell counts, blocker codes and retained index hash](composite-usb-rig-smoke.json)

## Matched build and buffer budget

Serial and composite used source `2131e42`, Arm GNU 15.2.1, Teensy core 1.62.0, 600 MHz and `-O2`. Both allocated 200 × 4,096 bytes for packets, 33,312 bytes for ADC DMA, 64,960 for raw GPIO DMA and 16,256 for packed GPIO. Composite reassigned six CDC RX pages to vendor endpoints and one CDC TX page to query buffers. Linked RAM1 free decreased by 160 bytes and RAM2 free increased by 64 bytes. Physical CPU servicing, packing cycles, queue occupancy, host CPU and RSS deltas are unmeasured. The released 1.2.0 Serial image has a separate reference identity. [Frozen builds](composite-usb-firmware.json) · [Comparison policy](../../experiments/composite-usb-benchmark.json)

## Simulator acquisition results

Each cell used a five-second excluded warmup before each window, one 30-second screen and three 60-second measured repetitions. The table gives means over measured repetitions only. Useful MB/s counts decoded bytes per monotonic host second in decimal units. CPU Δ is vendor minus Serial process CPU seconds per window. Independent simulated boards ran concurrently, so these values describe the host harness under that load. Per-arm wire MB/s, CPU means and exact settings are in the [checkpoint JSON](composite-usb-baseline.json).

| Streams | Codec policy | Serial MB/s | Vendor MB/s | Δ MB/s | CPU Δ (s) |
| --- | --- | ---: | ---: | ---: | ---: |
| GPIO8 | RAW | 1.036 | 0.851 | -0.185 | -7.34 |
| GPIO8 | RLE_AUTO | 1.223 | 0.761 | -0.462 | -11.87 |
| GPIO16 | RAW | 1.351 | 1.019 | -0.331 | -8.25 |
| GPIO16 | RLE_AUTO | 1.565 | 0.917 | -0.648 | -11.61 |
| ADC + GPIO8 | RAW / RAW | 1.217 | 0.951 | -0.266 | -7.43 |
| ADC + GPIO8 | PACK12 / RLE_AUTO | 1.377 | 0.838 | -0.539 | -11.29 |
| ADC + GPIO16 | RAW / RAW | 1.408 | 0.902 | -0.506 | -10.60 |
| ADC + GPIO16 | PACK12 / RLE_AUTO | 1.581 | 0.964 | -0.618 | -10.26 |

All 128 scheduled baseline windows produced observations, including 32 WebUSB windows each with display disabled and enabled. The first 64 browser launches failed before capture because of the Chromium socket path length. The failures and successful reruns have distinct retained evidence. [Local validation](composite-usb-local-validation.md)

## Simulator transport capacity

Sequence-tagged synthetic RAW GPIO16 frames exercised the transport independently of the pin sampler. Each entry averages three measured windows. The requested speed labels identify plan cells. No USB bus was involved in these runs.

| Requested Mb/s | Path | Useful MB/s | Inbound wire MB/s |
| ---: | --- | ---: | ---: |
| 12 | native-serial | 1.266 | 1.285 |
| 12 | native-vendor | 0.901 | 0.915 |
| 480 | native-serial | 1.268 | 1.287 |
| 480 | native-vendor | 0.903 | 0.916 |

## Retained jobs and replay

Both jobs reached terminal results on board `20428100`. Composite was the last confirmed image. The rig powered port 15 off after rollback failed. The retained submission, status, raw result and build manifest are in each job directory under the dated playbook. [Rig evidence](composite-usb-rig-smoke.json) · [Recovery and binding probes](../guides/composite-usb-platforms.md)

| Job | Rig ID | Retained directory |
| --- | --- | --- |
| composite-smoke | `c15b1c26-821a-43eb-8f0c-d48b61606655` | `Working/phase06-live/composite-smoke/` |
| serial-smoke | `988c7b7f-d685-4b45-9d8a-b674b861ea5e` | `Working/phase06-live/serial-smoke/` |

`Working/phase06-live/physical-cells.json` gives the blockers for each physical cell. `Working/phase06-local-gate-1IVPNO/` retains the schedule, sealed simulation runs and aggregates with mean, standard deviation, minimum and maximum by cell. `Working/phase06-baseline/` retains the matched firmware and separate release reference. [Replay procedure](composite-usb-local-validation.md)
