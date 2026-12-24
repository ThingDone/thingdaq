---
type: reference
title: Native composite USB acquisition
created: 2026-12-02
tags: [python, libusb, protocol-v3]
related:
  - '[[firmware-builds]]'
  - '[[composite-usb-experiment]]'
  - '[[composite-usb-descriptors]]'
---

# Native composite USB acquisition

The 1.4.0 Composite candidate in [[firmware-builds]] is for internal bench work.
Physical delivery and first START remain unverified.
Revision 2 of [[composite-usb-descriptors]] temporarily shares the v1.3.1 pair
`16c0:04f2`. Verify the decimal hardware serial and expected INFO build ID
when migrating or restoring a board. CDC supports identification and read-only
status while one acquisition owner claims interface 2 (EP5 OUT and IN).
To switch back, [return from composite USB to Serial](firmware-builds.md#return-from-composite-usb-to-serial).

**Before flashing**, check D4 and D5. Both images default to
`--carrier auto` and probe these pins at boot. If existing circuitry on a
bare Teensy uses either pin, [build from source with `--carrier bare`](firmware-builds.md#optional-thing-done-daq-rev-c-carrier).
Rev C bench qualification is pending.

Use Python 3.10–3.14. For frozen v1.3.1, install its wheel with
`python -m pip install "./thingdone_daq-1.3.1-py3-none-any.whl[usb]"`.
For source builds, run these commands from the repository root in an activated virtual environment.

## Build and capture RAW data

The optional composite image uses the vendor bulk interface for capture and CDC for diagnostics. The builder stages a private copy of Teensy core 1.62.0. Follow the [firmware build prerequisites](firmware-builds.md) and build the frame-tail configuration with the higher GPIO rates enabled.

```bash
python firmware/tools/build_composite_usb.py --profile composite --buffer-profile frame-tail \
  --experimental-rates --working benchmark-scratch/usb-build
```

Flash the `firmware.ino.hex` next to the printed build manifest. Install the USB extra and identify the board as described below. Replace `123456` with the device serial. The first command captures eight digital inputs on D6–D13 at 8 MS/s with one byte per snapshot. The second captures both ADCs and eight digital inputs in RAW mode at 1 MS/s per input.

```bash
thingdone-daq capture --transport usb --hardware-serial 123456 --usb-in-transfers 8 \
  --streams gpio --gpio-sample-rate-hz 8000000 --gpio-policy raw --strict-loss --duration 10
thingdone-daq capture --transport usb --hardware-serial 123456 --usb-in-transfers 8 \
  --streams both --adc-policy raw --gpio-policy raw --strict-loss --duration 10
```

The stock 8 MS/s page uses RAW GPIO8, auxiliary DISABLED and ADC off.
Qualification images can also advertise RLE_AUTO and the indexed 12 MS/s
page (see [[firmware-builds]]). For the latter select
`--streams gpio --rate-profile gpio8_index_12mhz --gpio-policy rle_auto`
or use `--gpio-policy raw` when advertised. Use `first_sample_index` and
`sample_period_seconds` on indexed blocks. These rates await hardware qualification. Firmware must advertise the requested page and exact configuration. The [1.3.0 development measurements](../results/raw-usb-20261212.md) cover both configurations above with 60-second windows. Earlier tests cover [native USB throughput](../results/native-usb-throughput-20261209.md) and [longer GPIO8 captures](../results/gpio8-8msps-20261209.md).

## Offline

The plain SDK includes the fake backend and the example. Both commands below select the simulated device explicitly and work outside the checkout after installation.

```bash
python -m pip install ./daq_api
thingdone-daq usb-diagnose --fake-libusb --json
python -m thingdone_daq.usb_example --fake-libusb
```

The diagnostic checks the descriptors, briefly claims interface 2, opens a generation with EP0, then closes and releases it. Its JSON reports the backend, speed (null if unknown), packet size, interface, generation and session state at inspection. Failures return a nonzero exit code and JSON on stderr. The example prints INFO identity, configures the advertised defaults, reads four blocks with strict health checks, drains STOP and closes. Simulated results carry `evidence_kind=simulation`. [Example source](../../daq_api/src/thingdone_daq/usb_example.py)

To replay the seeded Phase 01 matrix through the SDK's asynchronous USB engine, run from the repository checkout. The JSON records decoded hashes, transfer counters and declared losses. The one-block consumer intentionally evicts two GPIO blocks in each chunk policy.

```bash
python firmware/tools/composite_usb_probe.py --simulate --fake-libusb --seed 0 --frame-count 32 --queue-capacity 65536 --output benchmark-scratch/fake-usb
```

## Physical device

Use a Teensy running the experimental composite firmware and a data-capable USB cable. Install the USB extra into the same environment.

```bash
python -m pip install './daq_api[usb]'
thingdone-daq list --transport usb --json
```

- **Linux** requires a loadable libusb-1.0 runtime and user read/write access to the device node for VID `16c0`, PID `04f2`. A site udev rule can grant access to the acquisition user. [libusb permissions FAQ](https://github.com/libusb/libusb/wiki/FAQ)
- **Windows** requires an architecture-matched libusb-1.0 runtime. The binding provides Windows wheels. Check Device Manager for WinUSB on the vendor child `MI_02` and the CDC COM port on the same composite parent. The experimental firmware advertises WINUSB for interface 2. [Binding installation](https://pypi.org/project/libusb1/3.4.0/) · [libusb Windows documentation](https://github.com/libusb/libusb/wiki/Windows)

Replace `123456` with the listed decimal hardware serial. Close other owners of interface 2 first. The diagnostic uses EP0 only. The second command starts acquisition.

```bash
thingdone-daq usb-diagnose --hardware-serial 123456 --json
python -m thingdone_daq.usb_example --hardware-serial 123456
```

Windows driver binding, Linux device permissions, negotiated speed and physical throughput require checks on the target host. The fake backend models high-speed descriptors and asynchronous callbacks in software.

## 1.4.0 hardware capture modes

Use the v3 INFO firmware version and build ID together with GET_CAPABILITIES
on every connection. The USB IDs alone cannot distinguish v1.3.1 from 1.4.0.
The table lists settings accepted by the stock builds at 600 MHz. Sustained
delivery and electrical performance require separate qualification.

| GPIO rate | Page | Acquisition transport | GPIO alone | GPIO with ADC |
| --- | --- | --- | --- | --- |
| 1 MS/s | 4 (boot) | Serial or Composite vendor interface | GPIO8, GPIO16 | GPIO8, GPIO16 |
| 2 MS/s | 5 | Composite vendor interface | GPIO8, GPIO16 | GPIO8, GPIO16 |
| 4 MS/s | 0 | Composite vendor interface | GPIO8, GPIO16 | GPIO16 only |
| 8 MS/s | 6 | Composite vendor interface | GPIO8 RAW only | None |

ADC runs at 1 million pairs/s. For ADC alone use the boot page on either
transport. Pages 4, 5 and 0 allow GPIO RAW or RLE_AUTO with ADC RAW or
PACK12 for the combinations shown. The boot default is ADC + GPIO8 with
PACK12 and RLE_AUTO. Page 0 defaults to GPIO8 alone with RAW policies.

**Hardware ADC + GPIO8 at 4 MS/s is unsupported in 1.4.0** for all four
policy pairs. Use 2 MS/s for combined GPIO8 or select `--streams gpio` for
4 MS/s GPIO8. The SDK rejects the combination before CONFIGURE (CLI exit 7).
A direct CONFIGURE on a stopped, ready board returns
`UNSUPPORTED_CONFIGURATION` (8) on either transport. It leaves the applied
settings and run ID unchanged. START would use the previous settings.

Composite page 0 has 28 settings including synthetic sources. The SDK and
browser still accept the four additional settings from v1.3.1 when advertised.
Historical 32-setting pages remain decodable.

## Experimental rate sweeps

On a stopped v3 device, call `daq.get_capabilities(V3RateProfile.ADC_1MHZ_GPIO_8MHZ)` or request the 2 or 4 MHz page. Select settings from the returned page, then call `daq.configure(settings)`. The SDK checks the exact tuple, CONFIGURE echo and GET_SETTINGS readback. Calling `daq.configure()` restores the boot defaults. The browser monitor offers the same pages before Connect. Select the `experimental-rates` fixture to exercise them offline.

An installed SDK can exercise the combined path and print the requested rates and applied timing.

```bash
thingdone-daq configure --simulate --simulator-version 3 --simulate-experimental-rates \
  --streams both --gpio-sample-rate-hz 2000000 --json
thingdone-daq capture --simulate --simulator-version 3 --simulate-experimental-rates \
  --streams gpio --gpio-sample-rate-hz 8000000 --duration 0.1 --strict-loss --json
```

From the repository checkout, generate the cell list or execute one series with the matching build manifest and a new output directory.

```bash
python -m firmware.tools.composite_usb_rate_sweep --output rate-plan.json
python -m firmware.tools.composite_usb_rate_sweep --series native-vendor-digital-only-gpio8-high-transition \
  --build-manifest "$MANIFEST" --buffer-profile frame-tail \
  --hardware-serial SIM-TEENSY40-V3 --simulate --output replay
```

The historical combined GPIO8 sweep includes a 4 MS/s step and is incompatible
with 1.4.0. The digital-only GPIO8 series above retains both 4 and 8 MS/s.

Physical screens use the retained-job runner and the same collector. Supply `--inputs` with a JSON object keyed by `screen-1000000`, `screen-2000000`, `screen-4000000` and `recovery-1000000`. Include `screen-8000000` for digital-only RAW GPIO8 sweeps. Each entry can name `context` and `reference` files relative to the inputs file. Use the Phase 06 pin map, instrument, board serial and stimulus identity. Bind each reference to its exact `v3_settings_hex` and `request_id` (`<output-directory-name>-<series>-<step-key>`).

Record independent cadence in `gpio_measured_hz` and, for combined runs, `adc_measured_hz`. For high-transition runs include `gpio_transition_hz`. Supply independently observed repeating words aligned with START in `periodic_words_from_sample_zero.gpio` and, for combined runs, `.adc`. Each list holds 1–4096 words. An ADC word carries ADC0 in bits 0–11 and ADC1 in bits 16–27. Without an aligned reference, omit the pattern and retain the unverified result.

Each screen retains its request, raw counters and normalized result. The sweep records the first failed or unverified step and the outcome of a fresh 1 MS/s control. The unpaced capacity series uses the diagnostic image and validates PRBS payloads independently of acquisition.
