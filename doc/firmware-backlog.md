---
type: note
title: ThingDAQ firmware backlog
created: 2026-12-21
tags: [firmware, gpio, usb]
related: ['[[release-1.3.1]]', '[[firmware-builds]]', '[[composite-usb-browser]]']
---

# Firmware backlog

## After 1.3.1 · CR-002 from the web app

Deferred, unscheduled. Source on the `previews` branch of `thingdaq_web`
is `docs/change-requests/cr-002-high-rate-gpio-on-serial.md` (2026-12-21).

- [ ] **High-rate GPIO over Serial (CDC, `16c0:0483`).** Determine whether
  Serial can offer GPIO at 2 and 4 MS/s alongside ADC at 1 MS/s, plus
  standalone RAW GPIO8 at 8 MS/s. This would let the site measure rates
  over Web Serial before adding WebUSB. Composite remains the long-term
  single image.

  `--experimental-rates` currently requires `--profile composite`. Frozen
  1.3.1 Serial has 132 B of ITCM margin and 4,096 B free in RAM2, exactly
  the floor. High rates add a 32 B DMA descriptor. CDC measured 15.31 MB/s
  in [[native-usb-throughput-20261209]]. High-rate CDC remains untested.

  Preserve the ITCM, RAM1 and RAM2 floors. If the image misses any floor,
  record the shortfall in bytes for each affected region. That settles
  feasibility. If it fits, verify 60 s of RAW GPIO8 at 8 MS/s over CDC
  with zero reported loss and GPIO16 at 4 MS/s with both ADCs at 1 MS/s.
  Reconcile counts as in the composite runs, retain the results and
  publish the Serial image if it passes.

### Independent follow-ups

- [ ] **First START into ADC+GPIO.** Fix or add rig coverage for transitions
  from ADC-only or GPIO-only. On 2026-12-12, firmware 1.2.0 returned
  `INTERNAL_ERROR` on the same four transitions in both passes. Repeating
  CONFIGURE/START succeeded all eight times. Confirm first-attempt success
  before retiring the site's retry. The 1.3.0 web checkpoint
  `50a77185-fc62-490c-9a30-9fcac7e3a6f7` also reports all eight retries.
  The portable and register matrices passed on main. First-attempt hardware
  behavior remains unverified. See the [transition worker](guides/composite-usb-platforms.md#first-start-transitions).
- [ ] **Composite USB identity.** Before the site switches, resolve the
  `internal-experiment` status of `16c0:04f2` for production and change the
  WebUSB landing URL from `http://localhost:8000/` to `https://daq.thingdone.com/app/`.
- [ ] **Hardware evidence.** Retain a browser run against physical WebUSB
  (coordinate with the web app's `webusb` branch) and hardware captures at
  both 2 and 4 MS/s. Existing browser results used a fixture.
