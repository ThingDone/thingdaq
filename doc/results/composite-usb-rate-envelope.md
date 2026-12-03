---
type: report
title: Composite USB digital-rate operating envelope
created: 2026-12-02
tags: [usb, digital-capture, qualification]
related:
  - '[[composite-usb-baseline]]'
  - '[[composite-usb-experiment]]'
---

# Composite USB digital-rate operating envelope

**Retain the 1 MS/s GPIO default and the four-transfer, 16 KiB host control.** None of the 51 physical admission checks reached a measurement window. The experiment therefore establishes neither a maximum lossless hardware rate nor a tuning winner. The 2 and 4 MS/s settings remain opt-in. [Machine-readable envelope](composite-usb-rate-envelope.json)

The final candidate has nine passing local gates and zero measured hardware seconds. Its four control modes retain unknown lossless rates. [Final operating report](composite-usb-qualification.md) · [Qualification rate envelope](composite-usb-qualification-rate-envelope.json)

## Acquisition

| Streams | Highest lossless GPIO setting in simulation | Maximum lossless GPIO rate on hardware | Physical cadence and pin values |
| --- | ---: | --- | --- |
| GPIO8 | 4 MS/s | Unknown | Unverified |
| GPIO16 | 4 MS/s | Unknown | Unverified |
| ADC + GPIO8 | 4 MS/s | Unknown | Unverified |
| ADC + GPIO16 | 4 MS/s | Unknown | Unverified |

Each row covers 18 simulated 30-second screens at 1, 2 and 4 MS/s, using native vendor USB and WebUSB with display off and on. Each path exercised RAW high-transition and static RLE_AUTO fixtures. Combined acquisition used RAW or PACK12 for the 1 Mpair/s ADC stream, respectively. All 72 screens reconciled sample counts with zero declared drops and zero parser, checksum or sequence errors. The rate column identifies the requested and applied GPIO setting. Independent pin cadence, values and ADC/GPIO phase have no physical observation. [Local validation](composite-usb-rate-local-validation.md)

## Transport and failure boundary

The rig previously enumerated board `20428100` at 480 Mb/s and verified its CDC identity. Its worker lacked the raw USB node and libusb binding needed for the vendor path. The matched Serial rollback timed out entering HalfKay before programming. The local collectors also lacked a matching board, a granted browser profile or a declared stimulus and independent reference for the requested cell. [Rig evidence](composite-usb-rig-smoke.json)

Of the 51 admission checks, 25 were initial screens, 24 were recovery controls, and two were tuning or capacity controls. The unavailable 1 MS/s controls held all 48 higher-rate cells. All 73 rate-plan cells and nine tuning cells remain physically unverified. No candidate qualified for the three 60-second repeats. These failures occurred before acquisition, leaving USB service, capture/DMA, packing, host parsing and display cost unresolved. [Admission checkpoint](composite-usb-rate-admission.json)

The separate 30-second native vendor capacity simulation verified 7,415 synthetic frames at 1.0003 useful MB/s and 1.0156 wire MB/s. Physical useful and wire ceilings remain unknown. No matched hardware windows establish a throughput gain, and no independent clock measurement establishes a cadence-accuracy improvement. [Frozen transport baseline](composite-usb-baseline.md)

## Buffer and CPU limits

The 600 MHz firmware control uses two endpoint slots, 1,024-byte copies, the default short-packet policy and an 8,192-byte transmit service budget. The host reserves 65,536 bytes for four inbound transfers. Both the one-slot and 512-byte-copy variants increased linked RAM2 headroom over the tuning control, by 1,536 and 1,024 bytes respectively. Actual queue occupancy, retention under load, device and host CPU, loss and STOP latency remain unmeasured on hardware. [Build and artifact manifest index](composite-usb-rate-local-validation.json)

The rate image leaves 32,864 bytes for RAM1 locals and stack and 4,128 bytes for the RAM2 heap. Against the matched Serial build these are −160 and +32 bytes. The diagnostic USB IRQ stack estimate is 236 of 256 bytes. At 4 MS/s combined GPIO16, the derived GPIO descriptor deadline is 302,400 CPU cycles, raw service slack after lookahead is 1.008 ms, and nominal capacity of an empty shared RAW packet pool is 67.2 ms. These build limits give the deadlines a physical run must meet. [Local build qualification](composite-usb-rate-local-validation.md)

The frozen inputs, retained aggregate paths and SHA-256 digests are in the JSON evidence index. The admission and build records can also be read at their immutable Git revision. [Evidence index](composite-usb-rate-envelope.json) · [Frozen checkpoint](https://github.com/ThingDone/thingdaq/tree/d9e8d9a866b07b5cc743fa9d69189d62241390c7/doc/results)
