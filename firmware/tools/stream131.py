"""GPIO8 replay and native USB campaigns against the v1.3.1 baseline."""

import argparse
import json
import random
import shlex
import subprocess
import sys
from collections.abc import Iterable, Iterator
from dataclasses import asdict, replace
from fractions import Fraction
from itertools import cycle
from pathlib import Path

from thingdone_daq._generated import protocol_constants as board
from thingdone_daq._generated import protocol_v3_constants as v3
from thingdone_daq.models_v3 import V3Clocks, V3Rate, V3Settings
from thingdone_daq.protocol_v3 import (
    V3FrameParser,
    decode_v3_block,
    encode_gpio_payload,
    encode_v3_frame,
)

from firmware.tools import experiment_evidence as evidence

RATE = V3Rate.for_profile(v3.RateProfile.ADC_1MHZ_GPIO_8MHZ)
# V3Settings validates exact membership in the generated tuple tables.
SETTINGS = replace(
    V3Settings.defaults(),
    stream_mask=v3.StreamMask.GPIO,
    source=v3.Source.SYNTHETIC,
    cpu_profile=v3.CpuProfile.CPU_600MHZ,
    rate_profile=RATE.rate_profile,
    gpio_sample_rate_hz=RATE.gpio_sample_rate_hz,
    gpio_width_bits=8,
    aux_bank_mode=v3.AuxBankMode.DISABLED,
    gpio_policy=v3.GpioPolicy.RAW,
    adc_policy=v3.AdcPolicy.RAW,
)
FAULTS = ("none", "drop", "corrupt", "truncate")
RUN_ID = 131
SEED = 1221
PINS = tuple(range(6, 14))
FULL = 4032  # firmware/src/v3_settings.h, smaller than the SDK ceiling
COUNTS = (FULL, FULL, FULL, 37)
CHUNKS = (1, 3, 43, 509, 2, 1024, 3071, 5)


def source_bytes(sequence: int) -> bytes:
    """Frame-local reference, reproducible even after losing another frame."""
    walking = bytes(1 << bit for bit in range(len(PINS)))
    alternating = bytes((0, 255)) * 4
    noise = random.Random(SEED + sequence).randbytes(COUNTS[sequence] - 16)
    return walking + alternating + noise


def replay_flags(sequence: int) -> v3.FrameFlag:
    flags = v3.FrameFlag.SYNTHETIC
    return flags | v3.FrameFlag.EPOCH_START if sequence == 0 else flags


def wire_frame(sequence: int) -> bytes:
    samples = source_bytes(sequence)
    payload = encode_gpio_payload(
        samples, width_bits=SETTINGS.gpio_width_bits, policy=SETTINGS.gpio_policy
    )
    return encode_v3_frame(
        v3.FrameKind.GPIO_DATA,
        payload,
        flags=replay_flags(sequence),
        run_id=RUN_ID,
        sequence=sequence,
        first_sample_ticks=sequence * FULL * RATE.gpio_sample_period_ticks,
        item_count=len(samples),
    )


def chunks(frames: Iterable[bytes], sizes: tuple[int, ...]) -> Iterator[bytes]:
    """Split at transport boundaries, carrying partial reads across frames."""
    if not sizes or min(sizes) <= 0:
        raise ValueError("expected positive chunk sizes")
    schedule = cycle(sizes)
    size = next(schedule)
    pending = bytearray()
    for wire in frames:
        pending.extend(wire)
        while len(pending) >= size:
            yield bytes(pending[:size])
            del pending[:size]
            size = next(schedule)
    if pending:
        yield bytes(pending)


def transmitted(fault: str) -> Iterator[bytes]:
    if fault not in FAULTS:
        raise ValueError(f"unknown fault {fault}")
    for seq in range(len(COUNTS)):
        wire = wire_frame(seq)
        if seq == 1 and fault == "drop":
            continue
        if seq == 1 and fault == "corrupt":
            damaged = bytearray(wire)
            damaged[v3.HEADER_SIZE + v3.DATA_PREFIX_BYTES] ^= 1
            wire = bytes(damaged)
        if seq == len(COUNTS) - 1 and fault == "truncate":
            wire = wire[: -v3.TRAILER_SIZE]
        yield wire


