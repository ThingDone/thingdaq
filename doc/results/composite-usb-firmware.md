---
type: report
title: Composite USB firmware lifecycle and memory validation
created: 2026-12-02
tags: [firmware, teensy, usb, acquisition]
related:
  - '[[composite-usb-experiment]]'
  - '[[composite-usb-descriptors]]'
---

# Composite USB firmware validation

The Serial rollback and composite vendor profiles built from clean inputs at `2131e42f6277e8e0ae6daf2eb5d17891d5f3fe1a`. Both used isolated copies of Teensy core 1.62.0 with Arduino CLI 1.4.1, Arm GNU 15.2.1, 600 MHz and `-O2`. The build checks passed for placement, allocation overlap and headroom. SHA-256 verification covered each source fingerprint and all eight exported ELF, HEX, map and EEPROM artifacts. The JSON records the local run directory, both manifest paths and hashes, and the individual artifact hashes. [Build and test evidence](composite-usb-firmware.json)

## Linked resource use

| Metric | Serial | Composite | Composite minus Serial |
| --- | ---: | ---: | ---: |
| Flash code, bytes | 149,436 | 155,692 | +6,256 |
| Flash data, bytes | 28,036 | 28,296 | +260 |
| RAM1 free for locals and stack, bytes | 33,024 | 32,864 | −160 |
| RAM2 free for heap, bytes | 4,096 | 4,160 | +64 |
| 4,096-byte packet frames | 200 | 200 | 0 |

Both profiles passed the overlap check for 13 managed allocations. Against the 32,768-byte RAM1 floor, composite has 96 bytes of margin. Serial meets its 4,096-byte RAM2 floor exactly. Composite has 192 bytes above its 3,968-byte floor. Its diagnostic IRQ stack estimate was 236 bytes against a 256-byte budget. Both profiles retained 819,200 bytes of packet storage.

Composite reallocates six CDC RX pages to two 1,024-byte vendor IN buffers and two 512-byte OUT buffers. One 2,048-byte CDC TX page funds the separate CDC query buffers. These changes matter when comparing queue pressure between profiles. [Buffer and diagnostic contract](../architecture/composite-usb-descriptors.md)

## Portable lifecycle results

The focused run passed 452 tests and 43 subtests. Its two skips cover codec modes outside the historical 450 MHz profile. The full suite passed 2,757 tests and 17,194 subtests, with 27 skipped. Tests exercised partial and zero writes, queue pressure, delayed and stale completions, the CDC autoflush guard, and the Phase 02 descriptors. A fresh dump of the composite ELF matched the configured vendor endpoints at both speeds.

With vendor acquisition running, CDC served `INFO`, `GET_CAPABILITIES`, `GET_SETTINGS` and `GET_STATUS`. CDC mutation requests returned `UNSUPPORTED_CONFIGURATION`. The session tests exercised a 1,000 ms keepalive interval and a 5,000 ms firmware lease, including expiry and generation-scoped reopen.

At both simulated clock profiles (450 and 600 MHz), a reset interrupted a data frame after 112 bytes. For each source, the public SDK decoded 4,032 items and the firmware declared 4,032 dropped, accounting for all 8,064 generated ADC pairs and all 8,064 generated GPIO samples. A fresh parser accepted the next run from byte zero with the same request IDs. [Cross-language test](../../firmware/tests/test_v3_cross_language.py)

## Physical USB qualification

Phase 06 still needs measurements on a board for HS/FS enumeration, Linux CDC and vendor access, Windows COM and WinUSB binding, concurrent CDC queries during capture, and recovery after disconnect. The physical IRQ stack watermark, payload throughput, queue pressure, sample loss and STOP latency at 1 MS/s remain unmeasured for this pair of artifacts.
