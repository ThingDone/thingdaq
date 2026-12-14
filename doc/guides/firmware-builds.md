---
type: reference
title: Public v3 release builds and legacy RAW compatibility
created: 2026-10-20
tags:
  - firmware
  - build
  - protocol-v3
related:
  - '[[protocol-v3-migration]]'
  - '[[protocol-v3-upgrade]]'
  - '[[protocol-v3]]'
  - '[[release-1.1.0]]'
  - '[[composite-usb-descriptors]]'
---

# Public v3 release builds and legacy RAW compatibility

## Release images and standard build

Download the [v1.3.0 firmware and SDK](https://github.com/ThingDone/thingdaq/releases/tag/v1.3.0)
and verify the files against `SHA256SUMS`. Choose `firmware.ino.hex` for
Serial or `firmware-composite.ino.hex` for native USB, WebUSB and high-rate
GPIO. See [[composite-usb-native-guide]] for the composite build.

The published v1.3.0 files and their checksums remain unchanged. Current
source builds include subsequent fixes to USB control transfers. Use the
build ID and ELF hash to distinguish them from the release.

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

Both build commands stage a private Teensy platform, tools and cache. The
standard command stages under `firmware/build/staged-cores/`. Use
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

Each prints the path to `teensy-core-*/artifacts/build-manifest.json`.
The HEX and ELF sit beside it. Both tools default to corrected Serial.
For a pristine Serial control, run
`.venv/bin/python firmware/tools/build_composite_usb.py --profile upstream --working "$working/control"`.
See
[[composite-usb-descriptors]] for the core fingerprints and offline replay.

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
retention. Firmware **1.3.0**, wire protocol **3**, and SDK **1.3.0** are
independently versioned. The 62-cell [[protocol-v3-hardware]] results and
`firmware/soak/protocol-v3-release.json` apply to [[release-1.2.0]].

## Optional Thing Done DAQ Rev C carrier

Use the standard 1.3.0 Serial or [composite USB](composite-usb-native-guide.md)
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
