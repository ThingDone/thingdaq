"""Portable GPIO8 comparison and virtual USB service model. No board timing."""

import argparse
import random
import subprocess
from dataclasses import replace
from itertools import pairwise
from pathlib import Path

from thingdone_daq._generated import protocol_v3_constants as c
from thingdone_daq.protocol_v3 import (
    V3FrameParser,
    decode_v3_block,
    encode_gpio_payload,
)

from firmware.tools import experiment_evidence as evidence
from firmware.tools.release140_replay import (
    CHUNKS,
    FULL,
    PATTERNS,
    SEED,
    chunks,
    settings,
)

SIZES = (FULL, FULL, FULL, 37)


def signals():
    n = sum(SIZES)
    yield "constant", PATTERNS["constant"][:1] * n
    yield "sparse", bytes(int(i % 1009 == 0) for i in range(n))
    yield "last-edge", b"".join(bytes(size - 1) + b"\xff" for size in SIZES)
    for length in (2, 3, 4, 32):
        yield f"run-{length}", bytes((i // length) % 256 for i in range(n))
    for name in ("walking", "alternating"):
        yield name, (PATTERNS[name] * 4)[:n]
    yield "noise", random.Random(SEED).randbytes(n)


def compile_pipe(out, backend=None):
    src = evidence.REPOSITORY_ROOT / "firmware/src"
    files = (
        "gpio_batch_packer",
        "gpio_raw_capture",
        "packet_buffer_pipeline",
        "rle_encoder",
        "usb_transport",
        "statistics",
        "protocol",
        "checksum",
    )
    binary = out / ((backend or "gpio8") + "-pipe")
    flags = []
    if backend:
        flags = ["-DTHINGDAQ_CARRIER_REV_C=0", f"-DTHINGDAQ_{backend}=1"]
    subprocess.run(
        [
            "g++",
            "-std=c++17",
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            f"-I{src}",
            *flags,
            "-DTHINGDAQ_EXPERIMENTAL_COMPOSITE_RATES=1",
            "-DTHINGDAQ_GPIO8_INDEX=1",
            "-DTHINGDAQ_GPIO8_RLE=1",
            "-DTHINGDAQ_GPIO12_RLE=1",
            "-DTHINGDAQ_EXPERIMENT_CPU_HZ=600000000U",
            "-DTHINGDAQ_RELEASE_FIXED_1MHZ=1",
            Path(__file__).with_name("release140_pipe.cpp"),
            *(src / f"{name}.cpp" for name in files),
            "-o",
            binary,
        ],
        check=True,
    )
    return binary


def compare(binary, config, data):
    wire = subprocess.check_output([binary], input=config.to_bytes() + data)
    parser = V3FrameParser()
    frames = [f for part in chunks(wire, CHUNKS) for f in parser.feed(part)]
    position = 0
    codecs = []
    for seq, (size, frame) in enumerate(zip(SIZES, frames, strict=True)):
        samples = data[position : position + size]
        runs = 1 + sum(a != b for a, b in pairwise(samples))
        compressed = config.gpio_policy == c.GpioPolicy.RLE_AUTO and 3 * runs < size
        block = decode_v3_block(frame, config)
        expected = encode_gpio_payload(samples, policy=config.gpio_policy)
        if (
            frame.payload != expected
            or block.payload != samples
            or block.first_position != position
            or block.sequence != seq
            or block.end_position != position + size
            or block.run_id != 140
            or block.flags != (0 if seq else c.FrameFlag.EPOCH_START)
            or block.wire_bytes != 60 + (3 * runs if compressed else size)
        ):
            raise ValueError(f"GPIO8 comparison failed at {position}")
        codecs.append(c.Encoding(frame.payload[0]).name)
        position += size
    if (
        parser.counters.corruption_events
        or parser.counters.buffered_bytes
        or position != len(data)
    ):
        raise ValueError("incomplete GPIO8 replay")
    return {"samples": position, "wire_bytes": len(wire), "codecs": codecs}


def burst(binary, config, dense, service):
    recovery = 128
    lines = (
        subprocess.check_output(
            [binary, str(dense), str(recovery), str(service)], input=config.to_bytes()
        )
        .decode()
        .splitlines()
    )
    cycles = [list(map(int, line.split())) for line in lines[:-1]]
    wire, dropped, resources, capacity, raw, rle = map(int, lines[-1].split())
    return {
        "dense_frames": dense,
        "service_bytes_per_period": service,
        "recovery_limit": recovery,
        "queue_high_water": max(row[2] for row in cycles),
        "recovery_periods": [row[4] or None for row in cycles],
        "capacity": capacity,
        "wire_bytes": wire,
        "dropped_samples": dropped,
        "resource_drops": resources,
        "raw_frames": raw,
        "rle_frames": rle,
    }


def run(out):
    out.mkdir(parents=True, exist_ok=True)
    binary = compile_pipe(out)
    results = {}
    for page in (6, 7):
        row = {}
        for policy in c.GpioPolicy:
            config = replace(settings(page, policy), source=c.Source.HARDWARE)
            row[policy.name] = {
                name: compare(binary, config, data) for name, data in signals()
            }
            if policy == c.GpioPolicy.RLE_AUTO:
                row["virtual_service"] = [
                    burst(binary, config, 16, 2048),
                    burst(binary, config, 240, 256),
                ]
        hz = config.gpio_sample_rate_hz
        row["raw_bytes_per_second"] = hz * (FULL + 60) / FULL
        row["period_us"] = FULL * 1_000_000 // hz
        results[str(page)] = row
    return {"model_only": True, "seed": SEED, "pages": results}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    out = parser.parse_args().output_dir
    report = run(out)
    evidence.atomic_write_text(out / "gpio8.json", evidence.canonical_json_text(report))
    for page, row in report["pages"].items():
        print(
            "Model only",
            page,
            row["period_us"],
            row["raw_bytes_per_second"],
            row["virtual_service"],
        )
