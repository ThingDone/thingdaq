---
type: report
title: ThingDAQ 1.4.0 release
created: 2026-12-24
tags: [release, firmware, usb, protocol-v3]
related: ['[[release-1.4.0-rig]]', '[[usb-8m-fixture-isolation-20261224]]', '[[firmware-builds]]', '[[firmware-backlog]]']
---

# ThingDAQ 1.4.0

[Download firmware and Python SDK 1.4.0](https://github.com/ThingDone/thingdaq/releases/tag/v1.4.0)
for Teensy 4.0. The [tag](https://github.com/ThingDone/thingdaq/tree/v1.4.0)
points to the tested commit `589211c94be321251d43a1ae36cf88b50e407ad7`.
Both images use protocol v3 and a fixed 600 MHz CPU.

## Install and identify the board

Download all ten release assets into one directory and run
`sha256sum -c SHA256SUMS`. The SHA-256 of
[`SHA256SUMS`](https://github.com/ThingDone/thingdaq/releases/download/v1.4.0/SHA256SUMS)
is `9d4ec902f20ceca58ed6fdc6985f1ec600f32e316849e10772d1b1ba77f37ba9`.

| Image | USB VID:PID | INFO build ID |
| --- | --- | --- |
| [Serial](https://github.com/ThingDone/thingdaq/releases/download/v1.4.0/firmware.ino.hex) | `16c0:0483` | `thingdaq-a1b9e79284a7ef05` |
| [Composite](https://github.com/ThingDone/thingdaq/releases/download/v1.4.0/firmware-composite.ino.hex) | `16c0:04f2` | `thingdaq-a988efdd5f700748` |

**Composite uses a temporary ID for 1.4.0 only.** Bill plans to replace it
about a week after the 2026-12-23 [decision](../architecture/composite-usb-descriptors.md#device-identity-and-allocation).
The ordinary production allocation remains open. v1.3.1 shares the ID.
Verify hardware serial, INFO version and build ID on every connection.

Both images probe D4 and D5 at boot. Leave them free on a bare Teensy or
[build with `--carrier bare`](../guides/firmware-builds.md#optional-thing-done-daq-rev-c-carrier)
if wired. For [Serial recovery](../guides/firmware-builds.md#return-from-composite-usb-to-serial),
flash `firmware.ino.hex` and verify the Serial build ID above.

Install `python -m pip install ./thingdone_daq-1.4.0-py3-none-any.whl`.
For native USB use libusb and
`python -m pip install "./thingdone_daq-1.4.0-py3-none-any.whl[usb]"`.
The frozen SDK README still references the prior release. Use the 1.4.0
wheel and images linked here. All ten public downloads matched the staged
files byte for byte. The downloaded wheel passed `pip check` and a strict-loss
v3 simulated capture in a fresh environment. Distribution is through GitHub.

## Hardware settings

| GPIO rate | Transport | GPIO alone | GPIO with ADC |
| --- | --- | --- | --- |
| 1 MS/s | Serial or Composite | GPIO8, GPIO16 | GPIO8, GPIO16 |
| 2 MS/s | Composite | GPIO8, GPIO16 | GPIO8, GPIO16 |
| 4 MS/s | Composite | GPIO8, GPIO16 | GPIO16 only |
| 8 MS/s | Composite | GPIO8 RAW only | None |

ADC samples 12-bit pairs at 1 million pairs/s. Use the 1 MS/s page for ADC
alone. At 1, 2 and 4 MS/s, select GPIO RAW or RLE_AUTO and ADC RAW or PACK12.
GPIO16 uses the auxiliary input bank. Composite capture uses vendor interface
2. Its CDC port provides diagnostics. Query the
[exact settings](../guides/composite-usb-native-guide.md#140-hardware-capture-modes)
before configuring.

**Hardware ADC + GPIO8 at 4 MS/s is unsupported for all four codec pairs.**
Use 2 MS/s for combined GPIO8 or select GPIO alone for 4 or 8 MS/s.
A refused CONFIGURE leaves the previous settings active.

## Host delivery qualification

The fresh campaign passed **22/22 candidates and 29/29 finals**. All 59 jobs,
including eight v1.3.1 controls, restored the original Serial image and
verified the same board. The [validation file](https://github.com/ThingDone/thingdaq/releases/download/v1.4.0/release-validation.json)
counts only the 29 finals and their restorations.

- After standalone ADC stops, firmware retires a single pending ADC_ETC
  transfer before arming the next run. Serial and native USB each passed
  40/40 transition pairs, with all 160 STARTs succeeding on the first attempt.
  The v1.3.1 controls each retained 14 START refusals and passed 26/40 pairs.
- Across 30 delivery windows and 160 transition legs, all 190 STOP drains
  reconciled with zero published loss. All four combined GPIO8 codec pairs
  passed at 2 MS/s. Independent clock and signal measurements remain open.
- Standalone GPIO8 RAW passed 10, 60, 60 and 600 s at 8 MS/s with fixture
  voltage polling paused. The long run delivered 4,800,035,520 samples through
  STOP. Die temperature measured 47.106 °C before START and 55.088 °C both
  during capture and after STOP. Only the 600 s run sampled all three phases.
- Fresh captures after read pause, lease expiry and USB reset/reconnect
  matched the expected synthetic payloads. External stimulus, pin values,
  electrical behavior and physical WebUSB remain unverified.

The [internal 29/33 result](release-1.4.0-rig.md) remains on HOLD. Its four
combined ADC + GPIO8 4 MS/s cases failed the shared-clock STOP check. Two
later attempts also remain separate. One lost USB during a
[60 s capture](usb-8m-fixture-isolation-20261224.md), with cause unknown.
Another lacked a valid baseline temperature. The native worker now requires
a valid baseline before the instrumented START. Only the fresh, sealed
campaign qualified this release for host delivery.
