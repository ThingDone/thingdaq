---
type: report
title: Composite USB operating qualification
created: 2026-12-02
tags: [usb, firmware, acquisition, qualification]
related:
  - '[[composite-usb-baseline]]'
  - '[[composite-usb-rate-envelope]]'
  - '[[composite-usb-firmware]]'
  - '[[composite-usb-native-guide]]'
  - '[[composite-usb-browser-guide]]'
  - '[[composite-usb-platforms]]'
---

# Composite USB operating qualification

**Keep Serial as default.** The grader returned 9 passed, 0 failed, 49 unverified across 58 required entries. All nine passes came from local validation. No physical acquisition reached its measurement window. The experiment establishes neither a USB transport benefit nor a GPIO capture-rate improvement. [Qualification JSON](composite-usb-qualification.json) · [Qualification rate envelope](composite-usb-qualification-rate-envelope.json)

| Physical capture mode | Control GPIO | Verified lossless rate | Useful / wire MB/s | Independent cadence error | Sustained runs / measured time |
|---|---:|---|---|---|---:|
| GPIO8 | 1 MS/s | Unknown | Unmeasured | Unmeasured | 0/3 · 0 s |
| GPIO16 | 1 MS/s | Unknown | Unmeasured | Unmeasured | 0/3 · 0 s |
| ADC + GPIO8 | 1 MS/s | Unknown | Unmeasured | Unmeasured | 0/3 · 0 s |
| ADC + GPIO16 | 1 MS/s | Unknown | Unmeasured | Unmeasured | 0/3 · 0 s |

Each sustained run requires 600 measured seconds after 5 seconds of warmup. The control uses four 16 KiB IN transfers at 600 MHz. Combined capture requests 1 Mpair/s ADC. Static cells use GPIO RLE_AUTO and combined ADC PACK12. High-transition cells use RAW. Independent sample timing, per-pin values, ADC phase and conservation through STOP remain unverified in all four modes. The 2 and 4 MS/s opt-in settings have simulation coverage only. [Frozen plan](../../experiments/composite-usb-qualification-plan.json) · [Earlier rate screens](composite-usb-rate-envelope.md)

No matched Serial/vendor repetitions measured wire overhead, throughput, queue depth, retention or host/device CPU. The linked composite build leaves 32,864 B for RAM1 locals and stack (−160 B against Serial) and 4,128 B for RAM2 heap (+32 B). The diagnostic IRQ stack estimate is 236/256 B. Runtime headroom, STOP latency and memory stability remain unknown. [Independent builds and local checks](composite-usb-qualification-local.json)

## Hardware coverage

| Target | Observation on the frozen candidate |
|---|---|
| Windows | No Windows worker with the selected board. Interface 2 WinUSB, CDC usbser and simultaneous I/O remain unverified. The linked MS OS 2.0 descriptor passed its local check. |
| Linux | No matching CDC, vendor or Serial endpoint. Non-root permissions, interface 2 claim/release and CDC status during streaming remain unverified. Eight native admissions lacked the board-specific stimulus mapping. |
| Browser | Eight Linux foreground admissions lacked a dedicated Chromium profile with a prior device grant. Windows foreground and browser suspension/reconnect have no physical observation. |
| USB speeds | The linked descriptors passed for 64-byte full-speed and 512-byte high-speed bulk endpoints. Neither 12 nor 480 Mb/s was verified on this image. Prior CDC enumeration used a different firmware hash. |
| Lifecycle and rollback | Rig job `277ed690-f065-4278-a9cf-336820b4ca81` timed out in the Teensy loader after 75 s on port 15, before programming. Resume confirmed a terminal infrastructure failure. Seven lifecycle and twelve endurance jobs were held. The worker never started. The service exposes only a pre-worker flash, so same-job Serial restore, same-board identity and acquisition remain unverified. |

The failed loader attempt contributes zero measurement time. No accepted job is pending at this checkpoint. [Physical admission and retained evidence hashes](composite-usb-qualification-admission.json)

