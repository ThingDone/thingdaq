---
type: reference
title: Public v3 release builds and legacy RAW compatibility
created: 2026-10-20
tags:
  - firmware
  - build
  - protocol-v3
related:
  - '[[release-1.3.1]]'
  - '[[protocol-v3-migration]]'
  - '[[protocol-v3-upgrade]]'
  - '[[protocol-v3]]'
  - '[[release-1.1.0]]'
  - '[[composite-usb-descriptors]]'
---

# Public v3 release builds and legacy RAW compatibility

## Release images and standard build

Local builds target the 1.4.0 candidate. Production USB allocation, first START
on hardware and rollback verification remain open. Use the published pair
for recovery and match the expected build ID to the image you selected.

Download the [v1.3.1 firmware and SDK](https://github.com/ThingDone/thingdaq/releases/tag/v1.3.1)
and verify the files against `SHA256SUMS`. Choose `firmware.ino.hex` for
Serial or `firmware-composite.ino.hex` for native USB, WebUSB and high-rate
GPIO. See [[composite-usb-native-guide]] for the composite build.

Compare the INFO build ID with [[release-1.3.1]] to identify the installed
image. For local builds, use the build ID in the matching manifest.

For a Serial build, install Arduino CLI, Teensy core 1.62.0 and Arm GNU
15.2.1, then run this command from the repository root.

```bash
.venv/bin/python firmware/tools/build_firmware.py
```

The builder uses `teensy:avr:teensy40:usb=serial,speed=600,opt=o2std`.
Artifacts and `build-manifest.json` are exported under
`firmware/build/teensy.avr.teensy40.usb_serial.speed_600.opt_o2std/`.
The command builds without uploading. No private compression switches or
experiment environment variables are required.

The standard build and the [offline baseline](../../README.md) both apply
the shared EP0 completion patch to a private copy of the upstream core.
Each build has its own platform, tools and cache. The installed core stays
unchanged. The baseline pairs this firmware with a protocol-v1 simulator
and writes reports to the directory selected with `--output-dir`.

For baseline reuse, pass the standard export's `build-manifest.json` to
`baseline_prototype.py --build-manifest` from the same clean commit.
It verifies the default carrier, Serial profile, patch and platform hashes,
source inputs and exported artifacts without staging or compiling. A
`--working` export, carrier override or upstream control has a different
path or identity and cannot serve as the standard baseline.

The standard command stages under `firmware/build/staged-cores/`. Use
`--arduino-data` to select an installation other than `~/.arduino15`.
To keep each build and its artifacts together in a new directory, supply
`--working`. These commands build corrected Serial and the composite
frame-tail image with optional rates enabled.

```bash
working=benchmark-scratch/usb-build
.venv/bin/python firmware/tools/build_firmware.py --working "$working/serial"
.venv/bin/python firmware/tools/build_composite_usb.py --working "$working/composite" \
  --profile composite --experimental-rates --buffer-profile frame-tail
```

For GPIO8 qualification, append any combination of `--gpio8-rle` (8 MS/s
adaptive), `--gpio8-index` (12 MS/s RAW) and `--gpio12-rle` (12 MS/s adaptive)
to the paced Composite command. Page 6 RAW remains available. Page 7 uses
sample indices and requires the native SDK. These modes await physical
qualification. Budget a full 4,092-byte frame every 504 or 336 µs, including
on dense inputs with adaptive selection. See [[protocol-v3]].

Each prints the path to `teensy-core-*/artifacts/build-manifest.json`.
The HEX and ELF sit beside it. Both tools default to corrected Serial.
For a pristine Serial control, run
`.venv/bin/python firmware/tools/build_composite_usb.py --profile upstream --working "$working/control"`.
See
[[composite-usb-descriptors]] for the core fingerprints and offline replay.

Inspect the linked bytes before packaging. With the Composite build above,
run from the repository root with one fresh workspace under `$working/composite`.

```sh
manifest=$(echo "$working"/composite/teensy-core-*/artifacts/build-manifest.json)
.venv/bin/python firmware/tools/dump_usb_descriptors.py "$manifest"
.venv/bin/python firmware/tools/dump_usb_descriptors.py --production "$manifest"
```

The first command verifies the ELF hash and prints the descriptors. The second
is the Composite release gate. It currently exits 1 with
`HOLD: no production VID/PID allocation for ThingDAQ 16c0:04f2`.
Internal builds remain usable. Check `usb_profile.eligibility.production`
and `usb_profile.descriptor_contract.identity_scope` in the manifest.
The build ID covers the descriptor contract, patch series, verification code
and any pinned allocation file. Rebuild after changing these inputs.

Public settings come from `protocol/protocol-v3.json`, through generated
constants and `board_profile.h` / `v3_settings.h`: fixed 600 MHz, 1 MHz ADC
pairs and GPIO samples, auxiliary DISABLED (8 GPIO bits), RLE_AUTO and PACK12.
CONFIGURE selects exact advertised tuples while stopped; CPU switching is
unavailable. The SDK uses advertised defaults when v3 configuration options
are omitted:

```python
from thingdone_daq import ThingDAQ

with ThingDAQ.simulated(protocol_version=3, strict=True) as daq:
    applied = daq.configure()
    assert applied == daq.get_settings()
    print(applied)
```

The simulator default remains the historical persona for existing examples.
Select `protocol_version=3` explicitly for offline v3 work; physical opens
negotiate the firmware's supported protocol.

Manifest schema 12 records the canonical defaults, fixed-clock tuple filter,
firmware version, schema/generated-header/board-policy/recipe hashes and
public codec selection. The source identity covers all firmware sources,
v1/v2/v3 schemas, build recipes, selected patches and the staged platform
fingerprint. Composite also includes the descriptor configuration and binds
the selected rate and buffer options. Inspect `usb_profile.platform` for the
upstream, patch and staged SHA-256 values.
`SOURCE_DATE_EPOCH`, when supplied, controls the build timestamp; otherwise
the latest source-input commit supplies it. Existing ELF placement, memory
headroom and allocation ownership checks remain required.

`binary_inspection.legacy_v2_packet_retention` describes only legacy layouts.
It is not a public-v3 retention estimate: public frames include a prefix and
use different logical item counts. V3 STATUS exposes the selected layout's
retention. Published firmware **1.3.1**, wire protocol **3**, and SDK **1.3.1** are
independently versioned. The 62-cell [[protocol-v3-hardware]] results and
`firmware/soak/protocol-v3-release.json` apply to [[release-1.2.0]].

## Reproduce the paired memory check

Use the two commands above with a fresh working directory for each pair.
Retain the size summaries by redirecting each build's stdout and stderr to
the corresponding log. Run from the repository root with the pinned tools.

```bash
set -e
mkdir -p benchmark-scratch/release140
build_pair() {
  mkdir -p "$1"
  .venv/bin/python firmware/tools/build_firmware.py --working "$1/serial" >"$1/serial.log" 2>&1
  .venv/bin/python firmware/tools/build_composite_usb.py --profile composite \
    --experimental-rates --buffer-profile frame-tail --working "$1/composite" >"$1/composite.log" 2>&1
}
controls=$(mktemp -d benchmark-scratch/release140/controls.XXXXXX)
build_pair "$controls"
.venv/bin/python firmware/tools/release140_budget.py "$controls" >"$controls/before.json"
# After changing the firmware, keep controls unchanged.
candidate=$(mktemp -d benchmark-scratch/release140/candidate.XXXXXX)
build_pair "$candidate"
.venv/bin/python firmware/tools/release140_budget.py "$candidate" --controls "$controls" >"$candidate/after.json"
```

Retain each manifest, ELF, map, HEX, EEP and the Composite stack reports
under `build/core/usb.c.su` and `build/sketch/src/{teensy_usb,vendor_session,vendor_bulk}.cpp.su`.
Deltas compare each image with its own control. Sizes are bytes. The
Phase 04 pair measured as follows on Teensy 4.0.

| Linked measurement | Serial | Composite | Gate |
| --- | ---: | ---: | --- |
| Flash including headers | 190460 | 199676 | Reconcile size report |
| ITCM including ARM exception index | 32424 | 32440 | ≤32768, one bank |
| Bank padding | 344 | 328 | 32768 minus ITCM |
| RAM1 locals and stack | 32992 | 32832 | ≥32768 |
| RAM2 free | 4096 | 4128 | ≥4096 Serial, ≥3968 Composite |
| USB IRQ estimate | unavailable | 236 | ≤256 Composite |

The checker compares `_itcm_block_count`, `_estack - _ebss` and the DMA
section with the map and size log. Both queues share 200 packet pages.
Allow one 4096-byte scratch page for profitable RLE. At 4032 logical bytes
per remaining page, the worst advertised aggregate RAW byte rates of 6 and
12 MB/s give 133728 and 66864 µs of empty-pool capacity. The shortest
GPIO raw ring coverage is 8064 and 2016 µs respectively. These are storage
bounds. They do not establish physical timing or sustainable USB throughput.
See [[protocol-v3]] for rate selection and [[release-1.3.1]] for the baseline.

## Return from composite USB to Serial

On Linux, [Teensy Loader CLI 2.2 soft reboot](https://github.com/PaulStoffregen/teensy_loader_cli/blob/2.2/teensy_loader_cli.c#L311-L322)
targets Serial `16c0:0483`. Composite uses `16c0:04f2` even when a CDC port
is visible. Use the board's PROGRAM button to enter the bootloader directly.

1. Record the intended Teensy 4.0's hardware serial. Stop capture and wait
   for the stream to drain. In the browser, **Stop** releases interface 2.
   In Python, close the session after STOP. Close any serial monitors and
   disconnect other Teensy boards.
2. For [v1.3.1](../results/release-1.3.1.md), select the Serial download
   `firmware.ino.hex` and verify its SHA-256 against `SHA256SUMS`.
   `firmware-composite.ino.hex` would reinstall composite. If other wiring
   uses D4 or D5, [build Serial with `--carrier bare`](#optional-thing-done-daq-rev-c-carrier)
   instead. Local builds of either image use the name `firmware.ino.hex`.
   Check that `target.fqbn` in the adjacent `build-manifest.json` contains
   `usb=serial`.
3. Start [Teensy Loader CLI in wait mode](https://www.pjrc.com/teensy/loader_cli.html)
   (`-w`) with the Teensy 4.0 target and the verified HEX. While it waits
   for HalfKay, press and release **PROGRAM** once on the intended board.
   Wait for programming and reboot to finish.
4. Confirm the board re-enumerates as USB Serial `16c0:0483`. The port name
   may change. Use the SDK to verify that INFO reports the same hardware
   serial and the expected Serial build ID before resuming capture.

For the published v1.3.1 Serial image, replace `123456` with the recorded
serial. For a source build, also substitute the build ID from its manifest.

```bash
thingdone-daq probe --transport serial --hardware-serial 123456 --expect-build-id thingdaq-ccc054958b7f55a3
```

## Optional Thing Done DAQ Rev C carrier

Use the standard 1.3.1 Serial or [composite USB](composite-usb-native-guide.md)
build on either a bare Teensy 4.0 or Rev C. Both default to `--carrier auto`.
Firmware 1.2.0 leaves the carrier's digital buffers disabled.

Leave D4 and D5 free on a bare Teensy. The boot check looks for D4 high and
D5 low against weak opposing pulls. On a match, D4 enables both buffers
during GPIO capture. Otherwise the firmware restores the original pad settings
and captures directly. Other wiring can mimic the carrier's pull resistors.

Both build tools accept two explicit overrides.

- Use `--carrier bare` if other circuitry uses D4 or D5. It skips the probe
  and leaves both pins untouched.
- Use `--carrier rev-c` for bench diagnosis. It refuses GPIO START if the
  pull check fails. A control fault after detection blocks further GPIO
  starts until reset in both `auto` and `rev-c`.

`target.carrier` in `build-manifest.json` records the build option. Each
override has its own build ID and Serial output suffix (`.bare` or `.rev-c`).
The INFO board ID and SDK pin order stay the same. See
[J4 and the buffer controls](../reference/hardware-safety.md#rev-c-carrier-j4)
for the remaining Rev C bench checks.

## Explicit v2 RAW operation

New firmware retains v2 CONFIGURE/START and RAW data for older v2 clients.
Use an isolated environment with SDK 1.1.0, which does not negotiate v3:

```bash
python3 -m venv .maestro/playbooks/Working/v2-sdk
.maestro/playbooks/Working/v2-sdk/bin/python -m pip install 'thingdone-daq==1.1.0'
```

Run this with that environment's Python, substituting the connected device's
hardware serial:

```python
from thingdone_daq import AuxBankMode, RateProfile, Source, ThingDAQ

with ThingDAQ.open(hardware_serial=20512460, strict=True) as daq:
    daq.configure(
        adc=True,
        gpio=True,
        source=Source.HARDWARE,
        rate_profile=RateProfile.ADC_1MHZ_GPIO_1MHZ,
        aux_bank_mode=AuxBankMode.DISABLED,
    )
    daq.start()
    for block in daq.blocks(2):
        print(block)
    daq.stop()
```

This preserves v2 framing and RAW samples at the new build's fixed 600 MHz.
Selecting RAW policies in a v3 session still produces v3 frames; it does not
select v2. Close the active session before changing clients. Private research
versions `0x82`/`0x83` are not part of either compatibility workflow.

## Historical 450 MHz reproduction

The immutable 1.1.0 firmware source reference is
`e3e8417598de7494db3a93d7277ef8f0ec31bc8f`. In a separate checkout of that
revision, run its own `firmware/tools/build_firmware.py` with the pinned
toolchain. That recipe selects `speed=450` and its historical output directory.
Compare source identity, timestamp, and artifact hashes against
[the recorded release manifest and report](../results/release-1.1.0.md).

Current `build_input_experiment.py --cpu-mhz 450 --release-fixed-1mhz`
remains an explicit research selection. It compiles current sources and
does not reproduce the historical release. Never overwrite or relabel old
artifacts as public-v3 defaults. See [[protocol-v3-upgrade]] and
[[protocol-v3]] for the current contract.
