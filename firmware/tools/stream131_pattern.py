"""Phase 09 virtual-time campaign with a separate, register-level replay."""

import argparse
import json
import struct
import subprocess
import tempfile
import zlib
from itertools import chain, cycle, islice, repeat
from pathlib import Path

from thingdone_daq._generated import protocol_v3_constants as c
from thingdone_daq.models_v3 import decode_v3_response
from thingdone_daq.protocol_v3 import decode_v3_block, decode_v3_frame, encode_v3_frame
from thingdone_daq.simulator_v3 import SimulatedV3Device

from firmware.tests.rig_native_usb_benchmark import case_settings
from firmware.tools.stream131_campaign import prerequisites
from firmware.tools.stream131_cases import (
    ROOT,
    attempt_dir,
    fingerprint,
    load_json_object,
    plan,
    write_once,
)
from firmware.tools.stream131_grade import fixture, save_grade
from firmware.tools.stream131_static import CELL

# Declare before observing any traces. External tests require a resolved
# START marker, four samples per interval and exact states outside edge bands.
TOLERANCE = {
    "period_ns": 1000,
    "edge_error_ns": 50,
    "phase_error_ns": 125,
    "state_errors": 0,
}
PROGRAMS = {
    "off": (0, 1, []),
    "walk": (0, 0, [(16, 1 << i) for i in range(8)]),
    "long": (128, 0, [(1000003, 1), (2000011, 255)]),
    "every": (0, 0, [(1, 85), (1, 170)]),
    "finite": (0, 2, [(10, 1), (5, 5), (20, 0)]),
    "indefinite": (15, 0, [(10, 1), (5, 5), (20, 0)]),
}


def compile_peer(path):
    subprocess.run(
        [
            "g++",
            "-O3",
            "-std=c++17",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-DTHINGDAQ_PATTERN=1",
            "-DTHINGDAQ_STATIC_BANK=1",
            "-DTHINGDAQ_EXPERIMENTAL_COMPOSITE_RATES=1",
            "-DTHINGDAQ_RELEASE_FIXED_1MHZ=1",
            "-Ifirmware/src",
            "-Ifirmware/tests/fakes/teensy40",
            "firmware/tests/static_bank_test.cpp",
            *(
                f"firmware/src/{name}.cpp"
                for name in ("statistics", "protocol", "checksum")
            ),
            "-o",
            path,
        ],
        check=True,
        cwd=ROOT,
    )
    return path


def registers(peer, program, ticks, mode=0):
    idle, plays, segments = program
    inputs = [ticks, plays, idle, mode, len(segments), *chain.from_iterable(segments)]
    text = subprocess.check_output(
        [peer, "trace"], input=" ".join(map(str, inputs)), text=True
    )
    if text == "denied":
        return None
    n, held, completion, fault, digest = json.loads(text)
    return {
        "emitted": n,
        "held": held,
        "completion": completion,
        "fault": fault,
        "fnv64": f"{digest:016x}",
    }


def oracle(program, ticks):
    idle, plays, segments = program
    total = sum(duration for duration, _ in segments)
    if plays:
        ticks = min(ticks, total * plays)
    # Cycle the compact list, not its expanded values.
    states = chain.from_iterable(
        repeat(state, duration) for duration, state in cycle(segments)
    )
    trace = [[8 * i, state] for i, state in enumerate(islice(states, min(ticks, 4096)))]
    last = idle
    if ticks:
        offset = (ticks - 1) % total
        for duration, state in segments:
            if offset < duration:
                last = state
                break
            offset -= duration
    return trace, {
        "emitted": ticks,
        "held": last,
        "completion": 8 * ticks if ticks and ticks == total * plays else 0,
        "fault": 0,
    }


