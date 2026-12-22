"""Paired portable GPIO2 captures and bounded SDK decode timings."""

import hashlib
import subprocess
import tempfile
import time
import tracemalloc
from fractions import Fraction
from pathlib import Path

from thingdone_daq.protocol_v3 import (
    V3FrameParser,
    decode_data_payload,
    decode_v3_block,
)

from firmware.tests.rig_native_usb_benchmark import case_settings
from firmware.tools.stream131 import CHUNKS, FULL, SEED, chunks, source_bytes, v3
from firmware.tools.stream131_cases import DEFAULT_CELL, ROOT, git, write_once


def compile_probe(dest, *, flexio4=False):
    sources = (
        "gpio_batch_packer",
        "gpio_raw_capture",
        "packet_buffer_pipeline",
        "rle_encoder",
        "usb_transport",
        "statistics",
        "protocol",
        "checksum",
    )
    subprocess.run(
        [
            "g++",
            "-std=c++17",
            "-O3",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-DTHINGDAQ_EXPERIMENTAL_COMPOSITE_RATES=1",
            "-DTHINGDAQ_GPIO8_INDEX=1",
            "-DTHINGDAQ_GPIO4_PACKED=1",
            *(
                ["-DTHINGDAQ_FLEXIO4=1", "-DTHINGDAQ_CARRIER_REV_C=0"]
                if flexio4
                else []
            ),
            "-Ifirmware/src",
            "firmware/tools/stream131_gpio4.cpp",
            *(f"firmware/src/{s}.cpp" for s in sources),
            "-o",
            dest,
        ],
        cwd=ROOT,
        check=True,
    )


def benchmark(payload, loops=2048):
    def decode():
        return decode_data_payload(v3.FrameKind.GPIO_DATA, payload, FULL)

    tracemalloc.start()
    try:
        for _ in range(128):
            decode()
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    start = time.perf_counter_ns()
    for _ in range(loops):
        decode()
    elapsed = time.perf_counter_ns() - start
    return {
        "decode_peak_bytes": peak,
        "decode_snapshots_s": FULL * loops * 10**9 // elapsed,
        "iterations": loops,
    }


def compare(exe, page, hz):
    samples = b"".join(source_bytes(i) for i in range(3))
    projection = bytes(v >> 4 for v in samples)
    rows = []
    for width, expected in ((8, samples), (4, projection)):
        settings = case_settings(
            dict(
                DEFAULT_CELL,
                source="synthetic",
                width=width,
                rate_profile=page,
                gpio_rate_hz=hz,
            )
        )
        result = subprocess.run(
            [exe], input=settings.to_bytes() + samples, capture_output=True, check=True
        )
        costs = [tuple(map(int, row.split())) for row in result.stderr.splitlines()]
        parser = V3FrameParser()
        count = frames = 0
        for part in chunks([result.stdout], CHUNKS):
            for frame in parser.feed(part):
                block = decode_v3_block(frame, settings)
                if (
                    block.first_sample_index != count
                    or block.sequence != frames
                    or block.first_time_seconds != Fraction(count, hz)
                    or block.sample_period_seconds != Fraction(1, hz)
                    or block.payload != expected[count : count + FULL]
                ):
                    raise ValueError("GPIO projection or sample position mismatch")
                count += block.item_count
                frames += 1
        if (
            count != len(expected)
            or frames != len(costs)
            or parser.counters.corruption_events
            or parser.counters.buffered_bytes
        ):
            raise ValueError("incomplete or corrupt replay")
        wire = len(result.stdout)
        rows.append(
            dict(
                width=width,
                hz=hz,
                samples=count,
                frames=frames,
                wire_bytes=wire,
                wire_sha256=hashlib.sha256(result.stdout).hexdigest(),
                dma_bytes_s=4 * hz,
                useful_bits_s=width * hz,
                framing_bytes=60 * frames,
                page_occupancy=wire / (4096 * frames),
                packer_target_cycles=None,
                host_pack_ns=sum(x for x, _ in costs),
                peak_pages=max(y for _, y in costs),
                **benchmark(frame.payload),
            )
        )
    return rows


def run(args):
    with tempfile.TemporaryDirectory(dir=args.output.parent) as work:
        exe = Path(work) / "gpio4"
        compile_probe(exe)
        rows = [
            row
            for page, hz in [(6, 8000000), (7, 12000000)]
            for row in compare(exe, page, hz)
        ]
        write_once(
            args.output,
            {
                "seed": SEED,
                "revision": git("rev-parse", "HEAD"),
                "kind": "synthetic",
                "rows": rows,
            },
        )


