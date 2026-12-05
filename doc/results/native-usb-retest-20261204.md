---
type: report
title: Native USB and Serial hardware retest
created: 2026-12-04
tags: [usb, firmware, performance, qualification]
related: ['[[native-usb-rig-interface-20261205]]']
---

# Native USB and Serial hardware retest

**2026-12-05 update:** [The native rig interface migration](native-usb-rig-interface-20261205.md)
verified both arms with in-job rollback and re-sealed all 24 jobs. The full
campaign is still pending; the following records the original 2026-12-04 attempts.

**Hardware performance remains unmeasured.** The tester successfully flashed the
frozen composite candidate and read its identity once. Subsequent jobs failed
before acquisition because the tester cannot reliably detect/reboot that USB
personality. All four admitted jobs are terminal; none remains queued. The
remaining hardware suite is not complete and the candidate is not promoted.

[Machine-readable evidence](native-usb-retest-20261204.json) records job IDs,
result hashes, validation counts, and the retained evidence paths.
[thingdaq_opusz's implementation review](native-usb-review-20261204.txt) identifies
the reboot incompatibility and likely throughput limitations. Its performance
estimates are source-review hypotheses, not measurements.

## Executed validation

| Check | Result |
|---|---|
| Main Python/portable firmware suite | 2,720 passed, 11 skipped, 17,195 passing subtests |
| Composite experimental Python/portable firmware suite | 3,034 passed, 29 skipped, 17,309 passing subtests |
| New benchmark runner plus HTTP retry regressions | 733 passed |
| Browser Node tests | 30 passed |
| Headless Chrome end-to-end tests | 11 passed |
| Native fake-libusb correctness/slow-consumer matrix | 18/18 passed; simulation only |
| Generated protocols | Main 142 files and experiment 143 files current |
| SDK mypy | Main 34 modules and experiment 39 modules passed |
| Ruff lint | Both trees passed |
| Ruff format | Experiment passed; main retains one pre-existing failure in `firmware/tests/test_adc_dma_interrupt_order.py`, identical to `251a3c5` |

The first browser attempt lacked Playwright's selected browser binary; rerunning
with the installed Chrome channel passed all eleven tests. The frozen job bundle
imports its bundled libusb1 3.4.0 binding without site packages; the complete
worker also imports successfully with system Python and its installed pyserial.

## Physical attempts

Board serial `20428100`, hub `0x00000000`, port 15. Composite candidate build
`thingdaq-d95b3ca4a3885a0b`, HEX SHA-256
`f95df7e13325ff7572ed533237fd2e2f9e10ac68980b17eb99fddedc0a34bae4`.

| Job | Result |
|---|---|
| `0e09b2aa-bab8-4540-9b68-d0e77d5f86bf` | Flash succeeded; physical INFO matched board/build. Lifecycle could not open USB because the worker lacked `usb1`. No acquisition. |
| `a25ee36b-4e6f-47b4-adb3-8f7c33b491e6` | Native matrix with binding bundled: loader could not open the resident composite device; timed out after 75 s. Exit −130. |
| `6ca658ac-9dcd-4886-bd15-ed9c43235bb9` | Matched Serial control/restore: tester rejected board enumeration before flash. Exit −100. |
| `fac5d0be-715b-423d-b9b2-160788f78dc4` | Lifecycle with binding bundled: same enumeration rejection. Exit −100. |

The kernel logs show repeated successful high-speed enumeration of
`16c0:04f2`, product ThingDAQ, serial `20428100`, and creation of `ttyACM0`.
Thus the tester's “board did not appear” message is not evidence of an electrically
absent board. Its configured HWID matching and the loader's Serial-only soft
reboot path do not support the new PID. The 134-baud handler remains present,
but this did not establish reliable end-to-end reboot. The subsequent
[bootloader review](composite-bootloader-review-20261205.md) reproduces a lost
line-coding completion and a composite-specific USB interrupt error-path defect
using retained firmware ELFs; their occurrence on the rig remains unverified.

## Required tester corrections

1. Match the same physical Teensy across `16c0:0483` and `16c0:04f2`, while
   retaining serial/topology ownership checks. Explicitly request 134-baud
   reboot on its composite CDC interface before invoking the Serial-oriented
   loader. Prove an unattended composite-to-Serial flash round trip.
2. Pass the owned board's USB device node through to the worker, with the
   permissions needed for interface 2. The deployed worker currently passes
   the tty only for this board. A lifecycle bus-reset test also needs a safe
   mechanism to reacquire the owned device after re-enumeration.
3. Retain the bundled Python binding, and verify that the worker's OS libusb
   runtime is present. The binding fix is implemented in the native runner and
   experimental lifecycle runner; no package installation on the rig is required.

The deployed container is limited to half of one CPU core and 256 MiB. The new
worker records cgroup quota and throttling counters before and after each cell.
Results under that quota must not be presented as unrestricted host capacity.
No rig service files, hardware override, or out-of-band reset were changed.

## Prepared native comparison

The new [runner](../../firmware/tools/run_native_usb_benchmark.py) reuses the
experiment's capture, loss accounting, pressure recovery and PRBS validators.
It freezes firmware, SDK, collector, binding and worker bytes before admission.
It uses the shared retained-job submission, journal reconciliation, queue-aware
deadline and 30-second/10-minute HTTP 5xx retry policy.

Twenty-four sealed jobs containing **108 measurement windows** are prepared:

- 96 matched windows: Serial versus native libusb, firmware-generated synthetic
  versus hardware ADC/GPIO, GPIO8/16, GPIO-only/combined, RAW/compressed, three
  repetitions each. Each window measures 60 seconds after five seconds warmup.
- Six deliberate reader-stall/recovery windows: a 650 ms pause, queue pressure,
  counted losses, STOP/drain and restart, on both transports over three repeats.
- Six unpaced capacity windows: the existing identified PRBS diagnostic images,
  both transports over three repeats, retaining generator-cycle observations.

Serial/vendor arm order is counterbalanced across repetitions. Every standard
cell retains wire/decoded MB/s, host CPU/RSS, stream and parser counters, device
and host queue high-water marks, STOP latency, and vendor completion lengths and
firmware diagnostics where available. Transfer size/depth overrides are also
available for subsequent native buffer sweeps.

“Synthetic” here means data generated **on the physical Teensy**, passing through
the real USB transport. The independent fake-libusb matrix is explicitly marked
simulation. Hardware inputs are unstimulated; these measurements cannot establish
analog accuracy, external GPIO transition fidelity or independent sample cadence.
The separate waveform/platform/endurance qualification requirements remain open.

The supported 1 MHz acquisition rate caps useful throughput regardless of
transport. Compare CPU cost and buffer pressure there, then use unpaced capacity
to assess peak transport throughput. Do not interpret equal paced rates as proof
that USB has no benefit.

The review's first performance hypothesis is the automatic ZLP after each 1 KiB
device transfer: a nominal four-by-16-KiB host pool may then retain only four
1-KiB completions. The runner already records completion-length histograms and
device pending/busy counters to test that hypothesis. Other review findings
include two device TX slots, flash-resident hot paths and delayed host
resubmission. No throughput fix was applied before obtaining a baseline.

## Continue after tester recovery

The evidence root is
`.maestro/playbooks/2026-12-02-Teensydaq/Working/native-retest-20261204`.
`prepared/schedule.json` lists the frozen jobs in execution order. Submit only
one at a time after the unattended flash round trip and USB access check pass:

```bash
W=.maestro/playbooks/2026-12-02-Teensydaq/Working
PY="$W/venv/bin/python"
RUN="$W/native-retest-20261204/prepared/serial-synthetic-r1"
"$PY" firmware/tools/run_native_usb_benchmark.py \
  --submit-prepared --output "$RUN" --service http://192.168.150.14:5000
# Following an interruption, use the same directory and saved submission:
"$PY" firmware/tools/run_native_usb_benchmark.py \
  --resume --output "$RUN" --service http://192.168.150.14:5000
```

The previously accepted failed jobs remain history; resuming them retrieves
their terminal failure and does not rerun them. Use new evidence directories
for replacement screens. Windows binding, granted-browser acquisition,
independent stimulus/reference and same-job Serial rollback still require their
previously documented fixture support.
