---
type: report
title: ThingDAQ 1.3.1 release
created: 2026-12-21
tags: [release, firmware, usb, protocol-v3]
related: ['[[release-1.3.0]]', '[[firmware-builds]]', '[[hardware-safety]]']
---

# ThingDAQ 1.3.1

Firmware 1.3.1 fixes GPIO8 DMA shutdown and loss accounting. STOP preserves
DMA faults, and failed starts retain ownership until cleanup succeeds.
Python and WebUSB report carrier detection and latched control faults.
The wire protocol remains v3.

Download the [GitHub release](https://github.com/ThingDone/thingdaq/releases/tag/v1.3.1).
Run `sha256sum -c SHA256SUMS` in the directory containing all ten files.
Flash one image to a Teensy 4.0 and check the INFO build ID.

| Image | Build ID | Use |
| --- | --- | --- |
| `firmware.ino.hex` | `thingdaq-ccc054958b7f55a3` | USB Serial at 1 MS/s and [Serial recovery](../guides/firmware-builds.md#return-from-composite-usb-to-serial) |
| `firmware-composite.ino.hex` | `thingdaq-786d3f00aba010c3` | [Native USB](../guides/composite-usb-native-guide.md), [WebUSB](../guides/composite-usb-browser-guide.md) and higher GPIO rates |

Leave D4 and D5 free on a bare Teensy. Both images probe those pins at boot.
When the [Rev C carrier](../reference/hardware-safety.md#rev-c-carrier-j4)
is detected, D4 controls both buffer enables and R7 holds D5 low for input.

Install the SDK with `python -m pip install ./thingdone_daq-1.3.1-py3-none-any.whl`.
For native USB, provide libusb and use
`python -m pip install "./thingdone_daq-1.3.1-py3-none-any.whl[usb]"`.
Run `thingdone-daq probe --carrier` while stopped.

## Build and validation

The tag and firmware source are `fddfd6ad15d01d004cd3942965784223f531aa91`.
The SDK inputs were unchanged from `a69745b7223992b75e30300e99e93162ccd2bd79`.
Both builds used Teensy core 1.62.0 and Arm GNU 15.2.1. Composite used
`--experimental-rates --buffer-profile frame-tail`. Both manifests retain
the builder filename `firmware.ino.hex` and use placeholders for local paths.

All ten public downloads matched the tested packet. The downloaded wheel
passed `pip check` and a strict simulated v3 capture in a fresh environment.

Nine physical cases ran on one bare Teensy 4.0 with unstimulated inputs.
The [measurements](https://github.com/ThingDone/thingdaq/releases/download/v1.3.1/release-validation.json)
exclude warmup and STOP. ADC counts are pairs and GPIO counts are snapshots.

| Image | Configuration | Measured host delivery |
| --- | --- | --- |
| Serial | Both ADCs and GPIO8 or GPIO16, RAW and PACK12/RLE_AUTO | Four 15 s windows within 0.02% of 1 MS/s per stream |
| Composite | Both ADCs and GPIO16 RAW | 999,974 pairs/s and 999,974 snapshots/s over 10 s |
| Composite | GPIO8 RAW, ADCs off | 1,999,923 and 4,000,163 snapshots/s over 10 s each |
| Composite | GPIO8 RAW, ADCs off | 80,043,264 snapshots in 10.0051 s and 480,037,824 in 60.0044 s |

At 8 MS/s use D6–D13 with the auxiliary bank disabled. Final host totals,
including warmup and shutdown, matched device production for all 14 active
streams. No run reported loss, sequence errors or CPU throttling. All six
jobs restored the original Serial image.

These checks cover host delivery. Rev C electrical behavior, externally
driven pin mapping, analog accuracy and sampling cadence against an
independent clock remain unverified.