## Candidate identity

Board serial `20428100`. The candidate manifest also binds the source epoch, HEX/ELF/map/EEPROM, descriptor bytes, package archives, SDK/browser versions and host settings. [Frozen candidate](../../experiments/composite-usb-candidate.json)

| Input | Identity |
|---|---|
| rates build / HEX | `thingdaq-d95b3ca4a3885a0b / f95df7e13325ff7572ed533237fd2e2f9e10ac68980b17eb99fddedc0a34bae4` |
| serial build / HEX | `thingdaq-acb3141726af7859 / c00615d9c5f462673833ae7066fe627d95253831081819d8df967148a12b2408` |
| Firmware source | `8e11fdd36912b399cefea2ef1e48166f6e14502b` |
| Upstream core 1.62.0 | `36a34f2bc489ed39eafee2e760191ada53fc69e522b28dff8a6eb1aa2008d29e` |
| Patched core | `35d821d6f892d3763196d7b5b08e3aea0ebc6b789f448a2331b64ada2993034d` |
| 0001-thingdaq-descriptors.patch | `16b98895783f43ece1bf716ab2979dbfa3f6ead07a8f0dec62383a0678f0fe1b` |
| 0002-thingdaq-ep0.patch | `59bf2544e38a0a0e209995c7eb36545a5b75c02fb78724b7a11aa459cecaa495` |
| 0003-thingdaq-bulk.patch | `4db03f6e24eaca72b6cd25b86d1c570360a983e2d440138391591defd8dba0d0` |
| 0004-thingdaq-session.patch | `b9ba2e0d0fba3e6c57016c96b8fb8c48e8dc149fd1ff0d842f6b42d1b500a61a` |
| 0005-thingdaq-cdc-queries.patch | `a8ffbfc1fc444f3be0f499dff3f6cbcee6e04097d077adb4669e1b3eb6bb74ea` |
| 0006-thingdaq-diagnostics.patch | `54512412b01c823eb70f69710b56ebbe635b1342f2b6c8dd5e88478af6ae5073` |
| sdk 1.2.0 source commit / SHA-256 | `ec8541949b3be22dde86bf80fa50ab83141bc9e6 / f871cf108f3608e0826366674edbc49590e56ff4f0c2bca808852fee99bdb888` |
| browser 0.1.0 source commit / SHA-256 | `ec8541949b3be22dde86bf80fa50ab83141bc9e6 / ded1ce437a79b4b51192b671cd1e9f29490d7843369bc4c70bef7366667639b9` |
| arduino-cli  Version: 1.4.1 Commit: e39419312 Date: 2026-01-19T16:13:12Z | `2e082731f7704672e9e0862e6d30af10fb93b2cd9e48f0e4e0076125ab10dae1` |
| arm-none-eabi-g++ (Arm GNU Toolchain 15.2.Rel1 (Build arm-15.86)) 15.2.1 20251203 | `a8e835322968e81deb71519abb835051899d6cb77d00453295d151c3221c670e` |

## Reproduce this checkpoint

Run in the experimental checkout. The retained Working directory supplies the environment, build workspaces, transcripts and sealed requests. Report generation verifies the indexed files and runs the qualification grader offline. The standalone grader returns 2 for this coverage. The publication command returns 0 when the recorded result reproduces.

```bash
W=/home/bill/agents/teensy_daq/.maestro/playbooks/2026-12-02-Teensydaq/Working
PY="$W/venv/bin/python"
export PYTHONPATH=.:daq_api/src
LOCAL="$W/phase08-local-569395e-cbEjjd"
LIVE="$W/phase08-live"
"$PY" -m firmware.tools.composite_usb_candidate --working "$W" --rebuilds \
  "$LOCAL"/rates/*/artifacts/build-manifest.json "$LOCAL"/serial/*/artifacts/build-manifest.json
"$PY" -m firmware.tools.report_composite_qualification --working "$W"
"$PY" -m firmware.tools.composite_usb_qualification --output "$W/phase08-replay.json" \
  "$LOCAL"/observations/* "$LIVE"/local-windows/*
```

