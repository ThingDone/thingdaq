---
type: reference
title: Browser composite USB acquisition
created: 2026-12-02
tags: [webusb, protocol-v3, simulation, evidence]
related:
  - '[[composite-usb-descriptors]]'
  - '[[firmware-builds]]'
  - '[[composite-usb-browser]]'
  - '[[composite-usb-native-guide]]'
  - '[[composite-usb-experiment]]'
---

# Browser composite USB acquisition

The 1.4.0 Composite candidate in [[firmware-builds]] is for internal bench work.
Mock browser tests leave physical ownership and rediscovery unverified.
Revision 2 of [[composite-usb-descriptors]] temporarily shares the v1.3.1 pair
`16c0:04f2`. Verify the decimal hardware serial and expected INFO build ID
when migrating or restoring a board. CDC supports identification and read-only
status while one acquisition owner claims interface 2 (EP5 OUT and IN).
The firmware advertises `https://daq.thingdone.com/app/`. Local development
still uses `http://localhost:8000/`. Browser permissions are origin-specific.
To switch back, [return from composite USB to Serial](firmware-builds.md#return-from-composite-usb-to-serial).

**Before flashing**, check D4 and D5. Both images default to
`--carrier auto` and probe these pins at boot. If existing circuitry on a
bare Teensy uses either pin, [build from source with `--carrier bare`](firmware-builds.md#optional-thing-done-daq-rev-c-carrier).
Rev C bench qualification is pending.

Run the monitor from the repository checkout with Python 3.10+ and Node.js 20+.

```bash
cd webusb
npm test
npm start
```

For the mocked browser tests, run `npm ci`, `npx playwright install chromium`, and `npm run test:e2e` in `webusb/`. The suite starts a loopback server on port 8173 and opens an isolated headless browser with a fake USB API. Set `WEBUSB_BROWSER_CHANNEL=chrome` to use an installed Google Chrome.

Headless Chrome passed the simulated capture, STOP and reconnect tests. Physical WebUSB remains unverified because the validation host had no matching Teensy attached. See the [browser validation report](../results/composite-usb-browser.md) for the waveform screenshot location, capture fingerprints and measured queue bounds.

Open http://localhost:8000/ to start a fixture capture. **Read status** queries the firmware counters. **Stop** drains the stream and releases Interface 2. **Export last run (JSON)** saves the latest stopped or interrupted run. To capture again, select **Connect**, choose the configuration, then **Start**. Clear **Live display** before starting for a run with no plot polling. The final counters still include every decoded item.

## Carrier diagnostics

For an optional live readout, choose **Connect**, then **Read carrier**
before **Start**. Connecting and starting never send a carrier query.
**Stop** releases the session. Each new connection clears the readout and
requires fresh discovery. Reading the snapshot never probes the pins again.

| Carrier readout | What happens during capture |
| --- | --- |
| Build, Path, Probe and Fault | Each click gets a fresh snapshot. A Path of UNAVAILABLE means that GPIO input is unavailable. Diagnostics still work. |
| Diagnostics unavailable on this firmware | v1.3.0 rejected the idle query as unknown. Further live clicks send nothing. |
| Support unknown | Discovery was skipped or did not succeed. No live query is sent. Stop, reconnect and choose **Read carrier** before **Start**. |
| Device rejected carrier read | A matched rejection such as BUSY appears beside Carrier. Capture continues. A malformed or mismatched reply, timeout or transport failure interrupts the session. |

The readout is separate from the JSON verdict. The export records the host
parser count in `cases[0].parser_errors` and the device count in
`cases[0].firmware_status.parser_errors` when available. An unsupported
command during v1.3.0 acquisition increments the device count. Any such
error fails the run even if all samples arrived and **Live display** was off.

- **Build** shows AUTO, STRICT or BARE. **Path** shows the actual boot
  selection (DIRECT, BUFFERED or UNAVAILABLE).
- **Probe** records the pull test. BARE skips it. External wiring can mimic
  a MATCH on D4/D5. A buffered selection cannot establish board identity
  or electrical qualification.
- **Fault** records the first OE, DIR or combined readback mismatch. Firmware
  releases OE and blocks buffered GPIO capture. Check D4/D5 wiring and reset
  the board. STOP, START and reconnect cannot clear the latch.

## Fixture runs

The loopback server supplies the Python-generated frames from `protocol/fixtures-v3/`. The simulated device advertises one combined GPIO8 / ADC configuration with GPIO RAW frames and packed 12-bit ADC pairs. Its EP0 and bulk transfers use the same session, read pool, parser and worker as the physical path. Device ticks advance according to the fixture settings. The host paces delivery for inspection.

Use the Fixture selector while disconnected, or append a test flag such as `?simulate=malformed` to the local URL. The flag locks the page to the named simulation for that visit.

| Fixture | Observable result |
| --- | --- |
| `healthy` | Repeating GPIO and ADC frames with contiguous sequence and sample indices |
| `carrier-legacy` | The first live click shows unknown support. After Stop and Connect, an idle read reports unavailable. |
| `carrier-buffered` | Simulated AUTO match with buffered inputs and no fault |
| `carrier-fault` | Opens stopped with a simulated latched DIR mismatch. Choose **Read carrier** before attempting capture. |
| `carrier-unavailable` | Opens stopped with CLOCK_UNAVAILABLE. ADC-only capture remains available. |
| `experimental-rates` | Select a 2, 4 or 8 MS/s GPIO page before connecting. The 4 MS/s page offers 28 settings. At 8 MS/s the two choices are hardware and synthetic RAW GPIO8 with ADC off. |
| `full-speed` | 64-byte bulk endpoint descriptors. The other personas use 512-byte descriptors |
| `malformed` | One damaged GPIO checksum, a sequence event and four missing GPIO samples |
| `slow-consumer` | Three batches produced per service opportunity. The two-frame device buffer drops excess batches and final STATUS accounts for the lost items |
| `lease-loss` | The device withdraws the lease on the next capture keepalive |
| `disconnect` | The device unplugs during capture with transfers outstanding |

## Physical capture

Each connection reads INFO and the selected capability page. Firmware 1.4.0
omits **GPIO8 + ADC · inputs** at 4 MS/s for every codec pair. Choose 1 or
2 MS/s for that combination. Standalone GPIO8 at 4 and 8 MS/s remains
available. The same USB pair can identify v1.3.1, which can still offer the
combined setting. See the [hardware mode table and CONFIGURE refusal](composite-usb-native-guide.md#140-hardware-capture-modes).

Select **WebUSB device** on localhost in a WebUSB-capable browser. Choose a previously permitted device or use **Connect** to open the chooser for experimental VID/PID `16c0:04f2`. The device must run the composite firmware and Interface 2 must be available. The session leaves CDC available. Select a setting advertised by the device and keep the page active during capture. After suspension, lease expiry or unplug, reconnect to obtain a new generation.

## Reading the evidence

The export uses the probe's version-1 `composite-usb-acquisition` envelope with a single browser case. It records the browser/platform, backend, firmware identity, Git revision, baseline, run settings, and transfer and display options. The source SHA-256 fingerprints the served client, server code and frozen fixture binaries. The configuration SHA-256 covers the exact bytes of `experiments/composite-usb.json`. Each case carries its applied v3 settings in hex. Exact 64-bit values use decimal strings. Unavailable values use JSON `null`, including negotiated USB speed and firmware counters with a clear diagnostic-validity bit.

- Requested rates are the configured GPIO snapshots/s and ADC pairs/s. Measured logical items/s counts both streams. Decoded bytes/s counts each GPIO word at its configured width and four bytes per ADC pair. Bulk IN bytes/s includes frame headers, checksums, malformed bytes and control replies received from CONFIGURE through the final STATUS. The denominator is host elapsed time across that interval.
- Queue peaks cover outstanding IN requests and completed buffers awaiting consumption in the worker. The read pool bounds both. The plot retains the latest 128 GPIO samples and refreshes at 10 Hz. Replacing older plot points leaves the acquisition loss count unchanged.
- STATUS latency measures the latest completed status query. STOP latency includes tail drain and final STATUS.
- The attached backend sets `evidence_kind` to `simulation` or `physical` when the run starts. Fixture throughput measures the local host and replay cadence. Physical link throughput requires a physical capture.

### Pass conditions and interrupted runs

A run passes only after the monitor drains the STOP tail, receives a matching
`STOPPED` STATUS with zero pending frames and confirms USB closure. ADC and GPIO
must each match the device's produced frame and item counts, with zero device
drops, index gaps, sequence events, checksum errors or parser errors. Any
available nonzero v3 fault counter fails the run, including codec deadline or
resource drops, transport, DMA, hardware, invariant and packet errors. Codec
activity, byte totals, timing and queue peaks are measurements.

`STOPPED` describes the drain. Check `passed` for the verdict. A drained run
with loss or a firmware fault shows the reason on the page and in the case's
`error` field. The monitor sums the ADC and GPIO item deficits once. Reported
drops and observed gaps can describe the same loss. If closure fails,
`transport_closed` is `null` and the run fails even after a successful drain.

Contradictory totals or an incomplete drain produce an `INTERRUPTED` export
with `passed=false` and `missing_items=null`. The case retains the reason and
last available counts, including `observed_missing_items` for gaps seen so far.
Unavailable observations remain `null`. Select **Connect** and **Start** for a
fresh session.

The native client and experiment matrix are documented in [[composite-usb-native-guide]] and [[composite-usb-experiment]].
