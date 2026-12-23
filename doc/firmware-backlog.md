---
type: note
title: ThingDAQ firmware backlog
created: 2026-12-21
tags: [firmware, gpio, usb]
related: ['[[release-1.3.1]]', '[[firmware-builds]]', '[[composite-usb-browser]]']
---

# Firmware backlog

## 1.4.0 candidate on HOLD

Keep [[release-1.3.1]] available for recovery. After USB allocation, bind an
exclusive board and a separately verified Serial rollback image. Repeat the
controls and independent GPIO8 RAW rate trials, freeze the resulting inputs
and qualify every enabled mode on its exact image. Include both START
matrices, sustained acquisition, error accounting and restoration after each job.

GPIO8 at 12 MS/s, adaptive RLE endurance, bare FlexIO4 and static drive
remain deferred. Run `python daq_api/examples/static_bank.py` with the
candidate SDK to exercise simulated outputs only.

## Independent follow-ups

High-rate GPIO remains Composite-only. CR-002 for Serial is out of scope.

- [ ] **First START into ADC+GPIO.** Fix or add rig coverage for transitions
  from ADC-only or GPIO-only. On 2026-12-12, firmware 1.2.0 returned
  `INTERNAL_ERROR` on the same four transitions in both passes. Repeating
  CONFIGURE/START succeeded all eight times. Confirm first-attempt success
  before retiring the site's retry. The 1.3.0 web checkpoint
  `50a77185-fc62-490c-9a30-9fcac7e3a6f7` also reports all eight retries.
  The portable and register matrices passed on main. First-attempt hardware
  behavior remains unverified. See the [transition worker](guides/composite-usb-platforms.md#first-start-transitions).
- [ ] **Composite USB identity.** Before the site switches, resolve the
  `internal-experiment` status of `16c0:04f2` for production. The candidate
  already advertises `https://daq.thingdone.com/app/`. Verify it on hardware.
- [ ] **Hardware evidence.** Retain a browser run against physical WebUSB
  (coordinate with the web app's `webusb` branch) and hardware captures at
  both 2 and 4 MS/s. Existing browser results used a fixture.