## Collect missing evidence

**Binding.** On the Linux host run the probe as the intended unprivileged user on each available USB speed. On Windows use the inventory command before first exposure, then the binding command after enumeration. Save separate files for each host/speed and repeat with `--previous` after owned re-enumeration. The probe observes Interface 2 and CDC together. Keep the platform JSON with the gate's transcript. [Platform prerequisites and repeat procedure](../guides/composite-usb-platforms.md)

```bash
"$PY" firmware/tools/composite_usb_platform.py --hardware-serial 20428100 \
  --build-id thingdaq-d95b3ca4a3885a0b --output linux-binding.json
```

```powershell
$board = @('--hardware-serial', '20428100', '--build-id', 'thingdaq-d95b3ca4a3885a0b')
python firmware/tools/composite_usb_platform.py @board --inventory --output windows-before.json
python firmware/tools/composite_usb_platform.py @board --previous windows-before.json --output windows-binding.json
```

**Acquisition and matched comparisons.** Run in Bash on the actual target OS, using that host's Python and copy of the frozen manifests. Set `OUT` to a new evidence root, `CTX` to the fixture/USB context and `REF` to the independent observation for this run. The reference must name the exact run ID and settings bytes, observed cadence and sample-zero-aligned periodic words. Combined mode also needs ADC cadence and phase. Use a unique ID for each observation. [Native setup](../guides/composite-usb-native-guide.md) · [Browser grant](../guides/composite-usb-browser-guide.md)

```bash
C=experiments/composite-usb-candidate.json
rates="$W/$(jq -r .firmware.rates.manifest_relative_to_working "$C")"
serial="$W/$(jq -r .firmware.serial.manifest_relative_to_working "$C")"
collect() {
  "$PY" -m firmware.tools.collect_composite_benchmark collect \
    --hardware-serial 20428100 --context "$CTX" --reference "$REF" \
    --run-id "$ID" --output "$OUT/$ID" "$@"
}
ID=linux-native-gpio8-raw-01
collect --qualification-role acquisition --repetition 0 --transport usb \
  --build-manifest "$rates" --cell rate/native-vendor-digital-only-gpio8-high-transition/1000000
ID=linux-browser-gpio8-raw-01  # set REF to this run's independent reference
collect --qualification-role acquisition --repetition 0 --transport webusb \
  --browser-profile "$BROWSER_PROFILE" --build-manifest "$rates" \
  --cell rate/browser-vendor-on-digital-only-gpio8-high-transition/1000000
```

Repeat on Windows and Linux with each combination of `gpio8|gpio16`, `digital-only|combined` and `high-transition|static` in the cell name. These sweep cells require 480 Mb/s. For matched measurements use the same unswept settings and negotiated speed on both arms. On the same host, restore the corresponding image within the owned fixture workflow for each arm. Run repetitions 1, 2 and 3 with the frozen 60-second window, maintaining matched context, instrument and stimulus. Use the frozen schedule for arm order. [Benchmark policy](../../experiments/composite-usb-benchmark.json)

```bash
settings=020001030104000800000c0040420f0040420f00
rep=1
ID="linux-gpio8-vendor-r$rep"  # select this arm's REF and composite image
collect --qualification-role comparison --repetition "$rep" --transport usb \
  --build-manifest "$rates" --cell "$settings-native-vendor@high-transition@480"
ID="linux-gpio8-serial-r$rep"  # select this arm's REF and Serial image
collect --qualification-role comparison --repetition "$rep" --transport serial \
  --build-manifest "$serial" --cell "$settings-native-serial@high-transition@480"
```

