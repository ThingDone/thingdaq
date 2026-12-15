---
type: reference
title: API Reference
created: 2026-08-29
tags:
  - thingdaq
  - python
  - api
  - reference
related:
  - '[[protocol-v3-upgrade]]'
  - '[[protocol-v3]]'
  - '[[protocol-v3-migration]]'
  - '[[Quickstart]]'
  - '[[Python-API]]'
  - '[[Protocol-V1]]'
  - '[[Calibration]]'
  - '[[NumPy-Integration]]'
  - '[[Hardware-Safety]]'
  - '[[protocol-v3-python]]'
---

# Python API reference

> [!IMPORTANT]
> The supported 1.2.0 release uses [[protocol-v3]]: fixed 600 MHz CPU,
> 1 MHz ADC pairs and GPIO, 12-bit ADC PACK12, GPIO RLE_AUTO, and auxiliary
> DISABLED (8 inputs). Select INPUT for 16 GPIO inputs. Query metadata before
> configuring an exact advertised tuple while STOPPED. Exact-artifact physical
> qualification passed all 62 cells plus supplemental checks; see
> [[release-1.2.0]] and [[protocol-v3-hardware]]. Package publication is separate.
> Use block sample timestamps; `TimestampAligner` does not support these layouts.
> See [[protocol-v3-migration]] and [[protocol-v3-upgrade]].

This page describes the stable synchronous user surface. Import normal
operations and immutable models from `thingdone_daq`; use
`thingdone_daq.low_level` only for protocol tooling that intentionally owns raw
frames, parsers, readers, or byte transports.

Installed offline check: `python -m thingdone_daq.protocol_upgrade`. See the
CLI section below for metadata, stopped configuration/readback and capture.

## Entry points

```python
from thingdone_daq import ThingDAQ, discover, enumerate_candidates, select_device
```

| Entry point | Behavior |
| --- | --- |
| `enumerate_candidates()` | Metadata-only VID/PID filter; opens no ports |
| `discover(timeout=...)` | Bounded read-only INFO probe of plausible candidates |
| `select_device(devices, hardware_serial=...)` | Selects stable INFO/USB serial identity, never a cached port path |
| `ThingDAQ.open(...)` | Opens transport/device/port/discovered target or performs discovery; synchronizes stable INFO |
| `ThingDAQ.simulated(...)` | Opens the deterministic protocol peer through `InMemoryTransport` |

`ThingDAQ.open(hardware_serial=N)` is the recommended physical selection.
`expected_identity=ExpectedDeviceIdentity(...)` can additionally pin exact
firmware/build/board/MCU/protocol identity. `session_policy="adopt"` is the
default; use `"stop"` to drain to STOPPED (v3) or IDLE (legacy).

Both constructors return a typed context manager. `close()` normally attempts
STOP before deterministic shutdown. `close(stop=False)` deliberately preserves
device state and should be limited to tools that explicitly need it.

`ThingDAQ.open()` and discovery share bounded, read-only INFO negotiation:
v3 first, then historical v1, then v2-only release firmware. A fallback requires
an explicit, correlated `UNSUPPORTED_VERSION` response; timeouts, bad checksums
and malformed metadata never permit downgrade. Open requires two matching
identities before applying the session policy. The configured wire version
persists through STOP and subsequent operations. Reconnect by closing and
opening a fresh session, which rereads metadata and settings; no settings cache
is transferred. See [[protocol-v3-negotiation]] for bounds and compatibility tests.

## Identity and capabilities

V3 sessions return `V3Info`, with advertised metadata available through
`get_capabilities()` and active readback through `get_settings()`. Legacy
`daq.info()` returns `DeviceInfo`; the last synchronized value is also
`daq.device_info`. Key fields include:

- `hardware_serial`, `firmware_version`, `build_id`, `board_id`, `mcu_id`;
- `device_state`, applied stream/source/checksum, and protocol version;
- supported stream/source/checksum/profile/capability masks;
- 8 MHz timestamp frequency and fixed frame sizes;
- ADC rate, phase, resolution/range, A0/A1 route, initialization calibration,
  trigger, DMA, and resource metadata; and
- GPIO rate, D6-D13 bit order, ring/resource metadata, and diagnostic policy.