def simulate(program, ticks, *, fault=0):
    peer = SimulatedV3Device(pattern=True, experimental_rates=True)
    seq = 0

    def send(kind, body=b""):
        nonlocal seq
        seq += 1
        (wire,) = peer.receive(encode_v3_frame(kind, body, request_id=seq))
        reply = decode_v3_response(decode_v3_frame(wire))
        if not reply.ok:
            raise ValueError(reply)
        return reply.value

    def pattern(*args):
        return send(
            c.CommandKind.PATTERN, struct.pack(c.PATTERN_REQUEST_STRUCT_FORMAT, *args)
        )

    settings = case_settings(CELL)
    send(c.CommandKind.CONFIGURE, settings.to_bytes())
    idle, plays, segments = program
    if segments:
        size = sum(n for n, _ in segments)
        status = pattern(1, idle, len(segments), 1, 1, size, plays)
        raw = struct.pack("<IBHII", 1, idle, len(segments), size, plays)
        for i, (n, value) in enumerate(segments):
            status = pattern(2, value, i, status.ticket, 1, n, 0)
            raw += struct.pack("<IB", n, value)
        status = pattern(3, 0, 0, status.ticket, 1, zlib.adler32(raw), 0)
        pattern(4, 0, 0, status.ticket, 1, 1, 0)
    send(c.CommandKind.START)
    decoded = {"adc": 0, "gpio": 0}
    for _ in range(2):
        frame = decode_v3_frame(peer.next_data_frame())
        block = decode_v3_block(frame, settings)
        decoded["adc" if frame.header.kind == c.FrameKind.ADC_DATA else "gpio"] += (
            block.item_count
        )
    # Advance the same hardware epoch without polling the host. The trace
    # prefix and the final sample are checked separately from input fixtures.
    peer.playback.advance(peer, ticks)
    if fault:
        peer.inject_pattern_fault(fault)
    send(c.CommandKind.STOP)
    status = pattern(0, 0, 0, 0, 0, 0, 0)
    trace = [list(row) for row in peer.playback.trace]
    end = pattern(5, 0, 0, status.ticket, status.generation, 0, 0)
    return {
        "trace": trace,
        "emitted": status.emitted,
        "held": status.latch,
        "completion": status.completion,
        "fault": status.fault,
        "direction": status.direction,
        "released": end.direction == 0,
        "decoded_prefix": decoded,
        "arm_requests": int(bool(segments)),
    }


def check(case, record):
    name = case["pattern"]
    program = PROGRAMS[name]
    ticks = (case["duration"] + case["warmup"]) * 1000000
    trace, expected = oracle(program, ticks)
    sim = record["simulator"]
    reg = record["registers"]
    if (
        sim["trace"] != trace
        or not sim["released"]
        or sim["direction"] != 255 * bool(trace)
        or sim["arm_requests"] != int(bool(trace))
        or sim["decoded_prefix"] != {"adc": 1008, "gpio": 4032}
        or any(sim[k] != v for k, v in expected.items())
        or (trace and (not reg or any(reg[k] != v for k, v in expected.items())))
        or (not trace and reg is not None)
    ):
        raise ValueError("pattern trace or STOP mismatch")
    return dict(
        **expected,
        simulated_ticks_checked=len(trace),
        register_ticks_checked=expected["emitted"],
        arm_requests=sim["arm_requests"],
        released=True,
        decoded_prefix=sim["decoded_prefix"],
        trace_sha256=fingerprint(trace),
        register_fnv64=reg["fnv64"] if reg else None,
    )


def cases(manifest):
    usb = load_json_object(manifest)["usb_profile"]
    if not usb.get("pattern") or usb.get("static_bank") != [0, 0]:
        raise ValueError("offline replay requires a no-drive pattern image")
    base = plan("pattern", manifest, cell=CELL)
    for name, program in PROGRAMS.items():
        for template in base + (
            [dict(base[0], duration=600)] if name == "every" else []
        ):
            spec = dict(
                template,
                pattern=name,
                program=program,
                tolerance=TOLERANCE,
                build_flags=[
                    *template["build_flags"],
                    "--carrier",
                    "bare",
                    "--static-bank",
                    "0",
                    "0",
                    "--pattern",
                ],
            )
            del spec["case_id"]
            yield dict(spec, case_id=fingerprint(spec))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--working", required=True, type=Path)
    args = parser.parse_args()
    args.live = True
    reason = prerequisites(args) or "no physical pattern observer bound to this image"
    rows = list(cases(args.manifest))
    write_once(args.working / "pattern-plan.json", {"cases": rows, "reason": reason})
    with tempfile.TemporaryDirectory(dir=ROOT / "benchmark-scratch") as tmp:
        peer = compile_peer(Path(tmp) / "peer")
        for case in rows:
            path = attempt_dir(args.working, case)
            program = case["program"]
            ticks = (case["duration"] + case["warmup"]) * 1000000
            summary = fixture(case, reason)
            record = {
                "simulator": simulate(program, ticks),
                "registers": registers(peer, program, ticks) if program[2] else None,
            }
            summary["evidence"][0]["raw"]["pattern"] = record
            write_once(path / "fixture.json", summary)
            if save_grade(path, case, summary)["fixture_check"] != "PASS":
                raise ValueError("offline screen failed")
        stress = PROGRAMS["every"]
        probes = {}
        for name, ticks, mode in [
            ("stall", 2000000, 0),
            ("underrun", 3072, 1),
            ("dma", 2049, 2),
            ("acquisition", 3333, 3),
            ("restart", 12289, 0),
        ]:
            sim = simulate(stress, ticks, fault=mode)
            reg = registers(peer, stress, ticks, mode)
            trace, expected = oracle(stress, ticks)
            expected["fault"] = mode
            if (
                sim["trace"] != trace
                or not sim["released"]
                or any(sim[k] != v or reg[k] != v for k, v in expected.items())
            ):
                raise ValueError("negative probe mismatch")
            probes[name] = {"registers": reg, "simulator": sim}
        write_once(args.working / "pattern-probes.json", probes)


if __name__ == "__main__":
    main()