def replay(fault="none", sizes=CHUNKS) -> dict:
    parser = V3FrameParser()
    next_sequence = samples = end_tick = 0
    preview = []
    errors = []
    gaps = []
    accepted_bytes = 0

    def check_gap(sequence: int, tick: int) -> None:
        # Compare the observed sequence and START-relative clock independently.
        if tick < end_tick:
            errors.append(f"overlap at sequence {sequence}, ticks [{tick}, {end_tick})")
        elif sequence != next_sequence or tick != end_tick:
            gaps.append(
                {
                    "sequence": next_sequence,
                    "missing_frames": sequence - next_sequence,
                    "start": end_tick,
                    "stop": tick,
                    "missing_samples": tick - end_tick,
                }
            )
            errors.append("discontinuity")

    for chunk in chunks(transmitted(fault), sizes):
        for frame in parser.feed(chunk):
            block = decode_v3_block(frame, SETTINGS)
            seq = block.sequence
            if seq < next_sequence or seq >= len(COUNTS):
                errors.append(f"unexpected sequence {seq}")
                continue
            check_gap(seq, block.first_sample_ticks)
            next_sequence = seq + 1
            accepted_bytes += block.wire_bytes
            if (
                block.run_id != RUN_ID
                or block.flags != replay_flags(seq)
                or block.pins_by_bit != PINS
                or block.sample_period_ticks != 1
                or block.first_sample_ticks != seq * FULL
                or block.item_count != COUNTS[seq]
            ):
                errors.append(f"metadata at sequence {seq}")
            expected = source_bytes(seq)
            if block.payload != expected:
                errors.append(f"values at sequence {seq}")
            samples += block.item_count
            end_tick = block.end_tick_exclusive
            if seq == 0:
                preview = list(block.payload[:32])
    # A missing tail has no subsequent header to expose a discontinuity.
    check_gap(len(COUNTS), sum(COUNTS))
    counters = parser.counters
    if (
        counters.corruption_events
        or counters.resynchronizations
        or counters.bytes_discarded
        or counters.buffered_bytes
    ):
        errors.append("parser loss or residual bytes")
    if counters.frames_decoded != len(COUNTS):
        errors.append("frame count")
    if counters.bytes_received != accepted_bytes:
        errors.append("wire byte count")
    if samples != sum(COUNTS) or end_tick != sum(COUNTS):
        errors.append("sample count or final tick")
    return {
        "mode": "replay",
        "fault": fault,
        "seed": SEED,
        "run_id": RUN_ID,
        "settings": asdict(SETTINGS),
        "settings_hex": SETTINGS.to_bytes().hex(),
        "timestamp_hz": v3.TIMESTAMP_HZ,
        "sample_period_ticks": RATE.gpio_sample_period_ticks,
        "verdict": "OFFLINE_FAIL" if errors else "OFFLINE_PASS",
        "hardware_verdict": "UNVERIFIED",
        "parser": asdict(counters),
        "gaps": gaps,
        "expected_samples": sum(COUNTS),
        "expected_frames": len(COUNTS),
        "overhead_bytes": accepted_bytes - samples,
        "samples": samples,
        "end_tick": end_tick,
        "preview": preview,
        "errors": errors,
    }


def waveform(samples: list[int]) -> str:
    return "\n".join(
        f"D{pin:<2} " + "".join("‾" if value & (1 << bit) else "_" for value in samples)
        for bit, pin in enumerate(PINS)
    )


def budgets() -> list[dict]:
    wire = len(wire_frame(0))
    return [
        {
            "rate_msps": rate,
            "samples": FULL,
            "wire_bytes": wire,
            "overhead_bytes": wire - FULL,
            "wire_MB_s": rate * wire / FULL,
            "basis": "replay"
            if rate * 1_000_000 == SETTINGS.gpio_sample_rate_hz
            else "projection",
        }
        for rate in (8, 12, 16, 24)
    ]