For v3, `get_capabilities()` returns the existing `V3Capabilities` model:
`defaults` is a `V3Settings` tuple, `cpu_profiles` contains `V3Clocks` records,
`rate_profiles` contains `V3Rate` records, and `configurations` contains every
selectable complete tuple. These types and `V3CpuProfile`, `V3RateProfile`,
`V3GpioPolicy`, and `V3AdcPolicy` are exported from `thingdone_daq`.
`capabilities.select_settings(...)` previews the same selection as `configure()`
without sending commands. Omitted v3 options use advertised defaults, including
streams and checksum, rather than the last active settings. An explicit rate
or rate profile must select one advertised rate record.

```python
from thingdone_daq import (
    DeviceCapabilityError, ThingDAQ, V3AdcPolicy, V3CpuProfile, V3GpioPolicy,
)

with ThingDAQ.simulated(protocol_version=3, strict=True) as daq:
    capabilities = daq.get_capabilities()
    selected = capabilities.select_settings(
        cpu_profile=V3CpuProfile.CPU_600MHZ,
        gpio_policy=V3GpioPolicy.RAW,
        adc_policy=V3AdcPolicy.RAW,
    )
    assert selected in capabilities.configurations
    applied = daq.configure(selected)
    assert daq.get_settings() == applied
    assert daq.info().clocks == applied.clocks
    try:
        daq.configure(
            cpu_profile=V3CpuProfile.CPU_450MHZ,
            gpio_policy=V3GpioPolicy.RAW,
            adc_policy=V3AdcPolicy.RAW,
        )
    except DeviceCapabilityError:
        assert daq.get_settings() == applied
    else:
        raise AssertionError("nonadvertised CPU profile accepted")
    assert daq.configure().settings == capabilities.defaults  # Compressed, 600 MHz
```

All selectors must match one advertised tuple, including disabled streams.
The normal firmware and ordinary v3 simulator advertise only fixed 600 MHz
tuples. The generic 450 MHz wire ID remains known, but is not device support.
Unsupported keyword selections raise `DeviceCapabilityError`
before CONFIGURE; no clock, rate, resolution, or encoding is silently replaced.
Alternatively, pass a complete advertised `V3Settings` object without keyword
overrides. CONFIGURE applies it atomically while stopped, then the API validates
the echo, GET_SETTINGS, advertised clock profile, and fresh INFO clock metadata.

`configuration` is the last validated active tuple; `get_settings()` rereads the
device and returns `V3AppliedSettings(settings, clocks)`. Neither replaces the
advertised `defaults`. GPIO policy `RLE_AUTO` permits each data frame to select
RAW or RLE; `V3Encoding` describes actual frame encoding, not a CONFIGURE policy.
Legacy keyword usage and defaults are preserved; clock/encoding selectors require
v3. Legacy metadata remains available through `info().capabilities`, with active
state through `status()`. Expert v3 frame/command codecs are also exported from
`thingdone_daq.low_level` alongside the existing v1/v2 tools.

`info.capabilities` returns `DeviceCapabilities` with:

```python
caps.supports_source(source)
caps.supports_checksum(algorithm)
caps.supports_configuration(configuration)
caps.supports(capability_bit)
caps.supported_checksum_algorithms
```

Models reject reserved bits, inconsistent masks, wrong fixed protocol values,
and incompatible applied configurations at decode time.

## Configure, start, and stop

Convenience configuration:

```python
applied = daq.configure(
    adc=True,
    gpio=True,
    source=Source.HARDWARE,
    checksum_algorithm=ChecksumAlgorithm.ADLER32,
    adc_pair_rate_hz=1_000_000,
    gpio_sample_rate_hz=1_000_000,
    adc_resolution_bits=12,
)
```

For historical v1 regression only, pass an explicit legacy wire model:

```python
request = DAQConfiguration(
    stream_mask=StreamMask.ADC | StreamMask.GPIO,
    source=Source.SYNTHETIC,
    data_checksum_algorithm=ChecksumAlgorithm.CRC32C,
)
applied = daq.configure(
    request,
    adc_pair_rate_hz=1_000_000,
    gpio_sample_rate_hz=4_000_000,
    adc_resolution_bits=12,
)
```

For legacy v1/v2, the three numeric keywords are exact INFO preconditions, not
CONFIGURE body fields. A requirement for a disabled stream is invalid. Unsupported
stream/source/profile/checksum/rate/resolution selections raise
`DeviceCapabilityError` before CONFIGURE is written. The returned
`DAQConfiguration` is the exact device echo. A changed echo raises
`UnexpectedMessageError` while retaining the observed state for cleanup.