def validate_pairs(data, revision):
    """Recreate exact frame bytes independently of the C++ capture probe."""
    from thingdone_daq.protocol_v3 import encode_gpio_payload, encode_v3_frame

    if (
        data["revision"] != revision
        or data["kind"] != "synthetic"
        or data["seed"] != SEED
        or len(data["rows"]) != 4
    ):
        raise ValueError("unexpected GPIO4 replay source")
    for row, (hz, width) in zip(
        data["rows"],
        ((hz, w) for hz in (8000000, 12000000) for w in (8, 4)),
        strict=True,
    ):
        digest = hashlib.sha256()
        size = 0
        for i in range(3):
            samples = source_bytes(i)
            if width == 4:
                samples = bytes(v >> 4 for v in samples)
            wire = encode_v3_frame(
                v3.FrameKind.GPIO_DATA,
                encode_gpio_payload(
                    samples, width_bits=width, policy=v3.GpioPolicy.RAW
                ),
                flags=v3.FrameFlag.SYNTHETIC
                | (v3.FrameFlag.EPOCH_START if not i else v3.FrameFlag(0)),
                run_id=131,
                sequence=i,
                first_sample_ticks=i * FULL,
                item_count=FULL,
            )
            digest.update(wire)
            size += len(wire)
        if (
            row["width"] != width
            or row["hz"] != hz
            or row["dma_bytes_s"] != 4 * hz
            or row["frames"] != 3
            or row["samples"] != 3 * FULL
            or row["framing_bytes"] != 180
            or row["wire_bytes"] != size
            or row["wire_sha256"] != digest.hexdigest()
            or row["page_occupancy"] != size / (3 * 4096)
            or row["peak_pages"] != 1
            or row["useful_bits_s"] != hz * width
            or row["packer_target_cycles"] is not None
            or row["iterations"] != 2048
            or row["decode_snapshots_s"] <= 0
            or row["host_pack_ns"] <= 0
            or not 0 < row["decode_peak_bytes"] < 65536
        ):
            raise ValueError("GPIO4 paired replay differs from independent reference")


def report_pairs(data, revision):
    """Keep the private replay intact and publish explicit snapshot counts."""
    validate_pairs(data, revision)
    rows = []
    for row in data["rows"]:
        summary = row.copy()
        summary["snapshot_count"] = summary.pop("samples")
        rows.append(summary)
    return dict(data, rows=rows)


def details(report):
    first = report["attempts"][0]["case"]
    build = first["build"]
    lines = [
        "## Paired GPIO2 replay",
        "",
        f"Tested `{first['branch_sha']}` with `{build['build_id']}`. The direct-input build uses a 600 MHz CPU, GPIO2 PSR DMA, RAW policies and Adler-32. ADC and auxiliary inputs are off. The comparison uses the same seed (1221), source words and exact START-relative positions for both widths.",
        "",
        "Each arm passed 12,096 snapshots through portable C++ and the incremental SDK parser. The four lanes matched the upper four bits of every GPIO8 snapshot. Packing loses D6–D9. D10–D13 use GPIO2 bits 0, 2, 1, 3. The D13 LED may load the signal.",
        "",
        "Full frames fell from 4,092 to 2,076 bytes including 60 bytes of framing, a 49.27% reduction. Each still occupies one 4,096-byte page. DMA reads a 32-bit word per sample. The 4,048-word raw buffer and the 4,032-snapshot contract rule out a doubled batch.",
        "",
        "The first four rate columns use the configured clock. Wire size and occupancy come from serialized frames. Host packing time covers three frames. Decode rates time only the Python payload decoder over 2,048 iterations.",
        "",
        "| Width | Target MS/s per pin | Useful Mbit/s | DMA MB/s | Wire MB/s | Page used | Host pack µs | Decode MS/s | Peak traced B |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in report["gpio4"]["rows"]:
        lines.append(
            f"| {r['width']} | {r['hz'] / 1e6:g} | {r['useful_bits_s'] / 1e6:g} | {r['dma_bytes_s'] / 1e6:g} | {r['wire_bytes'] * r['hz'] / r['snapshot_count'] / 1e6:.4f} | {r['page_occupancy']:.2%} | {r['host_pack_ns'] / 1000:.2f} | {r['decode_snapshots_s'] / 1e6:.1f} | {r['decode_peak_bytes']} |"
        )
    lines += [
        "",
        f"Paired evidence SHA-256 `{report['pairs_sha256']}`.",
        "",
        "## Delivery and limits",
        "",
    ]
    eligible = [r for r in report["attempts"] if r["rankable"]]
    for row in eligible:
        m = row["metrics"]
        lines.append(
            f"- {row['attempt']} delivered {m['gpio_items_s']:,.0f} snapshots/s per pin and {m['useful_bits_s']:,.0f} useful bits/s."
        )
    if not eligible:
        lines += [
            "**Physical delivery, cadence, pin order and limiting stage are UNVERIFIED.** The offline host paid an unpacking cost. Target packer cycles, USB service and acquisition headroom require live evidence. An independent stimulus is required to detect swapped pins or missed triggers. Keep GPIO4 experimental.",
            "",
        ]
    lines += [
        f"HEX SHA-256 `{build['hex_sha256']}`. Manifest SHA-256 `{build['manifest_sha256']}`.",
        "",
        "Windows use a 5 s warmup and eight 16 KiB transfers. The 24 MHz PIT admits 8 and 12 MS/s. Higher rates lack an exact supported divider with a proven rearm interval.",
        "",
    ]
    return lines
