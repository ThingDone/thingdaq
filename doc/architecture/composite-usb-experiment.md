---
type: reference
title: Composite USB acquisition experiment
created: 2026-12-02
tags: [usb, protocol-v3, simulation]
related:
  - '[[protocol-v3-upgrade]]'
  - '[[acquisition-pipeline]]'
---

# Composite USB acquisition experiment

Vendor bulk carries acquisition commands, replies, and sample frames. CDC provides identification and read-only status. Full acquisition over CDC is optional. Both interfaces use the existing protocol-v3 framing described in [[protocol-v3-upgrade]]. A USB transfer can contain part of a frame or several frames.

The firmware target is Teensy 4.0 at 600 MHz. The experiment uses the Teensy USB stack. The build design calls for applying a version-controlled patch to a clean, isolated Teensy core 1.62.0 and compiling with Arm GNU 15.2.1. A hardware build manifest must identify the upstream core, patch hash, and compiler. The offline probe requires only the Python SDK.

## Run the simulation

From the experimental worktree, using the Python environment in the playbook session record, run

```bash
python firmware/tools/composite_usb_probe.py --simulate --output "$WORKING/prototype-run"
```

Set `WORKING` to the playbook's `Working` directory. The command opens the SDK's explicit v3 simulator, reads its capabilities, and writes the eight advertised settings tuples to `run-plan.json`. Each tuple is serialized as the v3 CONFIGURE payload in little-endian hex.

`experiments/composite-usb.json` pins the baseline commit and supplies the defaults. The matrix crosses 8 or 16 digital inputs with GPIO alone or GPIO plus ADC and two encoding policies. RAW selects raw for both streams. The compressed policy permits GPIO RLE with raw fallback and selects PACK12 for ADC. GPIO runs at 1 MS/s and active ADC runs at 1 million pairs/s. Each width has a fixed pattern seed. The probe XORs it with `--seed` (default 0), so both encoding policies use the same seed at a given width.

`--frame-count` defaults to 32 total data frames per case. `--queue-capacity` defaults to 65,536 bytes for the host byte queue. The SDK reader also bounds decoded blocks, events, and pending requests separately. The plan records the requested capture budget. The probe then captures each tuple through the SDK with both fragmented and batched transfers. It writes the observed results to `acquisition.json` and exits nonzero if a health or policy comparison fails.

The probe prints a simulated pass/fail table and writes a standalone `acquisition.html` waveform and health report beside the JSON. Use `--markdown "$WORKING/prototype-run/summary.md"` to export the capture table and replay command. The published [[composite-usb-prototype]] also records the checkpoint validation and changed paths. Run the replay command shown in each view from the experimental worktree root with the SDK environment active.

## Evidence semantics

`evidence_kind=simulation` identifies an in-memory peer. For each stream, the report compares device production in STATUS, frames and logical items decoded by the SDK reader, items delivered to the consumer, and losses declared by the SDK. ADC items are sample pairs. GPIO items are simultaneous 8- or 16-bit snapshots. The logical SHA-256 covers the delivered, decoded payload in stream order. Wire bytes include framing and compression. See [[acquisition-pipeline]] for the reader and queues.

Healthy runs release up to four frames per burst and drain the decoded queue before issuing more credits. GPIO frames alternate between seeded high-transition data and a constant that exercises RLE. Each policy also runs a three-frame GPIO burst against a one-block queue. Passing that case requires the SDK to report both evictions and their exact sample counts. The probe consumes the retained tail before STOP clears the reader queue, then reads final STATUS and checks the parser and transport for pending bytes.

Device ticks describe simulated time. The `host_observed` object contains wall-clock elapsed time and read calls including idle polls, both of which depend on host scheduling. USB link throughput, device CPU load, and physical sample timing require hardware measurements.

## Controlled 1 MS/s benchmark

Generate the schedule offline from the experiment worktree with the session's Python.

```sh
python -m firmware.tools.composite_usb_benchmark \
  --firmware-directory "$WORKING/phase06-baseline" \
  --output "$WORKING/phase06-baseline/plan.json"
```

