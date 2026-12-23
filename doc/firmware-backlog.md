---
type: note
title: ThingDAQ firmware backlog
created: 2026-12-21
tags: [firmware, gpio, usb]
related: ['[[release-1.4.0-rig]]', '[[release-1.3.1]]', '[[firmware-builds]]', '[[composite-usb-browser]]']
---

# Firmware backlog

## 1.4.0 candidate on HOLD

**29 of 33 final jobs passed host delivery. Production HOLD.** The
[2026-12-23 rig results](results/release-1.4.0-rig.md) for the internal pair
at `53a3126` include passes for the uninterrupted 600 s GPIO8 RAW capture and
three post-fault captures. The combined ADC + GPIO8 jobs at 4 MS/s (finals
23–26) remain **UNRESOLVED**. Each has a stored PASS grade but fails the
[shared-clock count check](results/release-1.4.0-rig.md#dma-and-stop-accounting)
added after the freeze. All 67 comparison and final jobs restored the
original Serial image. Keep
[v1.3.1](https://github.com/ThingDone/thingdaq/releases/tag/v1.3.1) available for recovery.

### Production gates

- [ ] **08 · Composite USB identity.** Obtain a written ThingDAQ allocation
  covering firmware distribution. Record and verify the
  [allocation and digest](architecture/composite-usb-descriptors.md#device-identity-and-allocation).
  Composite `16c0:04f2` remains `internal-experiment`. Serial uses stock `16c0:0483`.
- [ ] **12 · Production freeze.** Update the affected firmware and host IDs,
  rebuild both images, freeze the exact pair and repeat qualification with
  verified Serial restoration after every job. The internal results apply
  only to the tested builds.

### Host delivery

- [ ] **Combined ADC + GPIO8 at 4 MS/s.** Diagnose and fix the skew between
  the ADC and GPIO STOP counts. Qualify the affected cases on a new freeze
  with the shared-clock check enabled in the grader.
- [x] **First START into ADC+GPIO.** Both final
  [transition matrices](guides/composite-usb-platforms.md#first-start-transitions)
  passed on the first attempt, 80/80 STARTs per transport. Each v1.3.1
  matrix retains its FAIL grade with 14 refusals. The six acquisition
  controls passed. All 26 candidates have stored PASS grades, with the
  four matching combined 4 MS/s cases also **UNRESOLVED**.

For a repeat on the stock pair, set `qualification_scope` to `host-delivery`
in both `freeze.json` and `qualification.json` before sealing. In the
[release checker](../tools/release140_packet.py), `supporting_plan` selects
the 34 comparisons and `schedule` selects the 33 final jobs. Omitting the
scope keeps the full campaign, including independent trials.

Require all six acquisition controls to pass. Keep verified v1.3.1 ADC
START refusals as `FAIL` with complete traces and restoration evidence.
Record counts by transport in `controls/results.json` under
`control_start_refusals`. Every candidate and final START must pass without
a retry.

## Independent follow-ups

High-rate GPIO remains Composite-only. CR-002 for Serial is out of scope.

- [ ] **Physical WebUSB.** Verify the advertised `https://daq.thingdone.com/app/`
  and first STARTs with the web app's `webusb` branch before retiring the
  site's retry. The 1.3.0 web checkpoint `50a77185-fc62-490c-9a30-9fcac7e3a6f7`
  reported eight retries, as did firmware 1.2.0 on 2026-12-12.
- [ ] **Bench measurements.** All four combined 2 MS/s finals passed host
  delivery. The four combined 4 MS/s finals remain **UNRESOLVED**.
  Verify pin mapping and values with external stimulus,
  measure sampling cadence against an independent clock and check electrical
  performance and signal quality. No new rate is qualified.

GPIO8 at 12 MS/s, adaptive RLE endurance, bare FlexIO4 and static drive
remain deferred. Run `python daq_api/examples/static_bank.py` with the
candidate SDK to exercise simulated outputs only.
