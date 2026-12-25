# Python SDK changelog

## 1.4.0 — [2026-12-24](https://github.com/ThingDone/thingdaq/releases/tag/v1.4.0)

- Retain protocol v3 and the 1 MHz Serial default. Composite supports 2 and
  4 MS/s GPIO and standalone 8 MS/s RAW GPIO8 on the vendor interface.
- Exclude hardware ADC + GPIO8 at 4 MS/s for all codec pairs on firmware
  1.4.0. Keep v1.3.1 settings when advertised and preserve historical decoding.
- Keep 12 MS/s GPIO8, high-rate adaptive encoding, packed inputs, bare-only
  FlexIO and static drive out of the release. Research peers require
  explicit discovery. The release passed host delivery with a temporary
  Composite ID. Check INFO on reconnect because v1.3.1 shares that ID.
- Report indexed GPIO `StreamAnomaly` positions through `indexed_span` and
  `expected_first_sample_index`, leaving both 8 MHz tick fields unset.

## 1.3.1 — corrective release

- Fix firmware 1.3.0 acquisition faults: preserve GPIO8 scatter/gather and
  the logical STOP tail, count paired ADC/GPIO and trailing GPIO16 losses once,
  latch ADC and GPIO DMA errors before teardown, and verify final v3 STATUS
  against real ring losses and USB output.
- Retain failed START ownership through verified DMA teardown, retry trigger
  cleanup until stopped readback succeeds, and commit v3 epochs only after arm.
  The v3 simulator reports unresolved rollback the same way.
- Add optional, read-only `GET_CARRIER` (`ThingDAQ.get_carrier()`,
  `thingdone-daq probe --carrier`) reporting carrier mode, boot path, probe and
  latched OE/DIR fault. Older v3 firmware returns `None`. On an acquisition
  channel, call it once while stopped before reading it live.
- CLI help and JSON `command` use the invoked spelling. On v3, `configure`,
  `monitor` and `capture` reject v2-only or unadvertised rate profiles before
  CONFIGURE (exit 7).
- Firmware 1.3.1, wire protocol 3 and SDK 1.3.1 remain independent version
  axes. No wire-version or default-build change.

## 1.3.0 — [GitHub release](https://github.com/ThingDone/thingdaq/releases/tag/v1.3.0)

- Add optional libusb acquisition, USB discovery and diagnostics, and a
  simulated USB backend. Serial remains the default transport.
- Query individual protocol v3 rate pages before configuring capture.
  The optional 2 and 4 MS/s GPIO pages allow combined acquisition at
  1 MS/s per ADC. The 8 MS/s page supports RAW GPIO8 alone.

## 1.2.0 — [GitHub release](https://github.com/ThingDone/thingdaq/releases/tag/v1.2.0)

- Add public protocol-v3 negotiation, metadata, configuration, streaming and
  decoding, with advertised 600 MHz / 1 MHz / RLE_AUTO / PACK12 defaults.
- Extend pre-release v3 STATUS with logical/encoded byte totals and selected
  health counters. Diagnostic availability decodes to `None`/JSON `null`;
  strict health checks reject reported codec, DMA, parser and transport faults.
  The 384-byte STATUS schema requires matching firmware and SDK candidates.
- Retain v1/v2 decoding and explicit legacy simulator personas. Older v2 SDKs
  can use the new firmware's v2 RAW compatibility path.
- Install the offline upgrade/compatibility demo as
  `python -m thingdone_daq.protocol_upgrade`; retain the checkout example wrapper.
  Update the v3 contract, current guides and client/firmware migration matrix.
- Firmware 1.2.0, wire protocol 3 and SDK 1.2.0 are independent version axes.
  The release passed all 62 physical qualification cases.

## 1.1.0 — first public package

- Publish the Python SDK as `thingdone-daq`, imported as `thingdone_daq`.
- Rename console commands to `thingdone-daq`, `thingdone-daq-demo`, and
  `thingdone-daq-soak`.
- Retain the `ThingDAQ` facade, typed models, optional NumPy integration,
  simulator, calibration formats, and firmware identity conventions.
- Support firmware 1.1.0 and protocol v2 with fixed 1 MHz ADC/GPIO acquisition;
  historical simulator profiles remain available for offline regression.

Migration from the private `thingdaq-local` distribution requires updating
imports from `thingdaq` to `thingdone_daq` and command names as above. The
private package name and import alias are not shipped in this distribution.
See the package README for known throughput and alignment limitations.
