"""Collect bounded v3 snapshots, with a separate owned-worker STOP handoff."""

import hashlib
import os
import platform
import struct
import time
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, replace
from operator import ne
from pathlib import Path

from thingdone_daq import ADCBlock, GPIOBlock, ThingDAQ, discovery, soak
from thingdone_daq._generated import protocol_v2_constants as v2
from thingdone_daq._generated import protocol_v3_constants as v3
from thingdone_daq.client import BlockTimeoutError
from thingdone_daq.identity import ExpectedDeviceIdentity
from thingdone_daq.models import HostQueueLoss
from thingdone_daq.models_v3 import V3Rate, V3Settings
from thingdone_daq.protocol_v2 import TemperatureReading
from thingdone_daq.reader import (
    DeviceDisconnectedError,
    QueueWaitTimeoutError,
    RequestTimeoutError,
)
from thingdone_daq.simulator_v3 import SimulatedV3Device
from thingdone_daq.synthetic import SyntheticPatternError, validate_synthetic_block
from thingdone_daq.transport import TransportDisconnectedError
from thingdone_daq.usb_bulk import UsbBulkTransport

from firmware.tests.rig_composite_preflight import linux_usb_node
from firmware.tools.composite_usb_capture import SeededDevice
from firmware.tools.composite_usb_recovery import (
    check_reopen,
    interrupt_owner,
    pressure,
)
from firmware.tools.composite_usb_transport import (
    BATCHED,
    SimulatedBulkTransport,
    host_transport,
)
from firmware.tools.composite_usb_workloads import (
    PIN_WORKLOADS,
    RECOVERY,
    CapacityDevice,
    check_capacity_block,
    vendor_speed,
)
from firmware.tools.protocol_v3_qualification import (
    TEMPERATURE_MAX_ATTEMPTS,
    TEMPERATURE_READY_SECONDS,
    THERMAL_LIMIT_C,
    legacy_stop_tail,
    temperature_retry_ns,
    valid_counter,
)
from firmware.tools.release140_replay import FULL


def throttled_periods():
    try:
        lines = Path("/sys/fs/cgroup/cpu.stat").read_text().splitlines()
        return int(dict(line.split() for line in lines)["nr_throttled"])
    except (OSError, KeyError, ValueError):
        return None


def host_load():
    return list(os.getloadavg()) if hasattr(os, "getloadavg") else None


def legacy_observation(daq, kind, raw, *, timeout=1, trace=None):
    # The standard v3 facade shares its reader with the v2 diagnostic commands.
    try:
        response = daq._reader.request(kind, protocol_version=2, timeout=timeout)
    except RequestTimeoutError as exc:
        if trace is not None:
            trace.update(request_id=exc.request_id, error="timeout")
        raw.setdefault("diagnostics_unavailable", []).append(str(exc))
        return None
    if trace is not None:
        trace["request_id"] = response.request_id
    if not response.ok:
        if trace is not None:
            trace["error"] = response.kind.name
        raw.setdefault("diagnostics_unavailable", []).append(
            f"{kind.name}: {response.error_code}"
        )
        return None
    return response.value


def _diagnostic_point(daq):
    reader = daq.reader_counters
    return {
        "time_ns": time.monotonic_ns(),
        "responses_matched": reader.responses_matched,
        "bytes_read": reader.bytes_read,
    }


def _temperature(daq, raw, probe, consume):
    """Only retry an explicit, value-less NOT_READY within this checkpoint."""
    phase = probe["phase"]
    attempts = probe["attempts"]
    deadline = time.monotonic_ns() + TEMPERATURE_READY_SECONDS * 10**9
    sample = None
    for i in range(TEMPERATURE_MAX_ATTEMPTS):
        issue = time.monotonic_ns()
        if issue >= deadline:
            break
        attempt = {"issue_ns": issue}
        attempts.append(attempt)
        reading = legacy_observation(
            daq,
            v2.FrameKind.GET_TEMPERATURE_REQUEST,
            raw,
            timeout=(deadline - issue) / 1e9,
            trace=attempt,
        )
        ack = attempt["ack_ns"] = time.monotonic_ns()
        if reading is None:
            # Refusal or timeout. Preserve the missing sample and its reason.
            return None
        if not isinstance(reading, TemperatureReading) or not isinstance(
            reading.status, v2.TemperatureStatus
        ):
            raise TypeError(f"malformed {phase} temperature")
        value = reading.millidegrees_c
        if value is not None and (
            type(value) is not int or not -40000 <= value <= 150000
        ):
            raise ValueError(f"malformed {phase} temperature value")
        attempt.update(status=reading.status.name, celsius=reading.celsius)
        if ack >= deadline:
            sample = None  # A late reply belongs in the trace only.
            break
        sample = {
            "phase": phase,
            "status": reading.status.name,
            "celsius": reading.celsius,
        }
        if (
            reading.status is v2.TemperatureStatus.VALID
            and value is not None
            and value < THERMAL_LIMIT_C * 1000
        ):
            return sample
        if reading.status is not v2.TemperatureStatus.NOT_READY or value is not None:
            raw["errors"].append(f"invalid or unsafe {phase} temperature")
            return sample
        if i + 1 == TEMPERATURE_MAX_ATTEMPTS:
            break
        retry_at = min(deadline, ack + temperature_retry_ns(i))
        while (remaining := retry_at - time.monotonic_ns()) > 0:
            if phase != "running":
                time.sleep(remaining / 1e9)
                break
            # The measurement has ended, but delivery through STOP still
            # matters. A 37 ms sleep can overflow the 64-block queue.
            try:
                item = daq.read_block(timeout=remaining / 1e9)
            except BlockTimeoutError:
                break
            consume((item,))
    raw["errors"].append(f"{phase} temperature readiness budget exhausted")
    return sample


