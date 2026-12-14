---
type: reference
title: Hardware Safety
created: 2026-08-29
tags:
  - thingdaq
  - hardware-safety
  - teensy-4-0
  - adc
  - gpio
related:
  - '[[Quickstart]]'
  - '[[Python-API]]'
  - '[[Calibration]]'
  - '[[ADR-003-GPIO-Clock-DMA]]'
  - '[[ADR-004-ADC-Trigger-DMA]]'
  - '[[Phase-07-Dual-ADC]]'
  - '[[Phase-08-Combined-Acquisition]]'
  - '[[Phase-09-Loss-Recovery]]'
---

# ThingDAQ hardware safety for Teensy 4.0

> [!IMPORTANT]
> The 1.2.0 release uses protocol v3 at 600 MHz, with ADC pairs and GPIO at
> 1 MHz. The 1.3.0 development builds add optional higher GPIO rates and
> Rev C support. Check live capabilities and use block sample timestamps.
> Phase-numbered results and legacy v1 examples below are historical.

> [!CAUTION]
> This project targets Teensy 4.0 / i.MX RT1062 only. Treat A0/A1, D6-D13 and D16-D23
> as 0-3.3 V inputs. They are not 5 V tolerant. Software validation,
> calibration, clipping, or simulator success cannot protect a physical pin.

This guide defines the safe interpretation boundary for current firmware. It
is not a substitute for reviewing the Teensy 4.0 schematic/datasheet and the
external circuit before connection.

## Fixed input map

| Logical input | Teensy pin | Internal path | Current use |
| --- | --- | --- | --- |
| ADC0 | A0 / D14 | NXP ADC1 channel 7 | 12-bit raw code, nominal 1 MS/s |
| ADC1 | A1 / D15 | NXP ADC2 channel 8 | 12-bit raw code, nominal 1 MS/s, 500 ns after ADC0 |
| GPIO bit 0 | D6 | packed digital input | nominal 1 MS/s |
| GPIO bit 1 | D7 | packed digital input | nominal 1 MS/s |
| GPIO bit 2 | D8 | packed digital input | nominal 1 MS/s |
| GPIO bit 3 | D9 | packed digital input | nominal 1 MS/s |
| GPIO bit 4 | D10 | packed digital input | nominal 1 MS/s |
| GPIO bit 5 | D11 | packed digital input | nominal 1 MS/s |
| GPIO bit 6 | D12 | packed digital input | nominal 1 MS/s |
| GPIO bit 7 | D13 | packed digital input | nominal 1 MS/s |
| GPIO bits 8–15 (optional INPUT bank) | D16–D23, in order | packed digital inputs | nominal 1 MS/s |

Physical START and STOP keep D6-D13 and the enabled D16-D23 bank in input mode. The fail-closed GPIO capture
diagnostic is non-driving. That behavior does not make an externally unsafe
voltage, contention path, or ground offset safe.

## Rev C carrier J4

The optional Thing Done DAQ Rev C PCB preserves the existing pin order. Read
J4 by **pad number**. GPIO bit `n` connects to pad `20 - n`.

| J4 pad | Signal | Teensy pin |
| --- | --- | --- |
| 20 down to 13 | GPIO bits 0 through 7 | D6 through D13 |
| 12 down to 5 | GPIO bits 8 through 15 | D16 through D23 |
| 4 | ADC0 | A0 / D14 |
| 2 | ADC1 | A1 / D15 |
| 1 and 3 | Ground | GND |

