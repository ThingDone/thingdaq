---
type: reference
title: Qualify composite USB binding on Linux and Windows
created: 2026-12-02
tags: [usb, linux, windows, qualification]
related:
  - '[[firmware-builds]]'
  - '[[composite-usb-native-guide]]'
  - '[[composite-usb-browser-guide]]'
  - '[[composite-usb-descriptors]]'
---

# Qualify composite USB binding on Linux and Windows

For current internal builds, follow [[firmware-builds]] and [[composite-usb-descriptors]]. Match `16c0:04f2` and the board serial before opening CDC. Verify INFO against the expected build. On Windows, check that the CDC and WinUSB children belong to that same parent. On Linux, verify the tty parent and current raw USB node again after reconnect. Serial rollback requires `16c0:0483` and the expected Serial INFO.

The historical examples use the 1.3.0 checkout with an idle board running the composite image. Use the board's decimal USB serial and the build ID for that image. The commands below use an example serial and the Phase 06 frozen build. Install the native SDK in the active Python environment. The Linux host needs libusb-1.0. The Windows host needs an architecture-matched libusb runtime and Windows PowerShell with the PnpDevice module. See [[composite-usb-native-guide]] for installation and [[composite-usb-browser-guide]] for browser permission and capture.

```sh
python -m pip install "./daq_api[usb]"
```

## Shared rig recovery on port 15

The service queues jobs and grants exclusive board access during execution.
No separate idle reservation is needed. For 1.4.0, use
`python -m firmware.tools.release140_bench plan --root "$campaign"` with a
private campaign directory. Bind the current service, authorized board serial,
expiry, pin state and verified Serial rollback in `assignment.json` and the
stage/profile manifests in `bindings.json`. The runner reads the service
from the assignment when `FW_RIG_SERVICE` is unset. Use the generated
single-case commands in order. Resume an interrupted case from its original
directory so the runner can reconcile the submission and verify restoration.

The updated rig provides owned USB access and in-job Serial rollback. Use
`firmware/tools/run_native_usb_benchmark.py` with a frozen Serial manifest for
these checks. The [rig migration](../results/native-usb-rig-interface-20261205.md)
and [completed campaign](../results/native-usb-campaign-20261208.md) supersede
the December 2 recovery instructions below.

For a standalone high-bandwidth diagnostic, add `--no-vcc-logging` at
preparation only. For USB140 host delivery, place the verified
`assignment.json` in each root **before** planning. Its
`release_scope.playbook` must be `USB140`. The planner checks the assigned
`vcc_logging` policy and binds `"vcc_logging": false` before computing the
slots for unstimulated GPIO8 RAW 8 MS/s controls, candidates, finals and
endurance runs. Other rows omit the field and retain voltage sampling.
The runner requires `vcc_logging` in `/version` job options before
each affected admission. It saves that response in `admission-version.json`
and sends a top-level JSON false on `/start`. Resume by retained ID or tag
without changing the option. Avoid `/health` during capture because it reads
the hubs. Check the effective pause in `results.json` and `summary.json`,
including the reason and duration, alongside the Serial rollback evidence.
The [8 MS/s fixture measurements](../results/usb-8m-fixture-isolation-20261224.md)
show how to distinguish suppression of hub traffic from a change in capture
reliability.

### First START transitions

Use the current checkout for the SDK and worker. Prepare separate directories
for `serial` and `usb` with the corresponding measured manifest and an
independently verified frozen Serial recovery image.

```bash
PYTHONPATH=daq_api/src:. .venv/bin/python firmware/tools/run_native_usb_benchmark.py \
  --experiment . --transitions --transport "$TRANSPORT" --hardware-serial "$BOARD" \
  --build-manifest "$MEASURED" --serial-manifest "$RECOVERY" \
  --output "$JOB" --prepare-only
```