def read_stop_tail(daq, raw):
    status = legacy_observation(daq, v2.FrameKind.GET_STATUS_REQUEST, raw)
    if status is not None:
        raw["stop_tail_items"] = {
            "gpio": status.gpio_stop_samples_discarded,
            "adc": status.adc_stop_pairs_discarded,
        }
        raw["stop_counters"] = {
            name: getattr(status, name, None)
            for name in (
                "packet_owned_depth",
                "gpio_raw_ring_overruns",
                "gpio_raw_samples_lost",
                "gpio_packer_samples_dropped",
                "gpio_stop_errors",
                "gpio_samples_captured",
                "gpio_samples_delivered",
                "gpio_samples_transmitted",
                "gpio_items_generated",
                "gpio_items_dropped",
                "gpio_raw_drop_samples_projected",
                "gpio_packer_drop_samples_projected",
                "adc_raw_ring_overruns",
                "adc_raw_pairs_lost",
                "adc_stop_errors",
                "adc_pairs_captured",
                "adc_pairs_delivered",
                "adc_pairs_transmitted",
                "adc_items_generated",
                "adc_items_dropped",
                "adc_raw_drop_pairs_projected",
                "adc_incomplete_buffers",
                "adc_incomplete_conversions",
                "adc_completion_mismatches",
                "adc_overwritten_conversions",
            )
        }
        if status.packet_owned_depth:
            raw["errors"].append("post-STOP packet pool still owns frames")


def _stop_counts(raw, stream):
    produced = (raw.get("final_status") or {}).get(f"{stream}_items_produced")
    tail = (raw.get("stop_tail_items") or {}).get(stream)
    packed = 0
    if stream == "gpio":
        packed = (raw.get("stop_counters") or {}).get("gpio_packer_samples_dropped")
    return produced, tail, packed


def _capture_count_error(stop, stream, produced, tail, packed):
    """A hardware STOP must account for every capture, even on a frame boundary."""
    for key, value in (
        (f"{stream}_items_produced", produced),
        (f"stop_tail_items.{stream}", tail),
        ("gpio_packer_samples_dropped", packed),
    ):
        if not valid_counter(value) or value >= 1 << 64:
            return f"missing or invalid {key}"
    key = "adc_pairs_captured" if stream == "adc" else "gpio_samples_captured"
    if not valid_counter(stop.get(key)) or stop[key] != produced + packed + tail:
        return key
    return None


def shared_clock_error(settings, raw):
    """Check physical ADC + GPIO counts on PIT0. FlexIO GPIO4 has its own clock.

    Only experimental Composite pages admit combined v3 captures with k > 1.
    armTimersAndObserve primes PIT1 on edge zero there, giving ceil(GPIO/k)
    pairs. Unprimed PIT1 first fires on edge k-1, giving floor(GPIO/k).
    At k=1 these coincide. stopCombinedPaths calls trigger stop() to halt
    PIT0 and drain conversions before either DMA path is stopped.
    """
    if (
        settings.source != v3.Source.HARDWARE
        or settings.stream_mask != (v3.StreamMask.ADC | v3.StreamMask.GPIO)
        or (
            settings.gpio_width_bits == 4
            and raw.get("gpio_capture_id") == v3.BACKEND_FLEXIO2
        )
    ):
        return None
    counters = raw.get("stop_counters") or {}
    for key in ("adc_pairs_captured", "gpio_samples_captured"):
        value = counters.get(key)
        if not valid_counter(value) or not 0 < value < 1 << 64:
            return f"shared-clock STOP missing or invalid {key}"

    k, remainder = divmod(settings.gpio_sample_rate_hz, settings.adc_pair_rate_hz)
    if not k or remainder:
        return "shared-clock STOP invalid GPIO/ADC rate ratio"
    primed = settings.to_bytes() in v3.EXPERIMENTAL_CONFIGURATIONS
    low, high = (0, k - 1) if primed else (1 - k, 0)
    residual = k * counters["adc_pairs_captured"] - counters["gpio_samples_captured"]
    if not low <= residual <= high:
        return f"shared-clock STOP k={k} r={residual} outside [{low}, {high}]"
    for stream in ("adc", "gpio"):
        if error := _capture_count_error(counters, stream, *_stop_counts(raw, stream)):
            return f"shared-clock STOP production mismatch: {error}"
    return None