Use the [standard 1.3.0 build](../guides/firmware-builds.md#optional-thing-done-daq-rev-c-carrier).
R8 (1 kΩ) holds the shared active-low enable high at reset. R7 (10 kΩ)
holds D5 low for input direction on the upper bank. The firmware keeps D5
as an input. At boot it checks both pulls with weak opposing pulls and both
drivers off. D4 must read high and D5 low for all 48 samples. A match
permits D4 to drive high while idle. Before GPIO capture,
both banks must be inputs, even in GPIO8 mode. D4 then goes low to enable both
[SN74LVC245A buffers](https://www.ti.com/lit/ds/symlink/sn74lvc245a.pdf#page=9).
STOP drives D4 high. A control readback mismatch releases D4 to R8 and
blocks further GPIO starts until reset.

On a bare Teensy, leave D4 and D5 unconnected. When the check finds no match,
the standard firmware restores the pads and uses direct GPIO capture. Use
`--carrier bare` if external wiring uses either pin, since another circuit
could also hold D4 high and D5 low.

The TLV9062 unity-gain followers feed A0 and A1 independently of D4. Retain
the nominal 0–3.3 V ADC range and raw codes. Connect USB power before applying
analog signals and remove those signals before disconnecting USB to avoid
backfeeding the 3.3 V rail. Use a separate [calibration profile](../architecture/calibration.md)
for measurements made at J4.

Rev C physical qualification is pending. Keep bench stimuli within 0–3.3 V,
including the buffered digital inputs, until the assembled board is checked.

- [ ] Scope D4 and D5 through reset, ADC-only capture, GPIO START and STOP.
- [ ] Walk a single high bit through both banks and check the D13 LED load.
- [ ] Verify a known pattern in 8 MS/s RAW GPIO8 with ADCs off, including
  first samples, timestamps and loss counters.
- [ ] Check both ADCs at J4 for offset, gain, noise and settling with and
  without digital switching.

## Voltage and connection rules

- Keep every A0/A1, D6-D13 and D16-D23 voltage between board ground and 3.3 V unless an
  independently reviewed protection/front-end circuit establishes a stricter
  safe interface.
- Never connect a 5 V logic output or 5 V analog source directly to these pins.
- Establish a valid common reference/ground before presenting a signal, and
  consider ground-offset and transient current rather than only nominal voltage.
- Power down or isolate the external system while changing wiring when
  practical. Verify pin identity and voltage with appropriate instruments
  before START.
- Do not assume a series resistor alone covers overvoltage, negative voltage,
  ESD, surge, or powered/unpowered backfeed cases. Protection must be designed
  for the actual system.
- D13 also drives the [Teensy 4.0 onboard LED](https://www.pjrc.com/store/teensy40.html).
  Account for that load when checking input levels.

The firmware's nominal ADC range metadata is 0-3.3 V and codes 0-4095 for the
accepted 12-bit build. It is metadata, not a precision reference guarantee or
permission to approach absolute maximum ratings.

## ADC source impedance and front end

At the shortest high-speed sample setting, each ADC presents a switched
sample-and-hold load. A source that is acceptable for slow static measurement
may not settle adequately at 1 MS/s. The current project has not qualified a
maximum source impedance or a customer-ready analog front end.

Use an external front end appropriate to the signal and measurement claim. It
may need:

- low source impedance or a stable buffer that can drive the ADC input load;
- current limiting and over/undervoltage protection;
- level shifting or attenuation that cannot exceed 0-3.3 V under faults;
- anti-alias filtering appropriate to the actual converter/front-end bandwidth;
- a defined return path, grounding, shielding, and noise plan; and
- separate characterization for offset, gain, linearity, noise, settling,
  channel mismatch, bandwidth, and temperature.

Driving both A0 and A1 adds two converter input loads. Do not simply bridge an
unknown high-impedance source to both pins and infer that the waveform is
unchanged. Buffering and per-channel isolation may be required.

## ADC phase and bandwidth semantics

The digital trigger plan schedules ADC0 first and ADC1 nominally four 8 MHz
ticks later:

```text
time:   0.0 us   0.5 us   1.0 us   1.5 us
        ADC0     ADC1     ADC0     ADC1
```

Each converter remains a 1 MS/s channel. `interleaved()` exposes a nominal
2 MS/s grid only when the user explicitly requests it. It does not:

- increase either converter's analog bandwidth;
- remove input/front-end bandwidth or settling limits;
- prove that A0 and A1 carry the same signal;
- measure the true analog aperture time of either converter; or
- correct offset, gain, frequency response, or timing mismatch.

The recorded completion diagnostic checks digital conversion-completion status
against the programmed schedule. It is not analog aperture evidence. A
meaningful combined waveform requires the external circuit to drive the same
signal to both inputs under a characterized front end and to account for
converter mismatch.

## Raw and calibrated values

`ADCBlock.adc0` and `.adc1` are the received raw codes and remain available.
Host calibration is opt-in, visibly marked, keyed to the exact hardware serial
and optional analog-front-end profile, and retains provenance. It estimates
voltage at the calibrated reference point using affine coefficients. It does not:

- widen the safe input range or protect hardware;
- turn an overstressed/clipped input into valid data;
- establish source settling, linearity, noise, or bandwidth;
- apply the recorded residual timing-skew field; or
- replace an electrical or metrology review.

See [[Calibration]] before creating or applying a record.

## GPIO semantics

The low GPIO byte covers D6-D13, with D6 in bit 0 and D13 in bit 7. The
optional high byte covers D16-D23. Sample `n` is timestamped at
`first_sample_ticks + n * gpio_period_ticks` in the 8 MHz START-relative
domain. At 1, 2, 4 and 8 MS/s the spacing is 8, 4, 2 and 1 ticks respectively.
The timestamp describes the internal acquisition
schedule. Current evidence does not quantify external pad threshold,
propagation delay, setup/hold margin, edge rate, ringing, or cable behavior.

Use 3.3 V-compatible logic only. Review output drive strength of the external
source, possible contention with other devices, pulls, power sequencing, and
signal integrity at the intended edge rate. The DAQ is an input in the current
physical capture path; it is not a level translator or protection device.

## Tested versus untested claims

Historical v1 physical tests on hardware serial 20512460 demonstrated:

- exact fixed INFO identity/capability metadata and Teensy 4.0 resource map;
- bounded CONFIGURE/START/STATUS/STOP and repeated lifecycle recovery;
- 12-bit pair layout and code-range validation at nominal 1 MS/s/converter;
- packed D6-D13 framing at nominal 4 MS/s;
- a common START-relative ADC/GPIO epoch and exact frame coverage;
- checksums, sequence/timestamp continuity, host parsing, and loss counters;
- a 60-second combined run with zero complete-frame/payload loss;
- exact loss accounting and valid resumption after deliberate host stalls; and
- CDC close/reopen, malformed-control recovery, and final IDLE cleanup.

The accepted ADC inputs were unstimulated and the GPIO fixture supplied no
declared external transition stimulus. The evidence therefore does **not**
establish:

- analog DC accuracy, calibration accuracy, ENOB, noise, distortion, or
  linearity;
- analog bandwidth, anti-alias performance, source-impedance tolerance, or a
  customer-ready front end;
- true ADC aperture time or cross-channel analog phase accuracy;
- externally stimulated GPIO mapping/threshold/edge timing; or
- safe operation with a particular third-party circuit, cable, fixture, or
  Windows host.

Exact results and limitations are in [[Phase-07-Dual-ADC]],
[[Phase-08-Combined-Acquisition]], and [[Phase-09-Loss-Recovery]]. Do not turn a
digital transport pass into an unstated analog or electrical claim.

## Pre-START checklist

- [ ] Confirm the board is Teensy 4.0 and the selected INFO hardware serial is
  the intended physical unit.
- [ ] Confirm A0/A1, D6-D13 and D16-D23 wiring against the fixed map above.
- [ ] Measure or otherwise establish that every input remains within 0-3.3 V,
  including startup, shutdown, transients, and fault cases; no 5 V inputs.
- [ ] Confirm a valid common ground/reference and no unintended contention or
  backfeed path.
- [ ] Review source impedance, buffering, protection, and filtering for the
  intended sample rate and measurement claim.
- [ ] Use raw data first; apply only an exact serial/profile calibration with
  recorded provenance.
- [ ] Run bounded capture with visible STATUS and strict loss checking before a
  longer unattended acquisition.
- [ ] STOP and reconcile firmware and host counters at the end.