The benchmark policy in `experiments/composite-usb-benchmark.json` pins the original experiment configuration, the matched Phase 03 builds in [[composite-usb-firmware]], and the separately labeled Serial reference in [[release-1.2.0]]. For each build, the plan identifies the exact HEX and build manifest. The retained baseline directory has a `firmware.ino.hex` and `build-manifest.json` under each of `serial/`, `composite/` and `release-reference/`.

The experimental pair shares source revision `2131e42`, Arm GNU 15.2.1, Teensy core 1.62.0, 600 MHz and `-O2`. Both have 819,200 packet bytes, 33,312 ADC DMA bytes, 64,960 raw GPIO DMA bytes and 16,256 packed GPIO bytes. Composite repurposes six CDC RX pages for vendor transfers and one CDC TX page for read-only queries. Queue pressure and CPU deltas therefore include endpoint buffering and firmware servicing. The released Serial HEX comes from a different revision and has no scheduled pair.

Each of the eight acquisition settings has a native Serial/vendor pair and a browser vendor display-off/on pair. Within each pair the planned CONFIGURE bytes are identical. Require advertised support and compare the echoed settings to those bytes. Seeded fixture replay uses the width-specific seeds 805 and 1610 with the Phase 01 pattern. For capture on the pins, freeze the rig-declared stimulus identity, input map and generator settings before screening. Keep static/unstimulated input and high-transition reference results in separate groups. A missing reference leaves high-transition coverage unverified. [[hardware-safety]]

Each arm gets an excluded **5-second warmup** after START, then a **30-second screen** or a **60-second measurement** in the same acquisition. Take counter and monotonic-time snapshots at both window boundaries. Exclude setup, STOP and drain from throughput. Report the screen independently. Use all three measured repetitions and identify each by its scheduled pair and repetition. Alternate which arm goes first across repetitions and settings.

Record the policy's required observations on the executing host. Pair arms only when all required fields are known and equal, and each arm used its assigned verified build. Use the stable board serial, controller and physical port path across re-enumeration. Record negotiated speed independently of descriptors. The shared host-controls hash covers effective common and host-family parser/consumer settings. Track intentional differences (transport, driver, transfer layout, browser display) per arm. Record the observed host load and temperatures alongside the controlled load condition. A missing or differing match field leaves the runs reportable individually. Native transport and browser display answer separate comparison questions.

### Shared-rig preflight and recovery

Set `FW_RIG_SERVICE` to the configured rig URL. The client reads `FW_RIG_AUTH` or the private `~/.fw_api_key` file. Use the expected board's decimal hardware serial. The rig performs its normal flash and power cycle on the Teensy 4.0 target.

```sh
python firmware/tools/run_composite_preflight.py --profile composite \
  --hardware-serial "$BOARD_SERIAL" --firmware-directory "$WORKING/phase06-baseline" \
  --evidence-dir "$WORKING/composite-preflight"
```

After an interruption, use the same service and evidence directory. The runner follows the saved job ID or reconciles the submission tag before retrying admission. Queue residence is unlimited. The planned worker budget is 55 seconds plus the existing 90-second execution margin. [[soak-harness]]

```sh
python firmware/tools/run_composite_preflight.py --resume \
  --evidence-dir "$WORKING/composite-preflight"
```

The worker checks CDC INFO against the exact serial and build, then opens and releases vendor interface 2 on that board. It records the negotiated speed. On Linux it also checks the current USB device node from inside the worker. Missing worker capabilities produce `UNVERIFIED` (exit 2). A preflight pass covers enumeration and access. Platform binding and acquisition have separate qualification steps.

The composite evidence directory also retains the verified Serial HEX and manifest. When restoring Serial, use them for a separate job. The worker waits for the same serial under PID `0483` and verifies the rollback build over its current CDC path.

```sh
python firmware/tools/run_composite_preflight.py --profile serial \
  --hardware-serial "$BOARD_SERIAL" --firmware-directory "$WORKING/composite-preflight" \
  --evidence-dir "$WORKING/serial-rollback"
```

## Phase 07 tuning plan