def stop_tail_errors(settings, raw, stream):
    """Account only for unframed hardware samples at the STOP boundary.

    Combined STOP halts the common trigger before either DMA channel.
    Standalone dual-bank GPIO stops PIT before snapshotting both channels.
    Single-bank GPIO8 waits for DMA completion, which can still leave a
    partial wire frame at 1 MHz. Neither tail has a v3 sequence slot.
    """
    stop = raw.get("stop_counters") or {}
    produced, tail, packed = _stop_counts(raw, stream)
    adc = stream == "adc"
    lost = stop.get("adc_raw_pairs_lost" if adc else "gpio_raw_samples_lost")
    if not all(valid_counter(n) for n in (tail, lost, packed)) or lost != tail:
        return [f"{stream} unexplained raw loss"]
    if not tail and not packed:
        return []
    combined = settings.stream_mask == (v3.StreamMask.ADC | v3.StreamMask.GPIO)
    dual_bank = (
        not adc
        and settings.stream_mask == v3.StreamMask.GPIO
        and settings.gpio_width_bits == 16
    )
    if (
        settings.source != v3.Source.HARDWARE
        or settings.gpio_width_bits == 4
        or (tail and not (combined or dual_bank))
    ):
        return [f"{stream} unexpected STOP tail"]

    if not valid_counter(produced) or not produced:
        return [f"{stream} missing STOP production"]
    unit = "pairs" if adc else "samples"
    expected = {
        f"{stream}_items_generated": produced,
        f"{stream}_items_dropped": tail + packed,
        f"{stream}_{unit}_delivered": produced + packed,
        f"{stream}_{unit}_transmitted": produced,
        f"{stream}_raw_drop_{unit}_projected": 0,
        f"{stream}_raw_ring_overruns": 0,
        f"{stream}_stop_errors": 0,
    }
    if adc:
        expected["adc_overwritten_conversions"] = 0
        _, errors = legacy_stop_tail(
            dict(stop, adc_stop_pairs_discarded=tail), "adc", FULL // 4
        )
    else:
        expected["gpio_packer_drop_samples_projected"] = 0
        capacity = FULL if settings.gpio_width_bits == 8 else FULL // 2
        block = (
            v2.GPIO_SAMPLES_PER_FRAME
            if settings.gpio_width_bits == 8 and settings.gpio_sample_rate_hz == 1000000
            else capacity
        )
        errors = []
        if (
            tail >= block
            or packed >= capacity
            or produced % capacity
            or (produced + packed) % block
        ):
            errors.append("GPIO STOP block or partial frame mismatch")
    if error := _capture_count_error(stop, stream, produced, tail, packed):
        errors.append(error)
    return errors + [
        key
        for key, n in expected.items()
        if not valid_counter(stop.get(key)) or stop[key] != n
    ]


@contextmanager
def _defer_stop_boundary(reader):
    """Keep only this worker's bounded reader queue live through DRAINING.

    The stock reader clears it inside STOP_RESPONSE dispatch. Defer that one
    boundary under the same lock, leaving decoding, checksums, active run,
    queue limits, loss reports and the SDK's STOP deadline intact.
    """
    with reader._condition:
        if "_deactivate_stream_locked" in vars(reader):
            raise RuntimeError("reader already has a STOP override")
        reader._deactivate_stream_locked = lambda: None
    try:
        yield
    finally:
        with reader._condition:
            del reader._deactivate_stream_locked
            reader._deactivate_stream_locked()


def _queued_items(reader, snapshot):
    # Single consumer. Count reports too, so a duplicate or gap cannot make
    # us wait for a replacement block or chase continuous production.
    for _ in range(snapshot.queued_loss_reports + snapshot.queued_blocks):
        yield reader.get_stream_item()