For legacy v1/v2, `daq.start()` requires CONFIGURED, verifies the echoed applied
configuration, activates a new nonzero run ID, and returns it. `daq.stop()` is
idempotent in IDLE/CONFIGURED/RUNNING and returns `DeviceState.IDLE`. `daq.configuration`,
`daq.state`, and `daq.run_id` expose the facade's latest authoritative state.

V3 configures and starts from STOPPED. `stop()` waits for the bounded drain to
finish, returns `V3DeviceState.STOPPED`, and preserves the applied settings for
restart. Numeric v3 selectors select an advertised complete configuration tuple.
This complete offline example exercises defaults, decoded blocks, readback and
restart through the public API:

```python
from thingdone_daq import ADCBlock, GPIOBlock, ThingDAQ, V3DeviceState

with ThingDAQ.simulated(protocol_version=3, strict=True) as daq:
    capabilities = daq.get_capabilities()
    applied = daq.configure()
    assert applied.settings == capabilities.defaults
    assert daq.get_settings() == applied
    run_id = daq.start()
    blocks = list(daq.blocks(4))
    assert all(isinstance(block, (ADCBlock, GPIOBlock)) for block in blocks)
    assert all(block.run_id == run_id for block in blocks)
    for block in blocks:
        print(block.encoding.name, block.item_count, block.decoded_bytes, block.wire_bytes)
        if isinstance(block, ADCBlock):
            assert block.pair_ticks(0)[1] - block.pair_ticks(0)[0] == 4
        else:
            assert block.sample_ticks(1) - block.sample_ticks(0) == 8
    daq.validate_stream_health()
    assert daq.stop() == V3DeviceState.STOPPED
    assert daq.get_settings() == applied
    assert daq.start() != run_id
    first = daq.read_block()
    assert first.first_sample_ticks == 0
    assert daq.stop() == V3DeviceState.STOPPED
```

The simulator's clocks and timestamps are deterministic metadata, not measured
physical timing. See [[protocol-v3-python]] for the validated compatibility
matrix, exact commands and current limitations.

`configure_control_only()` exists for older zero-stream Phase 03 firmware; it
is not a way to request disabled acquisition from production firmware.

## Stream iteration

```python
item = daq.read_block(timeout=0.5)
for item in daq.blocks(count=10, timeout=0.5):
    ...
```

`blocks(count=N)` counts only `ADCBlock`/`GPIOBlock`; any loss reports are
additional yielded items. With `strict=False`, `StreamItem` is:

```text
ADCBlock | GPIOBlock | StreamGap | HostQueueLoss | StreamAnomaly
```

With `strict=True`, unexpected gap/queue-loss/anomaly/health evidence raises a
typed exception instead of becoming an ordinary item.

## ADCBlock

Important properties and methods:

| Member | Meaning |
| --- | --- |
| `run_id`, `sequence`, `first_sample_ticks`, `flags` | Wire identity and continuity |
| `item_count` | Logical converter-pair count; v3 permits short frames |
| `adc0`, `adc1` | Lazy unchanged raw-code views for A0/A1 |
| `pair(i)` / `pairs()` | One or all `(ADC0, ADC1)` pairs |
| `pair_ticks(i)` / `pair_seconds(i)` | Nominal ADC0/ADC1 times |
| `interleaved()` | ADC0 then ADC1 `AdcSample` iterator with identity/ticks |
| `resolution_bits`, `code_range`, `source` | Applied data interpretation |
| `calibration`, `trigger`, `acquisition` | Firmware evidence attached to the block |
| `calibrated_channels(record, ...)` | Explicit lazy voltage channel views |
| `calibrated_interleaved(record, ...)` | Explicit timestamped voltage samples |
| `as_numpy()` | Lazy optional NumPy integration |

For pair `i`, ADC0 is at `t0 + 8i` ticks and ADC1 at `t0 + 8i + 4` ticks.
`AdcSample` includes `pair_index`, `converter`, `pin`, `code`, and
`timestamp_ticks`. Interleaving does not increase analog bandwidth; see
[[Hardware-Safety]].

## GPIOBlock

Important properties and methods:

| Member | Meaning |
| --- | --- |
| `run_id`, `sequence`, `first_sample_ticks`, `flags` | Wire identity and continuity |
| `item_count` | Logical simultaneous-sample count; independent of compression |
| `samples` / `payload_view` | Read-only packed-byte view |
| `sample(i)` | One packed primary byte or primary+auxiliary 16-bit word |
| `sample_ticks(i)` / `sample_seconds(i)` | Nominal time at `t0 + i * sample_period_ticks` |
| `channel(pin)` | Lazy Boolean view for one enabled pin |
| `as_numpy()` | Optional zero-copy packed array and selected-channel operations |

