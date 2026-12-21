"""Deterministic, credit-driven capture through the public protocol-v3 SDK."""

from __future__ import annotations

import hashlib
from dataclasses import asdict
from time import monotonic, perf_counter_ns, sleep

from thingdone_daq import ADCBlock, GPIOBlock, HostQueueLoss, ThingDAQ
from thingdone_daq._generated import protocol_v3_constants as v3
from thingdone_daq.models_v3 import V3Settings, V3Status
from thingdone_daq.reader import ReaderCounters
from thingdone_daq.simulator_v3 import SimulatedV3Device
from thingdone_daq.usb_bulk import UsbBulkTransport

from firmware.tools.composite_usb_transport import (
    ChunkPolicy,
    SimulatedBulkTransport,
    host_transport,
)


class SeededDevice(SimulatedV3Device):
    """Alternate high-transition and compressible GPIO frames at either width."""

    def __init__(self, seed: int, *, experimental_rates: bool = False) -> None:
        super().__init__(experimental_rates=experimental_rates)
        self.seed = seed

    def _gpio_payload(self, first: int, count: int, sequence: int) -> bytes:
        width = (self.settings.gpio_width_bits + 7) // 8
        source = hashlib.shake_256(
            self.seed.to_bytes(4, "little") + first.to_bytes(8, "little")
        )
        if sequence % 2:
            return source.digest(width) * count
        # Follow each seeded word with its complement so every input toggles.
        words = source.digest(((count + 1) // 2) * width)
        samples = bytearray()
        for offset in range(0, len(words), width):
            word = words[offset : offset + width]
            samples.extend(word)
            samples.extend(byte ^ 0xFF for byte in word)
        return bytes(samples[: count * width])


class StreamCounts:
    """Accumulate application deliveries independently of STATUS and reader counters."""

    def __init__(self) -> None:
        self.frames = 0
        self.items = 0
        self.declared_frames = 0
        self.declared_items = 0
        self.digest = hashlib.sha256()

    def record(self, item: ADCBlock | GPIOBlock) -> None:
        self.frames += 1
        self.items += item.item_count
        self.digest.update(item.payload)

    def result(self, name: str, status: V3Status, reader: ReaderCounters) -> dict:
        return {
            "produced_frames": getattr(status, f"{name}_frames_produced"),
            "produced_items": getattr(status, f"{name}_items_produced"),
            "device_dropped_frames": getattr(status, f"{name}_frames_dropped"),
            "device_dropped_items": getattr(status, f"{name}_items_dropped"),
            "received_frames": getattr(reader, f"{name}_frames_received"),
            "received_items": getattr(reader, f"{name}_items_received"),
            "wire_bytes": getattr(reader, f"{name}_wire_bytes_received"),
            "decoded_bytes": getattr(reader, f"{name}_decoded_bytes_received"),
            "queue_dropped_frames": getattr(reader, f"{name}_block_queue_drops"),
            "queue_dropped_items": getattr(reader, f"{name}_item_queue_drops"),
            "declared_lost_frames": self.declared_frames,
            "declared_lost_items": self.declared_items,
            "delivered_frames": self.frames,
            "delivered_items": self.items,
            "logical_sha256": self.digest.hexdigest(),
        }


def stream_balanced(stream: dict, unit: str) -> bool:
    lost = stream[f"declared_lost_{unit}"]
    return (
        stream[f"produced_{unit}"]
        == stream[f"received_{unit}"]
        == stream[f"delivered_{unit}"] + lost
        and stream[f"queue_dropped_{unit}"] == lost
        and stream[f"device_dropped_{unit}"] == 0
    )


def capture_scenarios(plan: dict) -> list[tuple[dict, bool]]:
    slow_case = next(
        case
        for case in plan["cases"]
        if case["streams"] == "digital-only" and case["gpio_policy"] == "RAW"
    )
    scenarios = [(case, False) for case in plan["cases"]]
    scenarios.append((slow_case, True))
    return scenarios


def capture(
    case: dict,
    *,
    policy: ChunkPolicy,
    frame_count: int,
    capacity: int,
    limits: dict,
    slow: bool = False,
    fake_libusb: bool = False,
) -> dict:
    settings = V3Settings.from_bytes(bytes.fromhex(case["v3_settings_hex"]))
    device = SeededDevice(case["pattern_seed"])
    link = SimulatedBulkTransport(device, policy=policy, queue_capacity=capacity)
    block_capacity = 1 if slow else limits["max_buffered_blocks"]
    burst = 3 if slow else min(4, block_capacity)
    streams = {"adc": StreamCounts(), "gpio": StreamCounts()}
    waveform = []
    waveform_start = None
    end_ticks = 0
    sequence_errors = 0
    errors = []
    start = perf_counter_ns()
    host = host_transport(link, fake_libusb=fake_libusb)
    with ThingDAQ.open(
        host,
        max_buffered_blocks=block_capacity,
        max_buffered_events=limits["max_buffered_events"],
        max_pending_requests=limits["max_pending_requests"],
    ) as daq:
        applied = daq.configure(settings)
        run_id = daq.start()
        for base in range(0, frame_count, burst):
            target = min(base + burst, frame_count)
            link.grant_burst(target - base)
            # The application pauses while the SDK's parser drains the wire.
            # Release by observed frame count, never by an assumed USB rate.
            deadline = monotonic() + 2
            while True:
                reader = daq.reader_counters
                if reader.adc_frames_received + reader.gpio_frames_received >= target:
                    break
                if monotonic() >= deadline:
                    errors.append(f"reader did not decode burst through frame {target}")
                    break
                sleep(0.001)
            # Consume exactly the retained tail before STOP clears the SDK queue.
            if target == frame_count or errors:
                running = daq.status()
                if running.state != v3.DeviceState.RUNNING or running.run_id != run_id:
                    errors.append("unexpected running STATUS")
            if reader.queued_blocks:
                for item in daq.blocks(reader.queued_blocks):
                    if isinstance(item, HostQueueLoss):
                        counts = streams[
                            "adc" if item.kind.name == "ADC_DATA" else "gpio"
                        ]
                        counts.declared_frames += item.dropped_blocks
                        counts.declared_items += item.dropped_items
                    elif isinstance(item, (ADCBlock, GPIOBlock)):
                        name = "adc" if isinstance(item, ADCBlock) else "gpio"
                        streams[name].record(item)
                        end_ticks = max(end_ticks, item.end_tick_exclusive)
                        if isinstance(item, GPIOBlock) and not waveform:
                            waveform_start = item.first_sample_ticks
                            waveform = [
                                item.sample(i) for i in range(min(32, item.item_count))
                            ]
                    else:
                        sequence_errors += 1
            if errors:
                break
        daq.stop()  # SDK polls a DRAINING reply to STOPPED under its drain deadline.
        final = daq.status()
        reader = daq.reader_counters
        parser = daq.parser_counters
        pending_bytes = link.queued_bytes
        result = {
            name: counts.result(name, final, reader) for name, counts in streams.items()
        }
    produced = sum(s["produced_frames"] for s in result.values())
    expected_drops = frame_count - (frame_count + burst - 1) // burst if slow else 0
    if produced != frame_count or reader.host_block_queue_drops != expected_drops:
        errors.append("unexpected production or queue eviction count")
    expected_adc = (
        (frame_count + 1) // 2 if settings.stream_mask & v3.StreamMask.ADC else 0
    )
    if (
        result["adc"]["produced_frames"] != expected_adc
        or result["gpio"]["produced_frames"] != frame_count - expected_adc
    ):
        errors.append("unexpected ADC/GPIO frame distribution")
    for name, stream in result.items():
        if not all(stream_balanced(stream, unit) for unit in ("frames", "items")):
            errors.append(f"{name} loss accounting mismatch")
    if (
        parser.corruption_events
        or sequence_errors
        or reader.loss_report_queue_drops
        or reader.boundary_blocks_discarded
        or reader.stale_blocks_discarded
        or link.overflow_bytes
    ):
        errors.append("unexpected parser, sequence or queue loss")
    if (
        final.run_id != run_id
        or final.state != v3.DeviceState.STOPPED
        or final.pending_frames
        or pending_bytes
        or parser.buffered_bytes
        or reader.queued_blocks
        or daq.reader.is_running
        or host.is_open
        or link.is_open
    ):
        errors.append("incomplete STOP, tail drain or close")
    return {
        **case,
        "scenario": "slow-consumer" if slow else "healthy",
        "requested_frames": frame_count,
        "run_id": run_id,
        "applied_settings_hex": applied.settings.to_bytes().hex(),
        "adc_pair_rate_hz": settings.adc_pair_rate_hz,
        "gpio_sample_rate_hz": settings.gpio_sample_rate_hz,
        "adc": result["adc"],
        "gpio": result["gpio"],
        "waveform_samples": waveform,
        "waveform_first_ticks": waveform_start,
        "checksum_errors": parser.checksum_errors,
        "parser_errors": parser.corruption_events,
        "sequence_errors": sequence_errors,
        "host_queue_capacity_bytes": capacity,
        "host_queue_high_water_bytes": link.high_water_bytes,
        "host_queue_overflow_bytes": link.overflow_bytes,
        "block_queue_capacity": block_capacity,
        "block_queue_high_water": reader.block_queue_high_water,
        "loss_report_drops": reader.loss_report_queue_drops,
        "boundary_frames_discarded": reader.boundary_blocks_discarded,
        "read_calls_with_transfer_pending": link.scheduled_read_calls,
        "write_calls": link.write_calls,
        "host_observed": {
            "elapsed_ns": perf_counter_ns() - start,
            "read_calls_including_idle": link.read_calls,
        },
        "simulated_end_tick_exclusive": end_ticks,
        "simulated_tick_hz": applied.clocks.timestamp_hz,
        "final_state": final.state.name,
        "pending_device_frames": final.pending_frames,
        "transport_closed": not host.is_open and not link.is_open,
        **(
            {"usb_transfer_stats": asdict(host.transfer_stats)}
            if isinstance(host, UsbBulkTransport)
            else {}
        ),
        "errors": errors,
        "passed": not errors,
    }