**Shared rig.** Use the retained-job runner with the original service and credential. The first command below follows the accepted job by tag/ID, including after an ambiguous start response. Its recorded result is terminal. The remaining commands apply after loader access is restored. Submit a held lifecycle bundle once, then resume its directory if interrupted. The plan lists all eight lifecycle keys and all twelve endurance keys. The lifecycle worker attempts rollback in owned cleanup when the service supplies the flash adapter.

```bash
export FW_RIG_SERVICE="$(jq -r .service "$LIVE/repeat-lifecycle/provenance.json")"
runner=firmware/tools/run_composite_endurance.py
"$PY" "$runner" --resume --evidence-dir "$LIVE/repeat-lifecycle"
"$PY" "$runner" --plan
"$PY" "$runner" --submit-prepared --evidence-dir "$LIVE/cdc-coexistence"
```

After recovery, a new repeat-lifecycle attempt needs a fresh directory. For each endurance key use a new directory with context and a matching independent reference. The directory basename is the reference request ID. Runtime resource qualification also needs the worker to expose reset reason and heap/stack watermarks. Raw observations for lifecycle, resources and rollback are retained under the owned job's `observations/`. Grade new observations with explicitly selected sealed run directories, retaining the earlier admission report as history.

```bash
"$PY" "$runner" --job repeat-lifecycle --working "$W" --evidence-dir "$OUT/repeat-lifecycle-02"
key=gpio8-digital-only-1000000-r1
run="$OUT/$key-02"
"$PY" "$runner" --job "$key" --working "$W" --evidence-dir "$run" \
  --context "$CTX" --reference "$REF" --prepare-only
"$PY" "$runner" --submit-prepared --evidence-dir "$run"
# After interruption, follow the same submission.
"$PY" "$runner" --resume --evidence-dir "$run"
"$PY" -m firmware.tools.composite_usb_qualification --output "$OUT/grade.json" \
  --markdown "$OUT/comparison.md" "$LOCAL"/observations/* "$run"/observations/*
```

## Grader output

| Matched run IDs | Metric | Vendor − Serial | Outcome |
|---|---|---:|---|
| — | — | — | No complete matched repetitions |