The bit map is fixed: D6 through D13 occupy bits 0 through 7. There is no eager
eight-channel expansion. With auxiliary INPUT enabled, D16-D23 occupy bits 8-15.
V3 GPIO uses an 8-tick period; ADC pairs retain an 8-tick period and 4-tick ADC1
phase. Tick zero is the START epoch, independent of payload compression.

Both block types expose `encoding` (actual `V3Encoding`), `decoded_bytes`,
`encoded_sample_bytes` (excluding the v3 prefix), and `wire_bytes` (complete
header/prefix/samples/checksum). `payload` and optional NumPy views always use
immutable decoded storage. RLE_AUTO permits interleaved RAW and RLE frames;
ADC PACK12 requires PACK12 frames. V3 supports Adler-32; v1/v2 retain all their
supported data checksums. Unexpected versions or policies terminate the reader.

`daq.reader_counters` exposes per-stream `adc_*_received` / `gpio_*_received`
totals for `frames`, `items`, `decoded_bytes`, and `wire_bytes`. These count
validated received data, including subsequent queue, boundary, and stale-run
discards. Subtract snapshots and divide wire bytes by elapsed seconds for data
bandwidth; `bytes_read` also includes control traffic and rejected bytes. STOP
tails remain decoded/accounted and discarded; a new START resets the sample
epoch. Reader counters are lifetime totals.

The current `TimestampAligner` still rejects the equal-rate profile, including
v3. ADC/GPIO sequence numbers do not identify matching time coverage; consume
blocks using their per-sample timestamps.

## Calibration

Stable public names include:

- `CalibrationRecord`, `CalibrationDatabase`, `CalibrationStore`, and
  `CalibrationKey`;
- `ConverterCalibration`;
- `estimate_offset_gain()`, `apply_correction()`, and `apply_corrections()`;
- `save_calibration(path, record)` and
  `load_calibration(path, serial, profile, ...)`; and
- `calibrated_channels()` / `calibrated_interleaved()`.

There is no default calibration path. Records are immutable, schema-versioned,
atomically written to an explicit path, and matched against serial, optional
case-sensitive profile, resolution, complete code range, and nominal input
range before use. Calibrated results retain source blocks, raw codes,
provenance, and a visible `calibrated=True` marker. Residual timing skew is
recorded but not applied. See [[Calibration]].

## Timestamp alignment

`TimestampAligner(max_pending_intervals=N)` accepts `ADCBlock`, `GPIOBlock`, or
`StreamGap` through `push()`. It returns zero or more:

```text
AlignedInterval | AlignmentLoss | StreamGap
```

`flush()` marks unresolved sides at an explicit wall-clock/STOP boundary;
`finish()` marks end-of-input and rejects later pushes. `AlignedInterval`
retains both blocks, run/source, first/end ticks, present/missing streams, and
nominal seconds. `align_by_timestamp(iterable, ...)` is the finite iterable
convenience form.

## STATUS, loss, and reconciliation

For v1/v2, `daq.status()` returns the full immutable firmware `Status`. Its nested
`counters`/ADC evidence expose per-source acquisition, framing, transmission,
drop, queue, parser, transport, lifecycle, and diagnostic values.

`daq.loss_counters(refresh=True)` returns `LossCounters` containing independent:

- `firmware: FirmwareLossEvidence`;
- `host: HostCounters`;
- observed stream-gap, host-queue-loss, and anomaly counts; and
- protocol telemetry disagreement evidence.

`daq.validate_stream_health(status=None)` returns a healthy STATUS or raises
`UnexpectedStreamValidationError`. `reconcile_run_counters(status, run_id=...)`
returns a detailed `RunCounterReconciliation` with conservation equations and
fault snapshot. Applications should inspect both live events and cumulative
counters.

V3 returns `V3Status`, with produced/dropped frame and logical-item counts plus
pending drain frames. `reconcile_run_counters()` and `snapshot_firmware_faults()`
accept it directly and use its run ID; `stats_generation` is `None` because v3
has no such field. Reconciliation checks dropped counts against produced counts
and pending frames against undropped production. It cannot prove transmission
or DMA conservation from telemetry v3 does not advertise, and never infers wire
bytes from logical items. `loss_counters(refresh=False)` retains the latest v3
status evidence until the next START; a fresh START clears that cache.