Generate the plan from the experiment worktree. Set `WORKING` to the dated playbook's retained `Working` directory.

```sh
python -m firmware.tools.collect_composite_benchmark tuning-plan \
  --phase06-working "$WORKING" --output "$WORKING/phase07-tuning-plan.json"
```

The first two screen IDs identify matched Serial and composite GPIO16 controls at 1 MS/s. Nine distinct 30-second screens cover the proposed comparisons. Warmup, STOP and any surviving candidate's repeats add time. The planner verifies the Phase 06 aggregate hashes and attaches the available measured-phase distributions with their source cell, evidence kind and request IDs. Omitting `--phase06-working` produces a portable plan with the archive hashes and no imported distributions.

The 2 and 4 MS/s targets allow 300 and 150 total core cycles per GPIO sample at 600 MHz. The historical encoder timings cover only the isolated encoder. Physical capture, USB headroom and feasible higher rates remain unverified. [[composite-usb-baseline]]


### Transfer and firmware controls

Build the control with `build_composite_usb.py --profile composite --buffer-profile control --working "$WORKING"`. The control has two EP5 slots per direction, 1,024-byte TX copies, immediate submission with automatic ZLPs, and an 8,192-byte TX budget per visit. Build from the same committed revision with one of `one-slot`, `copy-512`, `short-tail`, or `budget-2048` to change one factor. The short-tail profile ends packet multiples one byte early and resumes that byte in stream order. Each image records its settings, link allocations, IRQ stack estimate, and distinct build ID.

Three additional profiles exercise RAW throughput. `frame-tail` keeps the control's two 1 KiB TX slots and disables automatic zero-length packets. Intermediate packet-aligned writes can share a host read. If the last write of a frame is packet-aligned, the firmware sends its final byte separately so an idle reader receives the tail. `single-2k` uses one slot per direction, doubles the vendor TX copy and write limit to 2 KiB, and keeps automatic zero-length packets. `single-2k-frame-tail` combines the 2 KiB slot with frame-boundary termination. All three retain the 8 KiB TX budget per visit. Add `--capacity` to build the unpaced PRBS diagnostic. [Physical throughput results](https://github.com/ThingDone/thingdaq/blob/main/doc/results/native-usb-throughput-20261209.md)

Pass the matching `--buffer-profile` to the benchmark collector's `collect` command. Both native USB and WebUSB accept `--in-transfers` and `--transfer-bytes`. Begin with 4 × 16 KiB, 4 × 32 KiB, and 2 × 16 KiB on the same control image. The experiment reserves up to 1 MiB for transfer payloads, charging three IN pools for application, backend and consumer buffers, plus two OUT buffers. The application block queues retain the Phase 06 limits.

The collector's `report` command compares matched physical windows at the same source revision and requires three lossless, scheduled 60-second repeats. The STOP limit is 1 second. Acquisition cadence must agree with nominal within 1% on both the device and the independent reference. Capacity windows use the generator's verified frames. Among arms whose throughput ranges overlap the fastest mean, selection uses peak pending TX bytes, host CPU seconds per second, then USB IRQ and bulk I/O cycles per second. Overlapping repeat ranges tie at each step. A final tie favors the control. JSON and Markdown exports identify each configuration and its source runs.

### Experimental digital-rate discovery

Build with `--profile composite --experimental-rates`. The ordinary empty v3 `GET_CAPABILITIES` request returns the 1 MS/s boot page. An explicit one-byte payload selects a rate ID. The response uses the existing single-rate layout, and its defaults field supplies a representative tuple for that page. Querying a page leaves active settings intact. Each experimental page offers 32 complete settings at 600 MHz for GPIO8 or GPIO16 with optional ADC. A client can send a listed tuple to CONFIGURE and compare the echo with GET_SETTINGS.

| GPIO rate | Rate ID | PIT0 load | Chained PIT1 load | GPIO period in 8 MHz ticks |
| --- | --- | --- | --- | --- |
| 1 MS/s | 4 | 23 | 0 | 8 |
| 2 MS/s | 5 | 11 | 1 | 4 |
| 4 MS/s | 0 | 5 | 3 | 2 |

