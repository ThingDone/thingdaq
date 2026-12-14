---
type: report
title: ThingDAQ 1.3.0 release
created: 2026-12-14
tags: [release, firmware, usb, protocol-v3]
related: ['[[firmware-builds]]', '[[composite-usb-native-guide]]', '[[hardware-safety]]']
---

# ThingDAQ 1.3.0

Download the [GitHub release](https://github.com/ThingDone/thingdaq/releases/tag/v1.3.0)
and verify the assets against `SHA256SUMS`. Flash one image to a Teensy 4.0
and compare its INFO build ID with the table.

| Image | Build ID | Use |
| --- | --- | --- |
| `firmware.ino.hex` | `thingdaq-348edd4a7c6291bd` | USB Serial, 1 MS/s |
| `firmware-composite.ino.hex` | `thingdaq-4666dd713b152e15` | Native USB and WebUSB, including the optional higher GPIO rates |

Both images and the Python SDK use protocol v3. Install the downloaded
wheel with `python -m pip install ./thingdone_daq-1.3.0-py3-none-any.whl`.
For [native USB](../guides/composite-usb-native-guide.md), install
`python -m pip install "./thingdone_daq-1.3.0-py3-none-any.whl[usb]"`
and provide a libusb runtime. The [browser monitor](../guides/composite-usb-browser-guide.md)
is in the source archive.

The composite image advertises 2 and 4 MS/s GPIO configurations and an
8 MS/s RAW GPIO8 configuration. The latter samples D6–D13 with both ADCs
off and auxiliary disabled. Each active ADC runs at 1 MS/s. Query the
selected rate page for the exact available combinations.

Both images check D4 and D5 for the optional [Rev C carrier](../reference/hardware-safety.md#rev-c-carrier-j4).
Leave those pins free on a bare Teensy. With Rev C detected, D4 goes low
for GPIO capture and high at normal STOP. R7 holds D5 low for input direction.

## Build and validation

The firmware and SDK runtime come from `af9f01d3dd95087a3ffeb52f0d405543580fe6b1`.
The release tag adds documentation, SDK packaging metadata and a benchmark
shutdown fix. Both HEX files were built with Teensy core 1.62.0 and Arm
GNU 15.2.1. The composite image uses `--experimental-rates --buffer-profile frame-tail`.
The build manifests retain the builder's internal name `firmware.ino.hex`
and replace local workspace paths with placeholders.

On bare Teensy 4.0 serial `20428100`, the release checks used the physical
input path with no external stimulus. The following measurements exclude warmup.

| Image | Configuration | Measurement |
| --- | --- | --- |
| Serial | Both ADCs and GPIO8 or GPIO16, RAW and PACK12/RLE_AUTO | Four 15 s windows at 1 MS/s |
| Composite | GPIO8 RAW, ADCs off | 10 s and 60 s at 8 MS/s |
| Composite | Both ADCs and GPIO16 RAW | 10 s at 1 MS/s |

The 60 s composite run delivered 480,033,792 eight-bit snapshots in
60.004 s. The first Serial run lost 12 host blocks in the compressed GPIO16 case
between the final STATUS snapshot and STOP. The benchmark now consumes and
checks the queued blocks before STOP. All four cases passed on the same HEX
with the same 64-block limit. The passing runs had zero reported device or
host queue drops, sequence gaps or parser errors. The rig restored its
original Serial image after each job.

These checks cover data delivery. Rev C electrical operation, externally
driven pin mapping, analog accuracy and independent sampling cadence still
need bench measurements. The full [1.2.0 qualification matrix](protocol-v3-hardware.md)
was specific to that release. Watchdog initialization remains disabled.