def gpio8_budget(hz: int) -> dict:
    """RT1060RM rev 3 sections 53.4–6 and 61.3.5. ACK must clear STS
    before the next edge. Never infer that from a complete DMA batch.
    """
    clocks = V3Clocks.for_profile(SETTINGS.cpu_profile)
    pit = clocks.pit_clock_hz
    row = {"hz": hz, "pit_hz": pit, "admitted": False}
    if (
        pit != board.GPIO_CLOCK_PIT_HZ
        or board.GPIO_PIT_CHANNEL != 0
        or board.GPIO_XBAR_ACTIVE_EDGE != 1
        or board.GPIO_XBAR_INPUT != 56
        or board.GPIO_XBAR_OUTPUT != 0
        or board.GPIO_DMAMUX_SOURCE != 30
        or board.GPIO_EDMA_CHANNEL != 2
    ):
        return dict(row, reason="requires PIT0 and rising-only XBARA")
    if type(hz) is not int or hz <= 0 or pit % hz:
        return dict(row, reason="no exact integer PIT divider")
    divider = pit // hz
    row.update(divider=divider, ldval=divider - 1)
    if not 2 <= divider <= 65535:
        return dict(row, reason="unproven pulse rearm at LDVAL=0 or scheduler overflow")
    if hz not in (
        RATE.gpio_sample_rate_hz,
        V3Rate.for_profile(v3.RateProfile.GPIO8_INDEX_12MHZ).gpio_sample_rate_hz,
    ):
        return dict(row, reason="outside RAW GPIO8 control and research tuples")
    return dict(
        row,
        admitted=True,
        cycles_per_sample=clocks.cpu_clock_hz // hz,
        dma_ack_deadline_ipg_cycles=str(Fraction(clocks.ipg_clock_hz, hz)),
        raw_dma_bytes_s=4 * hz,
        frame_deadline_us=FULL * 1000000 // hz,
        protocol_bytes_s=str(Fraction(len(wire_frame(0)) * hz, FULL)),
        frame_bytes=len(wire_frame(0)),
        snapshots_per_frame=FULL,
        cadence="UNVERIFIED",
    )


def simulate_gpio8(hz):
    """Decode the same known pattern at each admitted rate, including a short tail."""
    budget = gpio8_budget(hz)
    if not budget["admitted"]:
        raise ValueError(budget["reason"])
    settings = (
        SETTINGS
        if hz == SETTINGS.gpio_sample_rate_hz
        else V3Settings.from_bytes(
            next(
                raw
                for raw in v3.INDEXED_CONFIGURATIONS
                if raw[v3.SETTINGS_SOURCE_OFFSET] == v3.Source.SYNTHETIC
            )
        )
    )
    parser = V3FrameParser()
    end = 0
    sequence = 0
    for chunk in chunks(transmitted("none"), CHUNKS):
        for frame in parser.feed(chunk):
            block = decode_v3_block(frame, settings)
            if (
                block.sequence != sequence
                or block.first_sample_index != end
                or block.first_time_seconds != Fraction(end, hz)
                or block.sample_period_seconds != Fraction(1, hz)
                or block.payload != source_bytes(sequence)
            ):
                raise ValueError("known GPIO8 pattern or position mismatch")
            sequence += 1
            end += block.item_count
    if (
        end != sum(COUNTS)
        or parser.counters.corruption_events
        or parser.counters.buffered_bytes
    ):
        raise ValueError("incomplete GPIO8 stream")
    return {
        "source": "simulation",
        "settings_hex": settings.to_bytes().hex(),
        "end_index": end,
        "elapsed_seconds": str(Fraction(end, hz)),
        "nominal_hz": hz,
        "measured_delivery_hz": None,
        "physical": "UNVERIFIED",
    }


def rate_plan(args):
    rows = [
        gpio8_budget(hz) for hz in (args.hz or [8000000, 12000000, 16000000, 24000000])
    ]
    for row in rows:
        if row["admitted"]:
            row["pattern"] = simulate_gpio8(row["hz"])
    print(json.dumps(rows, indent=2))
    return int(bool(args.hz) and not all(row["admitted"] for row in rows))