PIT0 divides the 24 MHz crystal clock to trigger each GPIO sample. PIT1 divides GPIO triggers to produce 1 million ADC pairs/s. ADC1 follows ADC0 by 4 timestamp ticks (75 IPG cycles). A frame covers its logical item count times its stream period, including when compressed. ID 0 preserves the historical 1 MHz ADC / 4 MHz GPIO definition. Historical ID 1 specifies 500 kHz ADC and cannot represent the 2 MS/s experiment.

The gated START installs the selected master and divider before enabling GPIO. In combined mode PIT1 starts with a zero countdown, then loads the repeating divider so ADC pair zero coincides with GPIO sample zero. Each GPIO DMA block yields one v3 RAW frame. GPIO16 joins banks by generation and first tick. A missed GPIO descriptor interrupt lands on a terminal one-word scratch transfer and records a capture fault. Deliberately scheduled pressure-sink transfers retain their normal block length and drop counts.

| GPIO rate and width | Samples/block | Descriptor deadline at 600 MHz (cycles) | Raw slack after two reserved blocks (ms) | Shared RAW packet pool, GPIO only / with ADC (ms) |
| --- | ---: | ---: | ---: | ---: |
| 2 MS/s GPIO8 | 4,032 | 1,209,600 | 4.032 | 403.2 / 134.4 |
| 2 MS/s GPIO16 | 2,016 | 604,800 | 2.016 | 201.6 / 100.8 |
| 4 MS/s GPIO8 | 4,032 | 604,800 | 2.016 | 201.6 / 100.8 |
| 4 MS/s GPIO16 | 2,016 | 302,400 | 1.008 | 100.8 / 67.2 |

Packet-pool durations use average frame arrivals, an empty 200-page pool, and incompressible input. Coincident completions fill pages in bursts. Combined acquisition adds a 1,008-pair ADC frame every 604,800 CPU cycles. At 4 MS/s GPIO16 with ADC, packing, checksums, USB, and interrupts together have an average of 201,600 cycles per arriving frame. Simultaneous bank completions share the same descriptor deadline. The build manifest records each layout’s linked ring geometry, bus demand, and CPU budgets. The linked image provides 32,864 bytes for RAM1 locals and stack, with 4,128 bytes free in RAM2. Both rates use the same interrupt handlers. GCC reports a 32-byte GPIO8 ISR entry frame, 8-byte GPIO16 ISR entry frames with an 88-byte shared completion helper, and an 8-byte ADC ISR entry frame. The independent diagnostic USB IRQ estimate uses 236 of its 256-byte budget. These static frames exclude deeper callees and runtime interrupt nesting. Physical worst-case execution time, ADC/GPIO phase, and sustainable rate require rig measurements. [[runtime-clock-dependency-audit]]

## Frozen qualification candidate

The [candidate manifest](../../experiments/composite-usb-candidate.json) identifies the opt-in composite image and the matched Serial-only rollback. The [qualification plan](../../experiments/composite-usb-qualification-plan.json) defines the required coverage. Phase 07 retained the 1 MS/s control with four 16 KiB transfers. It collected zero physical measurement windows. The 2 and 4 MS/s GPIO settings remain experimental.

From the experimental checkout, point the verifier at the playbook's retained `Working` directory, which contains `phase07-local-8e11fdd/`.

```sh
python3 -m firmware.tools.composite_usb_candidate --working "$WORKING"
```

The verifier checks both artifact sets, their linked descriptor bytes, staged cores and tool identities, and the SDK, browser, configuration and plan fingerprints. Its default operation is read-only.

## Qualification outcome

Keep Serial as default. Nine local gates passed. The rig loader timed out before programming, leaving all 49 required physical entries unverified and zero measured acquisition time. The [operating report](../results/composite-usb-qualification.md) identifies the frozen images and gives the commands to collect missing evidence. The [qualification JSON](../results/composite-usb-qualification.json) records each gate, and the [rate envelope](../results/composite-usb-qualification-rate-envelope.json) records the limits for each capture mode.
