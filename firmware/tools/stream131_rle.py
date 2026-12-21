"""Matched, virtual-clock GPIO8 trials against the portable firmware."""

import hashlib
import random
import struct
import subprocess
import tempfile
import time
import zlib
from fractions import Fraction
from itertools import pairwise
from pathlib import Path

from thingdone_daq.protocol_v3 import V3FrameParser, decode_v3_block

from firmware.tools.stream131 import CHUNKS, COUNTS, FULL, SEED, chunks
from firmware.tools.stream131_cases import (
    DEFAULT_CELL,
    ROOT,
    case_settings,
    git,
    write_once,
)

RUNS = {"long": 1024, **{f"run-{n}": n for n in (2, 3, 4, 32)}}
PATTERNS = ("constant", *RUNS, "sparse", "alternating", "noise", "last-edge")
CLOCKS = {6: 8_000_000, 7: 12_000_000}


def pattern(name, start, count):
    """Generate only this span. Periodic sources stay in phase across pages."""
    if name == "constant":
        return b"\x5a" * count
    if name == "last-edge":
        return bytes(count - 1) + b"\xff"
    if name == "noise":
        return random.Random(SEED + start).randbytes(count)
    indices = range(start, start + count)
    if name == "sparse":
        return bytes(255 if i % 997 == 5 else 0 for i in indices)
    if name == "alternating":
        return bytes((i & 1) * 255 for i in indices)
    return bytes((i // RUNS[name]) & 255 for i in indices)


def independent(wire, sequence, position, expected, auto):
    """Literal v3 GPIO8 oracle. Never expand beyond the reference frame."""
    count = len(expected)
    if not 1 <= count <= FULL or not 61 <= len(wire) <= 4092:
        raise ValueError("frame bounds")
    if zlib.adler32(wire[:-4]) != int.from_bytes(wire[-4:], "little"):
        raise ValueError("Adler-32")
    header = struct.unpack_from("<IBBH HBB IIIII QI", wire)
    if header != (
        0xDEADBEEF,
        3,
        2,
        1 if sequence else 5,
        44,
        1,
        0,
        len(wire),
        len(wire) - 48,
        131,
        sequence,
        0,
        position,
        count,
    ):
        raise ValueError("frame identity, length or position")
    mode, width, reserved, decoded, runs = struct.unpack_from("<BBHII", wire, 44)
    body = wire[56:-4]
    if (width, reserved, decoded) != (1, 0, count) or mode not in (0, 1):
        raise ValueError("prefix")
    if mode:
        if not auto or len(body) >= count or len(body) != 3 * runs:
            raise ValueError("unprofitable or truncated RLE")
        out = bytearray()
        for length, value in struct.iter_unpack("<HB", body):
            if not length or length > count - len(out) or (out and value == out[-1]):
                raise ValueError("noncanonical or overflowing run")
            out.extend(bytes([value]) * length)
    else:
        if runs or len(body) != count:
            raise ValueError("RAW size")
        out = body
    transitions = sum(a != b for a, b in pairwise(expected))
    if out != expected or mode != int(auto and 3 * (transitions + 1) < count):
        raise ValueError("sample or selection mismatch")
    return mode, transitions


def compile_probe(dest):
    sources = (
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
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-DTHINGDAQ_EXPERIMENTAL_COMPOSITE_RATES=1",
            "-DTHINGDAQ_GPIO8_INDEX=1",
            "-DTHINGDAQ_GPIO8_RLE=1",
            "-Ifirmware/src",
            "firmware/tools/stream131_pipe.cpp",
            *(f"firmware/src/{s}.cpp" for s in sources),
            "-o",
            dest,
        ],
        cwd=ROOT,
        check=True,
    )


def trial(exe, page, name, auto, counts=COUNTS):
    hz = CLOCKS[page]
    settings = case_settings(
        dict(
            DEFAULT_CELL,
            source="synthetic",
            rate_profile=page,
            gpio_rate_hz=hz,
            codecs="compressed" if auto else "raw",
        )
    )
    parser = V3FrameParser()
    digest = hashlib.sha256()
    costs = {"framing": 0, "codec": 0, "promotion": 0, "verification": 0}
    total = position = encoded = peak = edges = 0
    previous = None
    started = time.perf_counter_ns()
    cpu = time.process_time_ns()
    with subprocess.Popen([exe], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        proc.stdin.write(settings.to_bytes())
        for seq, count in enumerate(counts):
            data = pattern(name, position, count)
            digest.update(data)
            proc.stdin.write(f"{count}\n".encode() + data)
            proc.stdin.flush()
            size, frame, codec, promotion, depth = map(
                int, proc.stdout.readline().split()
            )
            if not 61 <= size <= 4092:
                raise ValueError("invalid probe size")
            wire = proc.stdout.read(size)
            costs["framing"] += frame
            costs["codec"] += codec
            costs["promotion"] += promotion
            begin = time.perf_counter_ns()
            mode, changes = independent(wire, seq, position, data, auto)
            blocks = [
                decode_v3_block(f, settings)
                for part in chunks([wire], CHUNKS)
                for f in parser.feed(part)
            ]
            # Exact origin, period and count prove every timestamp in the frame.
            if (
                len(blocks) != 1
                or blocks[0].payload != data
                or blocks[0].first_time_seconds != Fraction(position, hz)
                or blocks[0].sample_period_seconds != Fraction(1, hz)
            ):
                raise ValueError("SDK data or timing mismatch")
            costs["verification"] += time.perf_counter_ns() - begin
            edges += changes + int(previous is not None and previous != data[0])
            previous = data[-1]
            peak = max(peak, depth)
            total += size
            encoded += mode
            position += count
        proc.stdin.write(b"0\n")
        proc.stdin.flush()
        counters = list(map(int, proc.stdout.readline().split()))
        if (
            proc.wait()
            or counters
            != [
                position,
                len(counts) if auto else 0,
                len(counts) - encoded if auto else 0,
                0,
                0,
            ]
            or parser.counters.buffered_bytes
            or parser.counters.corruption_events
        ):
            raise ValueError("probe counters or drain mismatch")
    cpu = time.process_time_ns() - cpu
    elapsed = time.perf_counter_ns() - started
    return {
        "source": "synthetic",
        "clock": "simulated",
        "hz": hz,
        "pattern": name,
        "policy": "RLE_AUTO" if auto else "RAW",
        "settings_hex": settings.to_bytes().hex(),
        "source_sha256": digest.hexdigest(),
        "logical_bytes": position,
        "wire_bytes": total,
        "virtual_seconds": str(Fraction(position, hz)),
        "transition_count": edges,
        "transition_density": edges / max(1, position - 1),
        "raw_frames": len(counts) - encoded,
        "rle_frames": encoded,
        "max_queue_pages": peak,
        "host_stage_ns": costs,
        "python_cpu_ns": cpu,
        "host_elapsed_ns": elapsed,
        "python_cpu_percent": 100 * cpu / elapsed,
    }


def matrix(args):
    rows = []
    scratch = ROOT / "benchmark-scratch"
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=scratch) as temp:
        exe = Path(temp) / "pipe"
        compile_probe(exe)
        for page in CLOCKS:
            for name in PATTERNS:
                raw, auto = (trial(exe, page, name, policy) for policy in (False, True))
                if (
                    raw["source_sha256"] != auto["source_sha256"]
                    or auto["wire_bytes"] > raw["wire_bytes"]
                ):
                    raise ValueError("unmatched comparison or expansion")
                rows.extend([raw, auto])
        bursts = sweep(exe)
        recheck = trial(exe, 7, "alternating", False)
        if recheck["wire_bytes"] != sum(COUNTS) + 60 * len(COUNTS):
            raise ValueError("post-overflow RAW control failed")
    write_once(
        args.output,
        {
            "revision": git("rev-parse", "HEAD"),
            "dirty": bool(git("status", "--porcelain")),
            "seed": SEED,
            "counts": COUNTS,
            "rows": rows,
            "bursts": bursts,
            "post_overflow_raw": recheck,
            "physical": "UNVERIFIED",
        },
    )
    print(f"{len(rows)} arms verified, {sum(r['logical_bytes'] for r in rows)} bytes")


def commands(sub):
    cmd = sub.add_parser(
        "rle-matrix", help="compare portable RAW and adaptive frames on a virtual clock"
    )
    cmd.add_argument("--output", type=Path, required=True)
    cmd.set_defaults(handler=matrix)


def predicted_seconds(usable_bytes, arrival, service):
    if None in (usable_bytes, arrival, service) or arrival <= service:
        return None
    return usable_bytes / (arrival - service)


def sweep(exe, service=3360):
    """Exercise real page ownership with a simulated continuously draining link."""
    hz = CLOCKS[7]
    period_us = FULL * 1_000_000 // hz
    settings = case_settings(
        dict(
            DEFAULT_CELL,
            source="synthetic",
            rate_profile=7,
            gpio_rate_hz=hz,
            codecs="compressed",
        )
    )
    points = []
    for recovery in (16, 128, 512):
        dense = 1
        while dense * FULL <= hz:
            output = subprocess.check_output(
                [exe, str(dense), str(recovery), str(service)],
                input=settings.to_bytes(),
            )
            lines = output.decode().splitlines()
            cycles = []
            for line in lines[:-1]:
                before, end, peak, after, drain, lost = map(int, line.split())
                cycles.append(
                    {
                        "before_pages": before,
                        "dense_end_pages": end,
                        "peak_pages": peak,
                        "after_pages": after,
                        "drain_us": drain * period_us if drain else None,
                        "cumulative_lost": lost,
                    }
                )
            wire, drops, resources, pages = map(int, lines[-1].split())
            if len(cycles) != 3 or (
                not drops and wire != 3 * dense * 4092 + (4 + 3 * recovery) * 63
            ):
                raise ValueError("burst conservation failed")
            points.append(
                {
                    "dense_frames": dense,
                    "dense_us": dense * period_us,
                    "recovery_us": recovery * period_us,
                    "high_clock_us": (4 + 3 * (recovery + dense)) * period_us,
                    "cycles": cycles,
                    "lost_items": drops,
                    "wire_bytes": wire,
                    "resource_drops": resources,
                }
            )
            if drops:
                break
            dense *= 2
    # Reserve one scratch page and one in-flight transfer. The estimate
    # ignores frame granularity and starting backlog, so compare cold bursts only.
    arrival = 4092 * hz / FULL
    link = service * hz / FULL
    usable = (pages - 2) * 4092
    return {
        "source": "simulated",
        "hz": hz,
        "packet_pages": pages,
        "assumed_service_Bps": link,
        "dense_Bps": arrival,
        "usable_wire_bytes": usable,
        "projected_seconds": predicted_seconds(usable, arrival, link),
        "measured_service_Bps": None,
        "physical_bound_seconds": None,
        "points": points,
    }


def validate_matrix(data, revision):
    """Recompute sample and frame totals independently before publication."""
    from itertools import groupby

    if (
        data["dirty"]
        or data["revision"] != revision
        or data["seed"] != SEED
        or tuple(data["counts"]) != COUNTS
        or data["physical"] != "UNVERIFIED"
    ):
        raise ValueError("unsealed RLE matrix")
    rows = data["rows"]
    expected = {
        (hz, name, p)
        for hz in CLOCKS.values()
        for name in PATTERNS
        for p in ("RAW", "RLE_AUTO")
    }
    if (
        len(rows) != len(expected)
        or {(r["hz"], r["pattern"], r["policy"]) for r in rows} != expected
    ):
        raise ValueError("incomplete RLE matrix")
    for row in [*rows, data["post_overflow_raw"]]:
        raw = encoded = position = wire = edges = 0
        digest = hashlib.sha256()
        previous = None
        for count in COUNTS:
            source = pattern(row["pattern"], position, count)
            digest.update(source)
            runs = sum(1 for _ in groupby(source))
            edges += runs - 1 + int(previous is not None and previous != source[0])
            previous = source[-1]
            use = row["policy"] == "RLE_AUTO" and runs * 3 < count
            encoded += use
            raw += not use
            wire += 60 + (runs * 3 if use else count)
            position += count
        settings = case_settings(
            dict(
                DEFAULT_CELL,
                source="synthetic",
                rate_profile=7 if row["hz"] == CLOCKS[7] else 6,
                gpio_rate_hz=row["hz"],
                codecs="compressed" if row["policy"] == "RLE_AUTO" else "raw",
            )
        )
        if (
            row["settings_hex"] != settings.to_bytes().hex()
            or row["source"] != "synthetic"
            or row["clock"] != "simulated"
            or row["source_sha256"] != digest.hexdigest()
            or row["logical_bytes"] != position
            or row["wire_bytes"] != wire
            or row["raw_frames"] != raw
            or row["rle_frames"] != encoded
            or row["transition_count"] != edges
            or row["transition_density"] != edges / (position - 1)
            or row["virtual_seconds"] != str(Fraction(position, row["hz"]))
        ):
            raise ValueError("RLE evidence differs from reference")
    post = data["post_overflow_raw"]
    if (post["policy"], post["hz"], post["pattern"]) != (
        "RAW",
        CLOCKS[7],
        "alternating",
    ):
        raise ValueError("missing RAW recheck")
    bursts = data["bursts"]
    if (
        bursts["hz"] != CLOCKS[7]
        or bursts["source"] != "simulated"
        or bursts["dense_Bps"] != 4092 * CLOCKS[7] / FULL
        or bursts["usable_wire_bytes"] != (bursts["packet_pages"] - 2) * 4092
        or bursts["measured_service_Bps"] is not None
        or bursts["physical_bound_seconds"] is not None
        or bursts["projected_seconds"]
        != predicted_seconds(
            bursts["usable_wire_bytes"],
            bursts["dense_Bps"],
            bursts["assumed_service_Bps"],
        )
    ):
        raise ValueError("invalid burst projection")
    groups = {}
    for point in bursts["points"]:
        group = groups.setdefault(point["recovery_us"], [])
        cycles = point["cycles"]
        if (
            len(cycles) != 3
            or point["dense_frames"] != 2 ** len(group)
            or point["dense_us"] != 336 * point["dense_frames"]
            or point["high_clock_us"]
            != 4 * 336 + 3 * (point["dense_us"] + point["recovery_us"])
            or cycles[-1]["cumulative_lost"] != point["lost_items"]
            or cycles[0]["before_pages"]
            or any(a["after_pages"] != b["before_pages"] for a, b in pairwise(cycles))
            or any(c["peak_pages"] > bursts["packet_pages"] for c in cycles)
            or (group and group[-1]["lost_items"])
        ):
            raise ValueError("invalid burst sweep")
        group.append(point)
    if set(groups) != {16 * 336, 128 * 336, 512 * 336} or any(
        not g[-1]["lost_items"] and 2 * g[-1]["dense_us"] <= 1_000_000
        for g in groups.values()
    ):
        raise ValueError("missing burst points")
    return groups