def summary(report: dict) -> str:
    counts = report["parser"]
    lines = [
        f"{report['verdict']}  fault={report['fault']}  hardware={report['hardware_verdict']}",
        "GPIO8 from START, 125 ns/sample",
        waveform(report["preview"]),
        "",
        "Requested   Samples       Wire B  Overhead B*  Checksum errors  Gaps",
        (
            f"{report['settings']['gpio_sample_rate_hz'] / 1e6:g} MS/s      "
            f"{report['samples']}/{report['expected_samples']:<6}"
            f"{counts['bytes_received']:>8}  {report['overhead_bytes']:>11}"
            f"{counts['checksum_errors']:>17}  {len(report['gaps']):>4}"
        ),
        (
            f"* Accepted frames only. Discarded {counts['bytes_discarded']} B, "
            f"buffered {counts['buffered_bytes']} B."
        ),
    ]
    for gap in report["gaps"]:
        lines.append(
            f"Sequence {gap['sequence']}, samples [{gap['start']}, {gap['stop']})"
            f" missing {gap['missing_frames']} frame(s), {gap['missing_samples']} samples"
        )
    if report["errors"]:
        lines.append(", ".join(report["errors"]))
    lines += ["", "MS/s  Samples  Wire B  Overhead B  MB/s     Basis"]
    for row in report["budgets"]:
        lines.append(
            f"{row['rate_msps']:>4}  {row['samples']:>7}  {row['wire_bytes']:>6}"
            f"  {row['overhead_bytes']:>10}  {row['wire_MB_s']:>6.3f}   {row['basis']}"
        )
    lines.append("Historical 18.18 MB/s was unpaced synthetic payload only.")
    return "\n".join(lines)


def markdown(report: dict, trace: str) -> str:
    return f"""---
type: report
title: GPIO8 offline replay ({report["fault"]})
created: {report["created"]}
tags: [gpio8, stream131, replay]
related:
  - '[[protocol-v3]]'
  - '[[gpio8-8msps-20261209]]'
---

# GPIO8 offline replay

Mode `{report["mode"]}`, seed {report["seed"]}, run {report["run_id"]}, source `{report["source_sha"]}`.
Page 6, 600 MHz, synthetic GPIO8 only, both policies RAW, auxiliary disabled.
Settings `{report["settings_hex"]}`.

```text
{trace}
```

Run from the lab root.

```sh
{report["command"]}
```

See [[protocol-v3]], [[gpio8-8msps-20261209]] and the historical USB benchmark
in `doc/results/native-usb-throughput-20261209.md`.
"""


def run_replay(args) -> int:
    report = replay(args.fault)
    # Use the commit date for byte-reproducible reports.
    sha, created = subprocess.check_output(
        [
            "git",
            "-C",
            str(evidence.REPOSITORY_ROOT),
            "show",
            "-s",
            "--format=%H %cs",
            "HEAD",
        ],
        text=True,
    ).split()
    output = args.output_dir
    command = shlex.join(
        [
            sys.executable,
            "-m",
            "firmware.tools.stream131",
            "replay",
            "--fault",
            args.fault,
            "--output-dir",
            str(output),
        ]
    )
    report.update(
        source_sha=sha,
        created=created,
        budgets=budgets(),
        command='PYTHONPATH="$PWD/daq_api/src:$PWD" ' + command,
    )
    trace = summary(report)
    evidence.atomic_write_text(
        output / "replay.json", evidence.canonical_json_text(report)
    )
    evidence.atomic_write_text(output / "replay.md", markdown(report, trace))
    print(trace)
    return int(bool(report["errors"]))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="mode", required=True)
    command = commands.add_parser("replay", help="round-trip synthetic GPIO8 frames")
    command.add_argument("--output-dir", type=Path, required=True)
    command.add_argument("--fault", choices=FAULTS, default="none")
    from firmware.tools import stream131_cases

    command.set_defaults(handler=run_replay)
    rates = commands.add_parser("rates", help="exact rising-edge GPIO8 budgets")
    rates.add_argument("hz", type=int, nargs="*")
    rates.set_defaults(handler=rate_plan)
    from firmware.tools import stream131_gpio4

    paired = commands.add_parser(
        "gpio4-pairs", help="compare portable GPIO8 and packed GPIO4"
    )
    paired.add_argument("--output", type=Path, required=True)
    paired.set_defaults(handler=stream131_gpio4.run)
    from firmware.tools import stream131_flexio4

    paired = commands.add_parser(
        "flexio4-pairs", help="replay raw PSR and SHIFTBUF words"
    )
    paired.add_argument("--output", type=Path, required=True)
    paired.set_defaults(handler=stream131_flexio4.run)
    stream131_cases.commands(commands)
    args = parser.parse_args(argv)
    return args.handler(args) or 0


if __name__ == "__main__":
    raise SystemExit(main())
