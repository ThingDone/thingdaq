---
type: note
title: ThingDAQ firmware backlog
created: 2026-12-21
tags: [firmware, gpio, usb]
related: ['[[release-1.3.1]]', '[[firmware-builds]]', '[[composite-usb-browser]]']
---

# Firmware backlog

## 1.4.0 candidate on HOLD

Keep [[release-1.3.1]] available for recovery. Use the
[shared rig](guides/composite-usb-platforms.md#shared-rig-recovery-on-port-15)
for delivery checks while the [Composite allocation](architecture/composite-usb-descriptors.md#device-identity-and-allocation)
is pending. After allocation, rebuild and qualify the exact production images.

For the stock Serial and Composite pair, set `qualification_scope` to
`host-delivery` in both `freeze.json` and `qualification.json` before sealing.
Generate the case plan with `tools.release140_packet.schedule`. This scope
requires the 34 control and candidate jobs and 33 final jobs, including
both first-START matrices, fault recovery, an uninterrupted 600-second
GPIO8 RAW run and verified Serial restoration after every job.

The six acquisition controls must pass. Preserve a v1.3.1 transition START
refusal as `FAIL` in the comparison record. Store verified refusal counts by
transport in `controls/results.json` under `control_start_refusals`. Only
matched ADC START errors with complete traces and verified restoration qualify
as comparison findings. The candidate and final images must pass every START
without a retry.

External stimulus, independent sample timing, electrical checks and physical
WebUSB are follow-ups. The validation asset labels them unverified. Delivery
alone cannot establish a new sample rate. Omitting the scope keeps the full
campaign, including independent trials.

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
