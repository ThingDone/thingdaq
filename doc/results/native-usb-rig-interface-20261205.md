---
type: report
title: Native USB rig interface migration
created: 2026-12-05
tags: [usb, firmware, rig, qualification]
related: ['[[native-usb-retest-20261204]]', '[[composite-bootloader-review-20261205]]']
---

# Native USB rig interface migration

The native benchmark harness now uses the rig's owned-board interface. Both
short hardware smoke jobs passed, including in-job Serial restoration and CDC
INFO verification after re-enumeration. **The 24-job, 108-window campaign is
re-sealed but not submitted.** These two-second windows establish interface
compatibility, not a throughput comparison or qualification.

The [December 8 hardware results](native-usb-campaign-20261208.md) follow the execution of this schedule.

[Machine-readable evidence](native-usb-rig-interface-20261205.json) retains the
replacement schedule, input hashes, rig resource counters, board transitions,
flash results and local evidence paths. It supersedes the native runner's
infrastructure blockers in [the previous report](native-usb-retest-20261204.md).
Historical jobs and bundles remain unchanged.

## Implemented interface

- `run_input_isolation.submit_program` sends `folder`, `usb` and `cpus`, and
  binds their values/hashes to the saved submission identity. Resume cannot
  change or silently omit them. Existing 5xx reconciliation and queue handling
  remain in the shared runner.
- `run_native_usb_benchmark` reads `/version` through that runner and freezes
  `job_limits.cpus_max` once for the entire replacement schedule: **3.0 CPUs**,
  `usb: true` on both arms. The original four firmware images are unchanged.
- Each `folder.zip` contains the SDK, workers, libusb1 binding, fixtures,
  `request.json`, and the frozen normal `serial/firmware.ino.hex` plus manifest.
  The initial image remains in `binary`. The launcher uses `/storage`, with no
  temporary extraction. Rig-reserved payload names are rejected.
- `firmware/tools/rig_board_adapter.py` temporarily replaces the frozen
  experimental SDK's two discovery hooks only inside this benchmark worker.
  Each enumeration reads `rig_job.board()`. CDC uses its current tty; USB
  selects its owned node and serial, without PID filtering. The SDK still
  creates a fresh context for each session, checks descriptors, owns/closes
  handles, and validates protocol/board/build INFO. Changed `seq` during
  discovery discards the stale candidate. The public SDK and experiment
  checkout were not changed; this is not a retrofit of the experiment's
  separate `run_composite_endurance.py` launcher.
- `flash_serial(serial, image_path)` checks job ownership and calls
  `rig_job.flash` with a relative HEX path. After the capture contexts close,
  the native worker restores Serial even following failed measurement windows,
  then verifies CDC INFO using the followed tty. Each job requests one cleanup
  flash; the rig enforces frozen membership, wear and deadline limits. Unknown
  flash outcomes are not automatically retried.
- Jobs reserve 180 seconds for cleanup (150-second flash wait plus CDC reopen).
  Eight-window budgets are now 809 seconds; single-window pressure/capacity
  budgets are 298 seconds. The rig's deadline is 900 seconds.
- Summaries retain `resources`, `usb`, `in_job_flashes` and `ROLLBACK`, alongside
  the existing per-window cgroup readings. Missing/mismatched quota or cleanup
  prevents PASS. Throttling makes `performance_comparable` false. CPU counters
  are sampled asynchronously; exact equality with the last worker read is not
  required.

## Hardware verification

| Arm | Rig job | Acquisition | Cleanup | CPUs | Throttled periods | Memory peak |
|---|---|---|---|---:|---:|---:|
| USB | `45be871c-5c5f-44e4-bc48-d03898f34baa` | GPIO8 synthetic RAW PASS | Composite → Serial, INFO PASS | 3.0 | 0 | 43,667,456 B |
| Serial | `e9a53144-a921-4f5a-9ebc-6f94a21e79ac` | GPIO8 synthetic RAW PASS | Serial → Serial, INFO PASS | 3.0 | 0 | 43,483,136 B |

Both jobs followed `seq` 1 → 7 through HalfKay and reopened
`/dev/board/ttyACM0`. Cleanup flashes took 9.237 and 9.243 seconds. Container
runtimes were 13.451 and 13.959 seconds. Both quota views were `300000 100000`.
A subsequent adapter guard for a transient null USB node is covered by host
regressions; the smoke bundles retain their exact earlier source hashes.

The rig's earlier unchanged-bundle runs (`67a111a5`, `b70d4dbf`, 8/8 windows
each) remain separate evidence supplied by the handoff. They did not test this
runner or re-enumeration. Synthetic sample-value comparison and the outstanding
firmware EP0/SET_LINE_CODING findings remain outside this harness migration.

## Prepared schedule and use

New local schedule:

```text
.maestro/playbooks/2026-12-02-Teensydaq/Working/native-rig-interface-20261205/prepared/schedule.json
SHA-256 8a1b448c5d0b1a30cdd65dcdbf393dffd8b7dfb9b8ee3b92a7973b14c2d53edb
```

Every folder, firmware, launcher, request and bundled member hash was checked.
All 108 cases, their ordering, repetitions and firmware hashes match the
original schedule. The old prepared directories cannot be newly admitted by
the updated runner; previously accepted old jobs can still be resumed.

Prepare another immutable replacement (Python environment must provide
`libusb1`; this migration reused the retained 3.4.0 binding):

```bash
python firmware/tools/run_native_usb_benchmark.py \
  --reseal-schedule <old-schedule.json> \
  --experiment /home/bill/agents/thingdaq_worktrees/experiment/composite-webusb \
  --serial-manifest <frozen-normal-serial-build>/build-manifest.json \
  --service http://192.168.150.14:5000 --output <new-prepared-directory>
```

Admit one sealed job, or follow its saved admission:

```bash
python firmware/tools/run_native_usb_benchmark.py \
  --service http://192.168.150.14:5000 \
  --output <prepared-job-directory> --submit-prepared
# After submission.json or start.json exists:
python firmware/tools/run_native_usb_benchmark.py \
  --service http://192.168.150.14:5000 \
  --output <same-job-directory> --resume
```

Local validation: 778 focused tests; changed-file Ruff lint/format and
`git diff --check` passed. The full suite had 2,748 passing tests, 11 skips and
17,204 passing subtests; its only failures were missing `related` metadata in
this report and the two referenced reports. Those links were added and the
documentation gate rerun: 4 tests and 156 subtests passed. Logs and hashes are
recorded in the companion JSON.
