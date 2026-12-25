---
type: note
title: ThingDAQ firmware backlog
created: 2026-12-21
tags: [firmware, gpio, usb]
related: ['[[release-1.4.0]]', '[[release-1.4.0-rig]]', '[[release-1.3.1]]', '[[firmware-builds]]', '[[composite-usb-browser]]']
---

# Firmware backlog

## 1.4.0 release scope

The [published pair](results/release-1.4.0.md) at `589211c` passed all 22
candidates and 29 finals. It excludes **hardware ADC + GPIO8 at 4 MS/s**
for every pairing of GPIO RAW or RLE_AUTO with ADC RAW or PACK12.
It retains all four combined 2 MS/s cases and standalone GPIO8 at 4 and 8 MS/s.
See the [hardware capture modes](guides/composite-usb-native-guide.md#140-hardware-capture-modes).

### Release gates

- [x] **08 · Temporary USB identity.** Verified the
  [1.4.0 policy and linked descriptors](architecture/composite-usb-descriptors.md#device-identity-and-allocation)
  on the new pair. Composite `16c0:04f2` is temporary for 1.4.0 only.
  Serial stays `16c0:0483`. Ordinary production still requires an allocation.
- [x] **12 · Fresh freeze.** Rebuilt, sealed and qualified both images under
  the temporary policy. All 59 jobs restored the original Serial image and
  verified the same board.

### Host delivery

Set `qualification_scope` to `host-delivery` in both `freeze.json` and
`qualification.json` before sealing. The [release checker](../tools/release140_packet.py)
uses `supporting_plan` for 30 comparisons (8 v1.3.1 controls and 22 candidates)
and `schedule` for 29 finals. The finals repeat the candidate cases and add
four GPIO8 RAW endurance runs at 8 MS/s (10, 60, 60 and 600 s) and three
recovery jobs. Select by stage, case name and repetition. Omitting the scope
keeps the full campaign, including independent trials.

Require all six acquisition controls to pass. Keep verified v1.3.1 ADC
START refusals in the two transition matrices as `FAIL` with complete traces
and restoration evidence. Record counts by transport in `controls/results.json`
under `control_start_refusals`. Every candidate and final START must pass
without a retry. Keep the shared-clock STOP check enabled.

## Internal 1.4.0 freeze on HOLD

**29 of 33 final jobs passed host delivery. Production HOLD.** The
[2026-12-23 rig results](results/release-1.4.0-rig.md) for the internal pair
at `53a3126` include passes for the uninterrupted 600 s GPIO8 RAW capture and
three post-fault captures. The combined ADC + GPIO8 jobs at 4 MS/s (finals
23–26) remain **UNRESOLVED**. Each has a stored PASS grade but fails the
[shared-clock count check](results/release-1.4.0-rig.md#dma-and-stop-accounting)
added after the freeze. All 67 comparison and final jobs restored the
original Serial image. Keep
[v1.3.1](https://github.com/ThingDone/thingdaq/releases/tag/v1.3.1) available for recovery.

- [x] **First START into ADC+GPIO.** Both final
  [transition matrices](guides/composite-usb-platforms.md#first-start-transitions)
  passed on the first attempt, 80/80 STARTs per transport. Each v1.3.1
  matrix retains its FAIL grade with 14 refusals. The six acquisition
  controls passed. All 26 candidates have stored PASS grades, with the
  four matching combined 4 MS/s cases also **UNRESOLVED**.

## Independent follow-ups

High-rate GPIO remains Composite-only. CR-002 for Serial is out of scope.

- [ ] **Composite USB allocation.** Bill plans to replace the temporary
  ID about a week after the decision. Verify the allocation and its digest,
  update firmware and host IDs, rebuild and requalify.
- [ ] **Combined ADC + GPIO8 at 4 MS/s.** Before restoring support in a
  future release, diagnose the STOP count skew and qualify all four policy
  pairs on a fresh freeze.
- [ ] **Physical WebUSB.** Verify the advertised `https://daq.thingdone.com/app/`
  and first STARTs with the web app's `webusb` branch before retiring the
  site's retry. The 1.3.0 web checkpoint `50a77185-fc62-490c-9a30-9fcac7e3a6f7`
  reported eight retries, as did firmware 1.2.0 on 2026-12-12.
- [ ] **Bench measurements.** All four combined GPIO8 2 MS/s finals passed
  host delivery. The earlier combined GPIO8 4 MS/s results remain **UNRESOLVED**.
  Verify pin mapping and values with external stimulus,
  measure sampling cadence against an independent clock and check electrical
  performance and signal quality. No new rate is qualified.

GPIO8 at 12 MS/s, adaptive RLE endurance, bare FlexIO4 and static drive
remain deferred. Run `python daq_api/examples/static_bank.py` with the
1.4.0 SDK to exercise simulated outputs only.