`run_synthetic_soak()` also accepts v3 sessions, preserving the selected clock,
width, and encoding policies while selecting synthetic input and requested
streams. `StreamRateMetrics.item_count` and `decoded_bytes` sum validated block
contents; `payload_bytes` includes the v3 encoding prefix, and `framed_bytes`
counts full wire frames. Final v3 reconciliation compares drained, undropped
production against received frames and host discards. Unadvertised firmware
emitted-frame/parser/transport counters in the result are `None`.

## Exceptions

| Category | Principal public exception |
| --- | --- |
| Closed/illegal lifecycle | `DAQClosedError`, `DAQStateError` |
| Unsupported request | `DeviceCapabilityError` |
| Typed firmware rejection | `DeviceCommandError` |
| Bounded command/block wait | `CommandTimeoutError`, `BlockTimeoutError` |
| Identity/synchronization | `DeviceIdentityMismatchError`, `DeviceSynchronizationError` |
| Discovery selection | `DeviceNotFoundError`, `MultipleDevicesFoundError` |
| Disconnect/protocol | `DeviceDisconnectedError`, `ReaderProtocolError`, `ProtocolError` |
| Loss/anomaly/health | `UnexpectedStreamGapError`, `UnexpectedHostQueueLossError`, `UnexpectedStreamAnomalyError`, `UnexpectedStreamValidationError` |
| Calibration | `CalibrationFormatError`, `CalibrationMismatchError` |
| Cleanup | `DAQShutdownError` |

Transport-specific open, busy, timeout, and disconnect errors are also public.
Command timeouts and terminal reader failures carry `RecoveryEvidence` when
available.

## CLI and examples

The `thingdone-daq` console script provides metadata-only `list`, INFO (`info` or
`probe`), STATUS, reconciliation, configure/start/stop/reset, and bounded
monitor/capture commands. `--json` emits one machine-readable document.
Capture can select raw or explicitly calibrated ADC previews, selected GPIO
channels, strict loss policy, and simulator mode. SIGINT/SIGTERM are converted
into cleanup-aware interruption so STOP is attempted before exit 130.

All repository examples run against the simulator by default; the physical
path requires `--real`. See [[Quickstart]] for the exact commands and hardware
requirements.

The v3 `probe`/`info` result includes `info`, `capabilities` (clock profiles,
rate profiles, exact `configurations` tuples and bounds), `defaults`,
`active_settings` (settings plus actual clocks), and `state`. Human output uses
field paths such as `defaults.adc_policy` and
`active_settings.clocks.cpu_clock_hz`; JSON preserves the typed model structure
with enum names. Legacy JSON retains `info` and adds capabilities and active
configuration; `defaults` is `null` because legacy INFO has no defaults table.
Legacy human INFO output retains its existing field names.

Use `thingdone-daq probe --carrier` or `thingdone-daq probe --carrier --json`
to add one read-only observation on v3. Try it offline with
`thingdone-daq probe --simulate --simulator-version 3 --carrier --json`.

On Serial and vendor USB, call `daq.get_carrier()` while stopped **before
START** if you want to read it during capture. Opening and starting send no
carrier queries. Support belongs to that connection across runs. Reconnect
clears it, so a separate CLI probe cannot authorize reads in a Python session.

- A valid `V3Carrier` enables fresh live reads, even when `path` is
  `UNAVAILABLE`. Only support is remembered. The fault latch can change.
- v1 and v2 return `None` locally. On v3, only a matching generic
  `UNKNOWN_FRAME_KIND` for `GET_CARRIER` establishes lack of support
  (v1.3.0). The result is `None` (JSON `"carrier": null`), and subsequent
  live reads return it without transmitting. Typed rejections still raise
  `DeviceCommandError`. Timeouts and malformed replies remain errors.
- With unknown support, a first read while running or draining raises
  `ThingDAQError` locally. Stop and read before the next START. An unsupported
  command on the acquisition channel increments v1.3.0's parser error count.
- Independent composite CDC can query during vendor capture without
  preflight. Its parser and support information are separate from the owner’s.

