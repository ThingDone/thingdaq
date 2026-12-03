---
type: reference
title: Native composite USB acquisition
created: 2026-12-02
tags: [python, libusb, protocol-v3]
related:
  - '[[composite-usb-experiment]]'
  - '[[composite-usb-descriptors]]'
---

# Native composite USB acquisition

Use Python 3.10–3.14 and the SDK from the `experiment/composite-webusb` branch. Run the install command from that checkout in an activated virtual environment.

## Offline

The plain SDK includes the fake backend and the example. Both commands below select the simulated device explicitly and work outside the checkout after installation.

```bash
python -m pip install ./daq_api
thingdone-daq usb-diagnose --fake-libusb --json
python -m thingdone_daq.usb_example --fake-libusb
```

The diagnostic checks the descriptors, briefly claims interface 2, opens a generation with EP0, then closes and releases it. Its JSON reports the backend, speed (null if unknown), packet size, interface, generation and session state at inspection. Failures return a nonzero exit code and JSON on stderr. The example prints INFO identity, configures the advertised defaults, reads four blocks with strict health checks, drains STOP and closes. Simulated results carry `evidence_kind=simulation`. [Example source](../../daq_api/src/thingdone_daq/usb_example.py)

To replay the seeded Phase 01 matrix through the SDK's asynchronous USB engine, run from the experiment checkout. The JSON records decoded hashes, transfer counters and declared losses. The one-block consumer intentionally evicts two GPIO blocks in each chunk policy.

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

## Experimental rate sweeps

On a stopped v3 device, call `daq.get_capabilities(V3RateProfile.ADC_1MHZ_GPIO_2MHZ)` or request the 4 MHz page. Select settings from the returned page, then call `daq.configure(settings)`. The SDK checks the exact tuple, CONFIGURE echo and GET_SETTINGS readback. Calling `daq.configure()` restores the boot defaults. The browser monitor offers the same pages before Connect. Select the `experimental-rates` fixture to exercise them offline.

An installed SDK can exercise the combined path and print the requested rates and applied timing.

```bash
thingdone-daq configure --simulate --simulator-version 3 --simulate-experimental-rates \
  --streams both --gpio-sample-rate-hz 2000000 --json
```

From the experiment checkout, generate the cell list or execute one series with the matching build manifest and a new output directory.

```bash
python -m firmware.tools.composite_usb_rate_sweep --output rate-plan.json
python -m firmware.tools.composite_usb_rate_sweep --series native-vendor-combined-gpio16-high-transition \
  --build-manifest "$MANIFEST" --hardware-serial SIM-TEENSY40-V3 --simulate --output replay
```

Physical screens use the retained-job runner and the same collector. Supply `--inputs` with a JSON object keyed by `screen-1000000`, `screen-2000000`, `screen-4000000` and `recovery-1000000`. Each entry can name `context` and `reference` files relative to the inputs file. Use the Phase 06 pin map, instrument, board serial and stimulus identity. Bind each reference to its exact `v3_settings_hex` and `request_id` (`<output-directory-name>-<series>-<step-key>`).

Record independent cadence in `gpio_measured_hz` and, for combined runs, `adc_measured_hz`. For high-transition runs include `gpio_transition_hz`. Supply independently observed repeating words aligned with START in `periodic_words_from_sample_zero.gpio` and, for combined runs, `.adc`. Each list holds 1–4096 words. An ADC word carries ADC0 in bits 0–11 and ADC1 in bits 16–27. Without an aligned reference, omit the pattern and retain the unverified result.

Each screen retains its request, raw counters and normalized result. The sweep records the first failed or unverified step and the outcome of a fresh 1 MS/s control. The unpaced capacity series uses the diagnostic image and validates PRBS payloads independently of acquisition.