def _stop_items(reader, final, baseline=None):
    """Drain the bounded queues, then allow one second total for in-flight data."""
    snapshot = reader.counters
    yield from _queued_items(reader, snapshot)
    # Arrivals only bound how many more transfers to wait for. Only consume()
    # credits foreground deliveries. Any shortfall fails final reconciliation.
    due = sum(
        max(
            0,
            getattr(final, f"{s}_frames_produced")
            - getattr(final, f"{s}_frames_dropped")
            - getattr(snapshot, f"{s}_frames_received")
            + getattr(baseline, f"{s}_frames_received", 0),
        )
        for s in ("gpio", "adc")
    )
    deadline = time.perf_counter() + 1.0
    for _ in range(min(due, 64)):
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            break
        try:
            yield reader.get_stream_item(timeout=remaining)
        except QueueWaitTimeoutError:
            break


def _leg_reader(reader, baseline):
    """Keep lifetime loss and queue state. Scope stream totals to this START."""
    if baseline is None:
        return reader
    return replace(
        reader,
        **{
            key: value - getattr(baseline, key)
            for key, value in asdict(reader).items()
            if key.startswith(("adc_", "gpio_")) and key.endswith("_received")
        },
    )


def capture_native(req, raw, *, transition=None, peer=None):
    simulated = req["simulate"]
    owned = req.get("owned_recovery", False)
    workload = req["case"].get("workload")
    if owned:
        raw["stop_delivery"] = "owned-deferred-stop-v1"
    serial = req["hardware_serial"]
    usb = req["transport"] == "usb"
    kwargs = req["controls"]["native"].copy()
    settings = V3Settings.from_bytes(bytes.fromhex(req["case"]["v3_settings_hex"]))
    synthetic = owned and settings.source == v3.Source.SYNTHETIC
    if simulated and workload in RECOVERY[1:]:
        raw["unavailable"] = (
            "shared device lease and bus reset require a physical worker"
        )
        return
    link = None
    packed = settings.gpio_width_bits == 4
    high = packed or settings.rate_profile in (6, 7)
    if high and not usb:
        raise ValueError("GPIO qualification requires vendor USB")
    if simulated:
        modes = {
            "experimental_rates": high or "sweep" in req["case"],
            "gpio4_packed": packed,
            "flexio4": packed
            and req.get("capture", {}).get("clock", {}).get("gpio_capture_id", 5) == 5,
            "gpio8_index": high,
            "gpio8_rle": high,
            "gpio12_rle": high,
        }
        if peer is not None:
            device = peer
        elif workload == "capacity":
            device = CapacityDevice()
        elif workload in RECOVERY or synthetic:
            device = SimulatedV3Device(**modes)
        else:
            device = SeededDevice(req["case"]["fixture_seed"], **modes)
        link = SimulatedBulkTransport(
            device,
            policy=BATCHED,
            queue_capacity=65536,
        )
    else:
        kwargs.update(
            transport=req["transport"],
            hardware_serial=serial,
            expected_identity=ExpectedDeviceIdentity(
                hardware_serial=int(serial), build_id=req["build"]["build_id"]
            ),
        )
        if usb:
            kwargs.update(
                usb_in_transfers=req["controls"]["vendor"]["in_transfers"],
                usb_transfer_bytes=req["controls"]["vendor"]["transfer_bytes"],
            )
        ports = [
            p
            for p in discovery.enumerate_candidates(composite_cdc=usb)
            if p.serial_number == serial
        ]
        if len(ports) == 1:
            port = ports[0]
            raw["vid_pid"] = [port.vid, port.pid]
            if platform.system() == "Linux":
                try:
                    raw["usb"] = linux_usb_node(port, binding=usb)
                except OSError as exc:
                    raw["usb_unavailable"] = str(exc)
    if workload in RECOVERY:
        record = raw["recovery"] = {}
        if not simulated:
            # Select speed before interrupting a running board.
            speed = raw.get("usb", {}).get("negotiated_mbps")
            if speed is None and usb:
                speed = vendor_speed(serial)
            if speed != req["case"]["required_mbps"]:
                raw["unavailable"] = (
                    f"required USB path unavailable (observed {speed} Mb/s)"
                )
                return
        if workload == "read-pause":
            pressure(req, settings, record)
        else:
            try:
                interrupt_owner(req, record)
            except NotImplementedError as exc:
                raw["unavailable"] = str(exc)
                return
    if simulated:
        kwargs["device"] = host_transport(
            link, fake_libusb=usb, **req["controls"]["vendor"]
        )

    def window(daq, settings, raw):
        baseline = daq.reader_counters if transition else None
        if (
            "sweep" in req["case"] or high
        ) and settings.rate_profile != daq.capabilities.defaults.rate_profile:
            page = daq.get_capabilities(settings.rate_profile)
            page.require_supported(settings)
            if packed:
                if page.gpio_capability != req.get("capture", {}).get("clock", {}).get(
                    "gpio_capture_id", 5
                ):
                    raise ValueError("unexpected packed backend")
                raw["gpio4_profile"] = page.gpio4_profile
                raw["gpio_capture_id"] = page.gpio_capability
            raw["advertised_settings_hex"] = settings.to_bytes().hex()
        elif owned:
            daq.capabilities.require_supported(settings)
            raw["advertised_settings_hex"] = settings.to_bytes().hex()
        applied = daq.configure(settings)
        raw["applied_settings_hex"] = applied.settings.to_bytes().hex()
        raw["applied_timing"] = {
            **asdict(V3Rate.for_profile(applied.settings.rate_profile)),
            "timestamp_hz": applied.clocks.timestamp_hz,
        }
        indexed = V3Rate.for_profile(settings.rate_profile).gpio_indexed
        if indexed:
            raw["applied_timing"]["gpio_unit"] = "sample_index"
        patterns = {}
        for stream, words in req.get("reference_patterns", {}).items():
            fmt = (
                "I"
                if stream == "adc"
                else "B"
                if settings.gpio_width_bits <= 8
                else "H"
            )
            patterns[stream] = struct.pack(f"<{len(words)}{fmt}", *words)
        hashes = {}
        checked = {"gpio": 0, "adc": 0}
        mismatches = checked.copy()
        synthetic_errors = checked.copy()
        if settings != applied.settings:
            raise ValueError("CONFIGURE echo differs from matrix")
        initial = 0 if transition else None
        cursors = {s: {"index": initial, "tick": initial} for s in ("gpio", "adc")}
        decoded = {s: {"frames": 0, "items": 0} for s in cursors}
        sequence_errors = transition_pairs = changed_pairs = 0
        all_pairs = all_changes = source_cycles = capacity_frames = 0
        last_gpio = None
        gaps = {}
        latency = soak.BoundedLatency()

        def status():
            start = time.perf_counter()
            value = daq.status()
            latency.add(time.perf_counter() - start)
            if value.run_id != raw["run_id"] or value.state.name != "RUNNING":
                raw["unexpected_status"] = asdict(value)
                raw["unexpected_reader"] = asdict(daq.reader_counters)
                raise ValueError("unexpected STATUS during capture")
            return asdict(value)

        def snapshot():
            device = status()
            if packed:
                device.update(asdict(daq.get_gpio_capture()))
            bulk = isinstance(daq.transport, UsbBulkTransport)
            diagnostics = (
                daq.transport.firmware_diagnostics() if bulk and not simulated else None
            )
            if diagnostics and (
                not diagnostics["run_valid"] or diagnostics["run_id"] != raw["run_id"]
            ):
                raise ValueError("vendor diagnostic run ID mismatch")
            reader = _leg_reader(daq.reader_counters, baseline)
            return {
                "time_ns": time.monotonic_ns(),
                "checked": checked.copy(),
                "mismatches": mismatches.copy(),
                "cpu_ns": time.process_time_ns(),
                "throttled_periods": throttled_periods() if owned else None,
                "rss_bytes": soak._current_rss_bytes(),
                "load": host_load(),
                "wire_bytes": reader.bytes_read,
                "reader": asdict(reader),
                "decoded_bytes": reader.gpio_decoded_bytes_received
                + reader.adc_decoded_bytes_received,
                "streams": {
                    s: {
                        **cursor,
                        "consumed": decoded[s]["items"],
                        "items": getattr(reader, s + "_items_received"),
                    }
                    for s, cursor in cursors.items()
                },
                "checksum_errors": daq.parser_counters.checksum_errors,
                "parser_errors": daq.parser_counters.corruption_events,
                "sequence_errors": sequence_errors,
                "gpio_adjacent_pairs": all_pairs,
                "gpio_adjacent_changes": all_changes,
                "generator_cycles": source_cycles
                if workload == "capacity" and not simulated
                else None,
                "verified_capacity_frames": capacity_frames
                if workload == "capacity"
                else None,
                "gpio_transition_pairs": transition_pairs,
                "gpio_changed_pairs": changed_pairs,
                "status": device,
                "diagnostics": diagnostics,
                "transfers": asdict(daq.transport.transfer_stats) if bulk else None,
                "host_queue_high_water_blocks": reader.block_queue_high_water,
            }

        def timed_items(seconds):
            if transition and simulated:
                # Two deterministic rounds per virtual second. No throughput claim.
                for _ in range(2 * int(settings.stream_mask).bit_count() * seconds):
                    if usb:
                        link.grant_burst(1)
                    yield daq.read_block(timeout=1)
                return
            deadline = time.monotonic() + seconds
            next_poll = (
                time.monotonic()
                + req["controls"]["common"]["status_interval_ms"] / 1000
            )
            while (remaining := deadline - time.monotonic()) > 0:
                if (
                    walk
                    and "begin" in raw
                    and remaining <= seconds * (1 - walk.index / 10)
                ):
                    walk.step()
                if time.monotonic() >= next_poll:
                    status()
                    next_poll += req["controls"]["common"]["status_interval_ms"] / 1000
                if simulated and usb:
                    link.grant_burst(1)
                try:
                    yield daq.read_block(timeout=min(remaining, 0.1))
                except BlockTimeoutError:
                    continue

        def consume(items):
            nonlocal sequence_errors, transition_pairs, changed_pairs
            nonlocal all_pairs, all_changes, source_cycles, capacity_frames, last_gpio
            for item in items:
                if isinstance(item, (GPIOBlock, ADCBlock)):
                    adc = isinstance(item, ADCBlock)
                    if packed:
                        if adc or item.encoding != v3.Encoding.GPIO4_PACKED:
                            raise ValueError("unexpected packed input frame")
                        raw["gpio_encoding"] = int(item.encoding)
                    stream = "adc" if adc else "gpio"
                    index = item.first_pair_index if adc else item.first_sample_index
                    if owned:
                        counts = decoded[stream]
                        if (
                            item.run_id != raw["run_id"]
                            or item.sequence != (counts["frames"] & 0xFFFFFFFF)
                            or index != counts["items"]
                            or item.first_position
                            != (cursors[stream]["index" if indexed else "tick"] or 0)
                            or bool(item.flags & v3.FrameFlag.EPOCH_START)
                            != (counts["frames"] == 0)
                            or item.flags & v3.FrameFlag.GAP_BEFORE
                        ):
                            sequence_errors += 1
                            # Never credit an invalid block toward delivery.
                            continue
                        if transition and not counts["frames"]:
                            raw.setdefault("first_data", {})[stream] = {
                                "sequence": item.sequence,
                                "run_id": item.run_id,
                                "index": index,
                                "ticks": item.first_sample_ticks,
                                "items": item.item_count,
                                "flags": int(item.flags),
                            }
                        counts["frames"] += 1
                        counts["items"] += item.item_count
                    if owned:
                        if stream not in hashes:
                            hashes[stream] = hashlib.sha256()
                        hashes[stream].update(item.payload)
                    if stream in patterns:
                        pattern = patterns[stream]
                        width = len(item.payload) // item.item_count
                        start = (index * width) % len(pattern)
                        end = start + len(item.payload)
                        expected = (
                            pattern * ((end + len(pattern) - 1) // len(pattern))
                        )[start:end]
                        checked[stream] += item.item_count
                        if item.payload != expected:
                            samples = raw.setdefault("mismatch_samples", [])
                            for i in range(0, len(expected), width):
                                actual = item.payload[i : i + width]
                                wanted = expected[i : i + width]
                                if actual != wanted:
                                    mismatches[stream] += 1
                                    if len(samples) < 16:
                                        samples.append(
                                            {
                                                "stream": stream,
                                                "index": index + i // width,
                                                "actual": actual.hex(),
                                                "expected": wanted.hex(),
                                            }
                                        )
                    if workload == "capacity":
                        source_cycles += check_capacity_block(item, simulated)
                        capacity_frames += 1
                    elif workload in RECOVERY:
                        validate_synthetic_block(item)
                    elif synthetic:
                        try:
                            validate_synthetic_block(item)
                        except SyntheticPatternError:
                            synthetic_errors[stream] += 1
                    if not adc and (
                        workload in PIN_WORKLOADS
                        or req["context"].get("input_condition") in PIN_WORKLOADS
                    ):
                        samples = memoryview(item.payload).cast(
                            "B" if settings.gpio_width_bits <= 8 else "H"
                        )
                        if (
                            last_gpio is not None
                            and last_gpio[0] == item.first_sample_index
                        ):
                            all_pairs += 1
                            all_changes += last_gpio[1] != samples[0]
                        last_gpio = (
                            item.first_sample_index + item.item_count,
                            samples[-1],
                        )
                        all_pairs += len(samples) - 1
                        all_changes += sum(map(ne, samples[1:], samples[:-1]))
                    if not adc and item.item_count >= 2:
                        transition_pairs += 1
                        changed_pairs += item.sample(0) != item.sample(1)
                    cursors[stream] = {
                        "index": index + item.item_count,
                        "tick": None if indexed else item.end_position,
                    }
                else:
                    kind = type(item).__name__
                    gap = gaps.setdefault(
                        kind, {"events": 0, "missing_items": 0, "missing_frames": 0}
                    )
                    gap["events"] += 1
                    for key in ("missing_items", "missing_frames"):
                        gap[key] += getattr(item, key, 0)
                    sequence_errors += not isinstance(item, HostQueueLoss)

        endurance = req.get("qualification_role") == "endurance"

        def record_health(phase):
            health_trace = {}
            if endurance:
                probe = {
                    "phase": phase,
                    "begin": _diagnostic_point(daq),
                    "health": health_trace,
                    "attempts": [],
                }
                raw.setdefault("temperature_probes", []).append(probe)
            health = legacy_observation(
                daq,
                v2.FrameKind.GET_RUNTIME_HEALTH_REQUEST,
                raw,
                trace=health_trace if endurance else None,
            )
            raw.setdefault("health_samples", []).append(
                asdict(health) if health else None
            )
            # RuntimeHealth carries stack and watchdog data only. Keep the
            # calibrated die reading separate, as in public-v3 qualification.
            if endurance:
                sample = _temperature(daq, raw, probe, consume)
                raw.setdefault("temperatures", []).append(sample)
                probe["end"] = _diagnostic_point(daq)
                if phase == "before" and (
                    health is None
                    or sample is None
                    or sample["status"] != "VALID"
                    or raw["errors"]
                ):
                    raise ValueError(
                        "missing or invalid pre-START health or temperature"
                    )

        if endurance:
            # Take the baseline before enabling outputs or starting acquisition.
            record_health("before")
        walk = None
        if "bank" in req:
            from firmware.tools.release140_static import Walk

            if not owned or not usb or packed or settings.gpio_width_bits != 8:
                raise ValueError("bank requires owned vendor GPIO8")
            walk = Walk(daq, req["bank"]["mode"], raw.setdefault("bank", {}))
            walk.prepare(daq, req["bank"])
        if endurance:
            raw["start_requested_ns"] = time.monotonic_ns()
        raw["run_id"] = daq.start()
        if (
            workload in RECOVERY[1:]
            and raw["run_id"] == raw["recovery"]["interrupted_run"]
        ):
            raise ValueError("START reused the interrupted run ID")
        raw["started_ns"] = time.monotonic_ns()
        try:
            consume(timed_items(req["warmup_seconds"]))
            raw["begin"] = snapshot()
            latency = soak.BoundedLatency()
            consume(timed_items(req["duration"]))
            raw["end"] = snapshot()
        except (DeviceDisconnectedError, TransportDisconnectedError):
            # The facade can observe a USB failure before the reader wraps it.
            # Host counters only. Never issue a new command on a failed link
            # or let a partial capture stand in for the end or STOP snapshot.
            if isinstance(daq.transport, UsbBulkTransport):
                raw["usb_failure"] = {
                    "time_ns": time.monotonic_ns(),
                    "transfers": asdict(daq.transport.transfer_stats),
                    "reader": asdict(daq.reader_counters),
                    "parser": asdict(daq.parser_counters),
                }
            raise
        if endurance:
            record_health("running")
        raw["status_latency"] = latency.summary()
        # The final STATUS can fill most of the host queue. Check exactly
        # that backlog before blocking on STOP, without chasing new arrivals
        # or extending the measured window. Gap events still fail the run.
        backlog = daq.reader_counters
        raw["pre_stop_queued_blocks"] = backlog.queued_blocks
        if owned:
            # A gap returned at the deadline can leave its following block
            # in the facade. STOP clears those pending items too.
            consume(daq.read_block() for _ in range(len(daq._pending_items)))
            consume(_queued_items(daq.reader, backlog))
        else:
            consume(daq.blocks(backlog.queued_blocks))
        # Fault injection uses a separate session. This fresh acquisition
        # must deliver every published frame, including those in flight at STOP.
        with _defer_stop_boundary(daq.reader) if owned else nullcontext():
            if endurance:
                raw["stop_requested_ns"] = time.monotonic_ns()
            start = time.perf_counter()
            state = daq.stop()
            raw["stop_latency_seconds"] = time.perf_counter() - start
            final = daq.status()
            if (
                final.state != state
                or state.name != "STOPPED"
                or final.run_id != raw["run_id"]
                or final.pending_frames
            ):
                raise ValueError("incomplete STOP or mismatched run ID")
            if owned:
                consume(_stop_items(daq.reader, final, baseline))
        if walk:
            walk.finish()
        if owned:
            raw["payload_sha256"] = {k: h.hexdigest() for k, h in hashes.items()}
        raw.update(
            final_status=asdict(final)
            | (asdict(daq.get_gpio_capture()) if packed else {}),
            final_decoded=decoded,
            final_reader=asdict(_leg_reader(daq.reader_counters, baseline)),
            final_parser=asdict(daq.parser_counters),
            gaps=gaps,
            sequence_errors=sequence_errors,
            peak_process_rss_bytes=soak._peak_rss_bytes(),
        )
        # The tail and post-STOP health replies follow the final reader snapshot.
        if endurance:
            raw["drained_ns"] = time.monotonic_ns()
        if (
            owned
            or req.get("qualification_role")
            or (
                not simulated
                and settings.source == v3.Source.HARDWARE
                and settings.stream_mask == (v3.StreamMask.ADC | v3.StreamMask.GPIO)
            )
        ):
            read_stop_tail(daq, raw)
        if endurance or (owned and not transition and not simulated):
            record_health("after")
        errors = []
        if not simulated and (error := shared_clock_error(settings, raw)):
            errors.append(error)
        if owned:
            raw.update(final_checked=checked, final_mismatches=mismatches)
            if any(mismatches.values()):
                errors.append("samples disagree with the reference through STOP")
            if any(synthetic_errors.values()):
                raw["synthetic_bad_frames"] = synthetic_errors
                errors.append("invalid synthetic payload")
            if sequence_errors:
                errors.append("run, sequence or position mismatch")
            for key in (
                "boundary_blocks_discarded",
                "stale_blocks_discarded",
                "queued_blocks",
                "queued_loss_reports",
            ):
                if raw["final_reader"][key]:
                    errors.append(f"{key} after STOP")
            for stream in ("adc", "gpio"):
                if raw.get("stop_tail_items", {}).get(stream) or (
                    stream == "gpio"
                    and raw.get("stop_counters", {}).get("gpio_packer_samples_dropped")
                ):
                    errors.extend(stop_tail_errors(settings, raw, stream))
        for s in ("adc", "gpio"):
            for unit in ("items", "frames"):
                produced = getattr(final, f"{s}_{unit}_produced")
                dropped = getattr(final, f"{s}_{unit}_dropped")
                if (
                    dropped
                    or produced != raw["final_reader"][f"{s}_{unit}_received"]
                    or (owned and produced != decoded[s][unit])
                ):
                    errors.append(f"{s} {unit} lost or unreconciled")
        if (
            gaps
            or daq.parser_counters.corruption_events
            or daq.reader_counters.host_block_queue_drops
            or daq.reader_counters.loss_report_queue_drops
            or daq.reader_counters.host_event_queue_drops
        ):
            errors.append("parser, sequence or host queue loss")
        raw["errors"].extend(errors)

    with ThingDAQ.open(**kwargs) as daq:
        info = daq.device_info
        if info.simulated != simulated or info.hardware_serial != serial:
            raise ValueError("INFO differs from requested board or evidence kind")
        raw["board"] = asdict(info)
        if usb and not simulated:
            device = daq.transport.device
            raw.setdefault("usb", {}).update(
                locator=device.locator, packet_bytes=device.packet_bytes
            )
            speed = {"full": 12, "high": 480}.get(device.speed)
            if speed is not None:
                if raw["usb"].get("negotiated_mbps", speed) != speed:
                    raise ValueError("conflicting USB speeds")
                raw["usb"]["negotiated_mbps"] = speed
        if not simulated and raw.get("usb", {}).get("negotiated_mbps") == 480:
            raw["usb"]["negotiated_mbps"] = 480
        if workload in RECOVERY[1:]:
            before_restart = daq.status()
            raw["recovery"]["before_restart"] = asdict(before_restart)
            if before_restart.state.name != "STOPPED" or before_restart.pending_frames:
                raise ValueError("interrupted vendor run did not stop and drain")
            check_reopen(
                daq.transport.firmware_diagnostics(), raw["recovery"], workload
            )
        expected_speed = req["case"].get("required_mbps")
        if (
            expected_speed
            and not simulated
            and raw.get("usb", {}).get("negotiated_mbps") != expected_speed
        ):
            raw["unavailable"] = (
                f"no observed {expected_speed} Mb/s path for this board"
            )
            return
        if transition:
            transition(daq, window)
            if not raw["legs"] or "final_reader" not in raw["legs"][-1]:
                return
            last = raw["legs"][-1]
        else:
            window(daq, settings, raw)
            last = raw

    if owned:
        # Context exit performs another STOP and joins the reader. An extra
        # frame here must not disappear behind the earlier empty-queue sample.
        closed = daq.reader_counters
        if (
            closed.stale_blocks_discarded
            != last["final_reader"]["stale_blocks_discarded"]
            or closed.boundary_blocks_discarded
            != last["final_reader"]["boundary_blocks_discarded"]
            or daq.parser_counters.corruption_events
            != last["final_parser"]["corruption_events"]
            or daq.parser_counters.buffered_bytes
        ):
            raw.update(
                closed_reader=asdict(closed), closed_parser=asdict(daq.parser_counters)
            )
            raw["errors"].append("data or corruption after STOP drain")