| Required cell | Status | Reason | Run IDs |
|---|---|---|---|
| python | passed | all required probe steps passed | phase08-local-569395e-cbEjjd-python |
| portable-firmware | passed | all required probe steps passed | phase08-local-569395e-cbEjjd-portable-firmware |
| generated-protocol | passed | all required probe steps passed | phase08-local-569395e-cbEjjd-generated-protocol |
| sdk-package | passed | all required probe steps passed | phase08-local-569395e-cbEjjd-sdk-package |
| browser | passed | all required probe steps passed | phase08-local-569395e-cbEjjd-browser |
| deterministic-build | passed | all required probe steps passed | phase08-local-569395e-cbEjjd-deterministic-build |
| descriptors | passed | all required probe steps passed | phase08-local-569395e-cbEjjd-descriptors |
| resources | passed | all required probe steps passed | phase08-local-569395e-cbEjjd-resources |
| capabilities | passed | all required probe steps passed | phase08-local-569395e-cbEjjd-capabilities |
| windows-binding | unverified | no retained evidence | — |
| linux-binding | unverified | no retained evidence | — |
| full-speed | unverified | no retained evidence | — |
| high-speed | unverified | no retained evidence | — |
| cdc-coexistence | unverified | no retained evidence | — |
| timing-and-values | unverified | Physical WebUSB needs an existing dedicated browser profile with a grant; matching rig-declared input condition, board and safe pin mapping unavailable; missing Windows/browser-foreground/gpio16/combined/high-transition/1000000; missing Windows/browser-foreground/gpio16/combined/static/1000000; missing Windows/browser-foreground/gpio16/digital-only/high-transition/1000000; missing Windows/browser-foreground/gpio16/digital-only/static/1000000; missing Windows/browser-foreground/gpio8/combined/high-transition/1000000; missing Windows/browser-foreground/gpio8/combined/static/1000000; missing Windows/browser-foreground/gpio8/digital-only/high-transition/1000000; missing Windows/browser-foreground/gpio8/digital-only/static/1000000; missing Windows/native-vendor/gpio16/combined/high-transition/1000000; missing Windows/native-vendor/gpio16/combined/static/1000000; missing Windows/native-vendor/gpio16/digital-only/high-transition/1000000; missing Windows/native-vendor/gpio16/digital-only/static/1000000; missing Windows/native-vendor/gpio8/combined/high-transition/1000000; missing Windows/native-vendor/gpio8/combined/static/1000000; missing Windows/native-vendor/gpio8/digital-only/high-transition/1000000; missing Windows/native-vendor/gpio8/digital-only/static/1000000 | p08-linux-browser-vendor-on-combined-gpio16-high-transition, p08-linux-browser-vendor-on-combined-gpio16-static, p08-linux-browser-vendor-on-combined-gpio8-high-transition, p08-linux-browser-vendor-on-combined-gpio8-static, p08-linux-browser-vendor-on-digital-only-gpio16-high-transition, p08-linux-browser-vendor-on-digital-only-gpio16-static, p08-linux-browser-vendor-on-digital-only-gpio8-high-transition, p08-linux-browser-vendor-on-digital-only-gpio8-static, p08-linux-native-vendor-combined-gpio16-high-transition, p08-linux-native-vendor-combined-gpio16-static, p08-linux-native-vendor-combined-gpio8-high-transition, p08-linux-native-vendor-combined-gpio8-static, p08-linux-native-vendor-digital-only-gpio16-high-transition, p08-linux-native-vendor-digital-only-gpio16-static, p08-linux-native-vendor-digital-only-gpio8-high-transition, p08-linux-native-vendor-digital-only-gpio8-static |
| endurance | unverified | missing 3 sustained runs for (16, 'combined', 1000000); missing 3 sustained runs for (16, 'digital-only', 1000000); missing 3 sustained runs for (8, 'combined', 1000000); missing 3 sustained runs for (8, 'digital-only', 1000000) | — |
| runtime-resources | unverified | no retained evidence | — |
| repeat-lifecycle | unverified | no retained evidence | — |
| ownership | unverified | no retained evidence | — |
| host-stall | unverified | no retained evidence | — |
| lease-expiry | unverified | no retained evidence | — |
| usb-reset | unverified | no retained evidence | — |
| endpoint-recovery | unverified | no retained evidence | — |
| browser-suspension | unverified | no retained evidence | — |
| serial-rollback | unverified | no retained evidence | — |
| matched-benefit | unverified | no retained evidence | — |
| Windows/native-vendor/gpio8/digital-only/high-transition/1000000 | unverified | no retained evidence | — |
| Windows/native-vendor/gpio8/digital-only/static/1000000 | unverified | no retained evidence | — |
| Windows/native-vendor/gpio8/combined/high-transition/1000000 | unverified | no retained evidence | — |
| Windows/native-vendor/gpio8/combined/static/1000000 | unverified | no retained evidence | — |
| Windows/native-vendor/gpio16/digital-only/high-transition/1000000 | unverified | no retained evidence | — |
| Windows/native-vendor/gpio16/digital-only/static/1000000 | unverified | no retained evidence | — |
| Windows/native-vendor/gpio16/combined/high-transition/1000000 | unverified | no retained evidence | — |
| Windows/native-vendor/gpio16/combined/static/1000000 | unverified | no retained evidence | — |
| Windows/browser-foreground/gpio8/digital-only/high-transition/1000000 | unverified | no retained evidence | — |
| Windows/browser-foreground/gpio8/digital-only/static/1000000 | unverified | no retained evidence | — |
| Windows/browser-foreground/gpio8/combined/high-transition/1000000 | unverified | no retained evidence | — |
| Windows/browser-foreground/gpio8/combined/static/1000000 | unverified | no retained evidence | — |
| Windows/browser-foreground/gpio16/digital-only/high-transition/1000000 | unverified | no retained evidence | — |
| Windows/browser-foreground/gpio16/digital-only/static/1000000 | unverified | no retained evidence | — |
| Windows/browser-foreground/gpio16/combined/high-transition/1000000 | unverified | no retained evidence | — |
| Windows/browser-foreground/gpio16/combined/static/1000000 | unverified | no retained evidence | — |
| Linux/native-vendor/gpio8/digital-only/high-transition/1000000 | unverified | matching rig-declared input condition, board and safe pin mapping unavailable | p08-linux-native-vendor-digital-only-gpio8-high-transition |
| Linux/native-vendor/gpio8/digital-only/static/1000000 | unverified | matching rig-declared input condition, board and safe pin mapping unavailable | p08-linux-native-vendor-digital-only-gpio8-static |
| Linux/native-vendor/gpio8/combined/high-transition/1000000 | unverified | matching rig-declared input condition, board and safe pin mapping unavailable | p08-linux-native-vendor-combined-gpio8-high-transition |
| Linux/native-vendor/gpio8/combined/static/1000000 | unverified | matching rig-declared input condition, board and safe pin mapping unavailable | p08-linux-native-vendor-combined-gpio8-static |
| Linux/native-vendor/gpio16/digital-only/high-transition/1000000 | unverified | matching rig-declared input condition, board and safe pin mapping unavailable | p08-linux-native-vendor-digital-only-gpio16-high-transition |
| Linux/native-vendor/gpio16/digital-only/static/1000000 | unverified | matching rig-declared input condition, board and safe pin mapping unavailable | p08-linux-native-vendor-digital-only-gpio16-static |
| Linux/native-vendor/gpio16/combined/high-transition/1000000 | unverified | matching rig-declared input condition, board and safe pin mapping unavailable | p08-linux-native-vendor-combined-gpio16-high-transition |
| Linux/native-vendor/gpio16/combined/static/1000000 | unverified | matching rig-declared input condition, board and safe pin mapping unavailable | p08-linux-native-vendor-combined-gpio16-static |
| Linux/browser-foreground/gpio8/digital-only/high-transition/1000000 | unverified | Physical WebUSB needs an existing dedicated browser profile with a grant | p08-linux-browser-vendor-on-digital-only-gpio8-high-transition |
| Linux/browser-foreground/gpio8/digital-only/static/1000000 | unverified | Physical WebUSB needs an existing dedicated browser profile with a grant | p08-linux-browser-vendor-on-digital-only-gpio8-static |
| Linux/browser-foreground/gpio8/combined/high-transition/1000000 | unverified | Physical WebUSB needs an existing dedicated browser profile with a grant | p08-linux-browser-vendor-on-combined-gpio8-high-transition |
| Linux/browser-foreground/gpio8/combined/static/1000000 | unverified | Physical WebUSB needs an existing dedicated browser profile with a grant | p08-linux-browser-vendor-on-combined-gpio8-static |
| Linux/browser-foreground/gpio16/digital-only/high-transition/1000000 | unverified | Physical WebUSB needs an existing dedicated browser profile with a grant | p08-linux-browser-vendor-on-digital-only-gpio16-high-transition |
| Linux/browser-foreground/gpio16/digital-only/static/1000000 | unverified | Physical WebUSB needs an existing dedicated browser profile with a grant | p08-linux-browser-vendor-on-digital-only-gpio16-static |
| Linux/browser-foreground/gpio16/combined/high-transition/1000000 | unverified | Physical WebUSB needs an existing dedicated browser profile with a grant | p08-linux-browser-vendor-on-combined-gpio16-high-transition |
| Linux/browser-foreground/gpio16/combined/static/1000000 | unverified | Physical WebUSB needs an existing dedicated browser profile with a grant | p08-linux-browser-vendor-on-combined-gpio16-static |