`carrier.mode` is the build policy (AUTO, STRICT or BARE). `carrier.path`
reports the selected input path, and `carrier.probe` records the boot
observation. A MATCH cannot identify a board or qualify its electrical behavior.
A non-NONE `carrier.fault` records the first OE, DIR or combined mismatch.
Check D4/D5 wiring and reset the board to clear the buffered GPIO lockout.
STOP and reconnect preserve the latch. See [[protocol-v3]] for valid combinations.

Configure and capture accept `--cpu-profile`, `--rate-profile`,
`--adc-pair-rate-hz`, `--gpio-sample-rate-hz`, `--adc-resolution-bits`,
`--gpio-policy`, and `--adc-policy`. Selector names are lowercase enum names
from probe output. The API checks membership in the advertised exact tuples;
unsupported combinations exit with code 7 before CONFIGURE. Omitting flags
uses v3 advertised defaults, including source, streams, checksum and auxiliary
bank mode. Legacy omissions retain the existing defaults and source selection;
clock/encoding selectors require v3.

V3 configure output reports the verified `settings` and `clocks` under
`applied_configuration`, after CONFIGURE echo, GET_SETTINGS and INFO agree.
Capture reports that same structure as `configuration`; sample previews report
each frame's actual `encoding`. Payload byte counters measure decoded bytes,
while `adc_wire_bytes`/`gpio_wire_bytes` and their rates include encoded frames.
V3 STATUS exposes packet READY/transmit high-water values when their validity
bits are set; unsupported measurements are `null` in JSON (`None` in Python). V3 ends in `STOPPED`; legacy ends in `IDLE`.

Executable installed-package commands (physical commands require a safely
connected device; substitute its hardware serial):

```bash
.venv/bin/python -m thingdone_daq.cli probe --simulate --simulator-version 3 --json
.venv/bin/python -m thingdone_daq.cli configure --simulate --simulator-version 3
.venv/bin/python -m thingdone_daq.cli configure --simulate --simulator-version 3 --cpu-profile cpu_600mhz --gpio-policy raw --adc-policy raw --json
.venv/bin/python -m thingdone_daq.cli capture --simulate --simulator-version 3 --duration 0.1 --aux-bank-mode input --gpio-channel D16 --json
.venv/bin/python -m thingdone_daq.cli configure --simulate --simulator-version 2 --json
python -m thingdone_daq.protocol_upgrade
thingdone-daq probe --hardware-serial 20512460 --json
thingdone-daq configure --hardware-serial 20512460 --json
thingdone-daq capture --hardware-serial 20512460 --duration 10 --strict-loss
```

`--simulator-version` chooses the simulated peer, not a forced host wire
version. All peers pass through automatic INFO negotiation. The omitted
simulator version remains the historical v1/v2 persona; version 2 selects a
v2-only release persona with 1 MHz ADC / 1 MHz GPIO defaults, while version 3
advertises the compressed defaults. The same personas are available through
`ThingDAQ.simulated(protocol_version=1|2|3)`.
The installed `thingdone_daq.protocol_upgrade` demo verifies automatic selection and exact legacy capture
for v1/v2 alongside the three v3 compressed/RAW captures. Simulator clocks are
metadata only; these checks make no physical throughput claim.

## Legacy v2 diagnostic availability

Release 1.1.0 disables the legacy 4 MHz `gpio_capture_diagnostic()` command;
its capability bit is clear. `gpio_clock_diagnostic()` accepts only 1 MHz.

`ThingDAQ.get_temperature()` returns `TemperatureReading(status,
millidegrees_c)`, with a `celsius` property. It works in IDLE, CONFIGURED and
RUNNING on firmware 1.1.0, does not change acquisition, and returns `None`
for a non-valid sensor reading. `TemperatureStatus` is exported from `thingdone_daq`.
See [[Protocol-V2]] for wire details and the fixed-rate release policy.

`ThingDAQ.get_runtime_health()` returns an immutable `RuntimeHealth` with
`stack_available`, `watchdog_enabled`, `stack_total_bytes`,
`stack_min_free_bytes`, `stack_max_used_bytes`, `reset_cause` and
`watchdog_timeout_ms`. It requires the firmware hardening build and works during
acquisition. The watermark persists until reboot; RESET_STATS does not clear it.
Use the acquisition's existing `ThingDAQ` instance to query it. See
[[Firmware-Runtime-Hardening]] for measurement limits and long-test guidance.

These commands are not v3 commands. V3 STATUS exposes only its validity-marked
diagnostics; temperature/runtime-health commands and full DMA-conservation
evidence are unavailable. SDK/CLI reconciliation checks the advertised subset.