With `FW_RIG_SERVICE` set, use the same runner with `--output "$JOB" --submit-prepared`
for initial admission or `--output "$JOB" --resume` for a retained submission.
Each of the 40 cases opens a session for both legs, measures one second per
leg at 1 MS/s RAW and drains through final STATUS. Check both entries in
`raw.legs` for the first CONFIGURE and START responses, first samples,
run ID, delivery totals and STOP state. A source refusal leaves only one leg.
Any second START fails the case.

Run `PYTHONPATH=daq_api/src:. .venv/bin/python -m pytest -q firmware/tests/test_native_transitions.py`
offline. The SDK fakes use two rounds of frame credits per window. They
cannot establish physical timing or first-attempt hardware success.

### Historical loader failure

The December 2 composite smoke read the expected CDC identity for serial `20428100` at 480 Mb/s. The Linux container lacked both its raw USB node and the Python USB binding. The next job failed to restore the matched Serial image. The service ran its loader before it started the uploaded Python program. The loader waited 75 seconds for HalfKay and returned before it wrote the image. The last confirmed image at that checkpoint was `thingdaq-b0837465283b04ef`. [Retained job IDs and evidence hashes](../results/composite-usb-rig-smoke.json)

The rig uses the Linux soft-reboot option of Teensy Loader CLI 2.2. Upstream selects `16c0:0483` for that operation. This explains the observed timeout with the experimental `16c0:04f2`. Another submission with the same loader and board state would encounter the same pre-worker barrier. [Loader 2.2 soft-reboot source](https://github.com/PaulStoffregen/teensy_loader_cli/blob/2.2/teensy_loader_cli.c#L311-L322)

To restore this unit, the rig operator can place serial `20428100` in HalfKay during the matched Serial rollback job using the board's PROGRAM button, or provision a host-side reboot for that serial and experimental PID before the loader runs. Confirm CDC INFO reports `thingdaq-f7e3cdecb96756b8` on `16c0:0483`. Future unattended composite runs on this rig depend on a working return path and scoped raw USB access in the worker.

## Linux

For logind desktops, the packaged `70-thingdaq-composite.rules` grants the active local user access to the USB device and its CDC tty for `16c0:04f2`. A host administrator can install it in `/etc/udev/rules.d/` and reload udev rules before the next normal enumeration. The `70-` ordering lets the seat's `uaccess` processing apply the ACL. [Scoped udev rule](../../firmware/tools/udev/70-thingdaq-composite.rules)

For a headless worker, use a site-managed group such as `thingdaq` containing the worker account. These two rules grant group read/write access on the matching nodes. The worker also needs its current tty, `/dev/bus/usb` device and corresponding sysfs tree visible in its own namespace. Evaluate the probe as that user.

```udev
SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", ATTR{idVendor}=="16c0", ATTR{idProduct}=="04f2", GROUP="thingdaq", MODE="0660"
SUBSYSTEM=="tty", KERNEL=="ttyACM*", ATTRS{idVendor}=="16c0", ATTRS{idProduct}=="04f2", GROUP="thingdaq", MODE="0660"
```

```bash
serial=20428100
build=thingdaq-b0837465283b04ef
python firmware/tools/composite_usb_platform.py --hardware-serial "$serial" --build-id "$build" --output linux-binding.json
```

The JSON retains the kernel's raw device and configuration descriptor bytes in hex, negotiated speed in Mb/s, controller, physical port, worker node access, and tty driver. The probe checks `cdc_acm` on interface 0, keeps that tty open through the interface 2 claim, reads INFO and STATUS over the native SDK, releases the vendor interface, and queries CDC STATUS again.

After an independently automated re-enumeration on the same port, run the command below. A changed USB node address on the same kernel boot provides repeat evidence. Linux sysfs describes currently attached devices, so the first run qualifies current binding only.

```bash
python firmware/tools/composite_usb_platform.py --hardware-serial "$serial" --build-id "$build" --previous linux-binding.json --output linux-repeat.json
```

## Windows

Use the firmware's automatic inbox-driver installation. Run the inventory on a worker before its first exposure to the experimental identity, then the binding probe once the automated enumerator reports the board present. Inventory includes disconnected devnodes. First-seen evidence requires an empty prior inventory, a first-install timestamp inside the observation window, and no recorded removal. A host with existing history can still qualify current binding and repeat enumeration. [Microsoft WinUSB compatible-ID matching](https://learn.microsoft.com/en-us/windows-hardware/drivers/usbcon/automatic-installation-of-winusb) · [PnP inventory](https://learn.microsoft.com/en-us/powershell/module/pnpdevice/get-pnpdevice)

```powershell
$probeArgs = @('--hardware-serial', '20428100', '--build-id', 'thingdaq-b0837465283b04ef')
python firmware/tools/composite_usb_platform.py @probeArgs --inventory --output windows-before.json
```

```powershell
python firmware/tools/composite_usb_platform.py @probeArgs --previous windows-before.json --output windows-binding.json
```

The probe joins present child devnodes to the selected serial's `usbccgp` parent, records hardware IDs and selected INFs, and verifies `usbser` on the `MI_00` COM function. On `MI_02` it requires `WinUSB`, inbox `winusb.inf`, a match on `USB\MS_COMP_WINUSB`, and the experiment's registered `DeviceInterfaceGUIDs` value. It then exercises bulk IN/OUT and CDC on the same board. The probe only reads PnP state. Leave binding and device history intact for the observation.

After the next automated re-enumeration, repeat with the preceding binding record. A later PnP parent arrival timestamp distinguishes this case from reopening a session.

```powershell
python firmware/tools/composite_usb_platform.py @probeArgs --previous windows-binding.json --output windows-repeat.json
```

## Results

Use a new output filename per observation. `result` grades current binding and SDK I/O. `enumeration` grades the relationship to the previous record, identified by SHA-256. Exit code `0` means the requested checks passed or the inventory completed, `1` means a mismatch or failed I/O, and `2` means coverage was unavailable. A normal probe without `--previous` can pass binding with `enumeration=UNVERIFIED`. Use the retained-job runner for shared-rig admission and recovery. Administrator provisioning and physical reconnection are outside the probe.

## Collect a controlled window

Run the collector from the experiment worktree with the SDK installed. Select a cell from the frozen plan and use its matching build directory. Repetition 0 runs a 30-second screen. Repetitions 1–3 each run for 60 seconds. Each window starts after a 5-second warmup. This example exercises the native USB parser and transfer pool using the seeded fixture.

```bash
cell=$(jq -r '.schedule[] | select(.cell | endswith("-native-vendor")) | .cell' "$freeze/plan.json" | head -1)
python -m firmware.tools.collect_composite_benchmark collect \
  --cell "$cell" --transport usb --build-manifest "$freeze/composite/build-manifest.json" \
  --simulate --hardware-serial SIM-TEENSY40-V3 --repetition 1 --run-id vendor-1 --output runs/vendor-1
python -m firmware.tools.collect_composite_benchmark resume --run-id vendor-1 --output runs/vendor-1
python -m firmware.tools.collect_composite_benchmark report runs/vendor-{1,2,3} --output reports/vendor
```

Set `freeze` to the retained directory containing `plan.json`, `serial/` and `composite/`. Native Serial uses `--transport serial` and the Serial manifest. Browser cells use `--transport webusb`, the composite manifest and the WebUSB fixture serial `SIM-V3-0001`. The display setting comes from the cell. Install the existing Playwright dependencies in `webusb/` for browser collection. Physical runs use the board's serial and omit `--simulate`. Physical WebUSB also takes `--browser-profile` pointing to an idle dedicated Chromium profile with a prior grant at the chosen localhost port (default 8000). The collector only enumerates existing grants. Supply the retained rig job ID via `--job-id` on scheduled workers.

Use `--context` for a JSON object containing the observed `stimulus_id`, `stimulus_configuration`, `host_load_condition`, `power_profile` and USB observations from the platform probe. The plan lists comparison keys and units. An optional `--reference` JSON records the independent instrument, matching hardware serial and stimulus ID, and its measured rate as `gpio_measured_hz` or `adc_measured_hz`. Its instrument identifier uses the field `instrument`. Supply a rate only when the instrument measured the corresponding sampling cadence. The collector retains both source hashes and their observations.

Each output directory admits one acquisition. Resume verifies the request and raw observation hashes, checks the run ID and regenerates JSON and Markdown offline. A request directory without a sealed observation indicates an interrupted collection. On a shared worker, reconcile the existing rig job before submitting further work. Exit codes are 0 for observed windows, 1 for failed windows and 2 for unavailable coverage.

The report counts inbound control and data bytes, decoded payload bytes, GPIO words and ADC pairs separately. Firmware packing estimates convert reported work ticks using the advertised clocks. Browser CPU covers the dedicated Chromium process set when stable across both snapshots. Linux browser RSS sums process RSS and can count shared pages more than once. The frame-prefix metric compares the first two GPIO words in each delivered frame. Physical acquisition workloads also count every adjacent pair, including contiguous frame boundaries. The independent reference and detector provenance remain in the retained request. A simulated or shortened window provides collector validation only.

## Capacity, pin stimulus and recovery

Generate the workload plan against the frozen baseline images. Each key under `workload_cells` is directly usable as `--cell`. Its suffix gives the workload and required negotiated speed in Mb/s. The base cell supplies the transport, codec, repetition order and duration.

```bash
python -m firmware.tools.composite_usb_benchmark --firmware-directory "$freeze" --output workload-plan.json
jq -r '.workload_cells | keys[]' workload-plan.json
```

| Workload | Image | Measurement |
| --- | --- | --- |
| `capacity` | Separate Serial or composite diagnostic | Unpaced synthetic GPIO16 RAW with a deterministic xorshift32 payload. Each frame carries its sequence and generator cycles. Use host elapsed time for transport throughput. |
| `disconnected`, `static`, `high-transition` | Frozen acquisition image | Capture the declared pin stimulus with the selected RAW or compression policy. Static requires zero observed changes. High-transition requires at least one change per two adjacent samples in both the capture and the independent reference. |
| `read-pause` | Frozen acquisition image | Pause native reads for 650 ms on hardware, force a host queue eviction, reconcile received and dropped items at STOP, then verify a second START and STOP. |
| `lease-expiry`, `reset-reconnect` | Frozen composite image | Query CDC while a separate process owns vendor acquisition. Interrupt that owner, verify the end reason, generation and sample accounting, then reconfigure and acquire again on the same board. |

Build the capacity image from the committed experiment checkout. Select the emitted manifest for the matching transport. The example runs the host validator in simulation.

```bash
python firmware/tools/build_composite_usb.py --working "$work/diagnostic" --profile composite --capacity
cell=$(jq -r '.workload_cells | keys[] | select(endswith("native-vendor@capacity@480"))' workload-plan.json)
python -m firmware.tools.collect_composite_benchmark collect \
  --cell "$cell" --transport usb --build-manifest "$manifest" --simulate \
  --hardware-serial SIM-TEENSY40-V3 --repetition 0 --run-id capacity-screen --output runs/capacity-screen
```

For physical acquisition, include `hardware_serial`, `input_condition`, `stimulus_id`, `stimulus_configuration` and `input_map` in the rig context. Copy the worker's declared signal or disconnected state for every active input. GPIO8 uses D6–D13, GPIO16 also uses D16–D23, and combined capture also uses A0/A1. For `high-transition`, supply the matching independent reference with both `gpio_measured_hz` (sampling cadence) and `gpio_transition_hz` (observed word changes per second). A missing fixture declaration, reference or observed bus speed yields `UNVERIFIED`. The speed suffix on a simulation identifies the requested plan cell only.
