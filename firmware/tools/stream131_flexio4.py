"""Matched GPIO2 and FlexIO2 capture budgets and portable word replay."""

import hashlib
import struct
import subprocess
import tempfile
from fractions import Fraction
from pathlib import Path

from thingdone_daq.protocol_v3 import (
    V3FrameParser,
    decode_v3_block,
    encode_gpio_payload,
    encode_v3_frame,
)

from firmware.tests.rig_native_usb_benchmark import case_settings
from firmware.tools.build_firmware import V3_CONTRACT
from firmware.tools.stream131 import CHUNKS, FULL, SEED, chunks, source_bytes, v3
from firmware.tools.stream131_cases import DEFAULT_CELL, fingerprint, git, write_once
from firmware.tools.stream131_gpio4 import compile_probe

FLEX = V3_CONTRACT["flexio4_research"]
PSR = V3_CONTRACT["gpio4_research"]


def capture(page, flex):
    row = next((r for r in FLEX["rates"] if r["page"] == page), None)
    if not row or (not flex and page not in PSR["pages"]):
        raise ValueError("ineligible capture page")
    hz = row["hz"]
    batch = FLEX["snapshots_per_request"] if flex else 1
    requests = hz // batch
    profile = {
        "pins": PSR["pins_by_bit"].copy(),
        "max_samples": FULL,
        "max_encoded_sample_bytes": FULL // 2,
        "backend": (FLEX if flex else PSR)["backend"],
    }
    if flex:
        profile.update(lane_pins=FLEX["lane_pins"].copy(), snapshots_per_request=batch)
    else:
        profile.update(gpio2_bits=PSR["gpio2_bits"].copy())
    return {
        "profile": profile,
        "hz": hz,
        "samples_per_request": batch,
        "gpio_dma_requests_per_second": requests,
        "raw_dma_bytes_per_second": 4 * requests,
        "minimum_dma_bus_beats_per_second": 2 * requests,
        "gpio_dma_words_per_block_per_bank": FULL // batch,
        "clock": {
            "gpio_capture_id": (FLEX if flex else PSR)["capability_id"],
            "gpio_capture_root_hz": row["root_hz"] if flex else 24_000_000,
            "gpio_capture_compare": row["timcmp"] if flex else 24_000_000 // hz - 1,
        },
    }


def valid_clock(status, spec):
    """The planner may reuse any legal existing exact PLL3 root."""
    root = status.get("gpio_capture_root_hz")
    cmp = status.get("gpio_capture_compare")
    if any(type(status.get(k)) is not int for k in spec["clock"]):
        return False
    if spec["samples_per_request"] == 1:
        return all(status[k] == v for k, v in spec["clock"].items())
    return (
        status["gpio_capture_id"] == FLEX["capability_id"]
        and 0 < root <= 120_000_000
        and cmp >> 8 == 15
        and root == 2 * ((cmp & 255) + 1) * spec["hz"]
        and any(
            root * i * j == FLEX["pll_hz"] for i in range(1, 9) for j in range(1, 9)
        )
    )


def dma_input(samples, flex):
    """Drive physical lane values. The partial model register is MSB aligned."""
    lanes = [
        sum(((v >> (pin - 10)) & 1) << i for i, pin in enumerate(FLEX["lane_pins"]))
        for v in samples
    ]
    words = lanes
    if flex:
        words = []
        for start in range(0, len(lanes), 8):
            shift = 0
            for lane in lanes[start : start + 8]:
                shift = (shift >> 4) | (lane << 28)
            words.append(shift)
    return struct.pack(f"<H{len(words)}I", len(samples), *words)


def reference(blocks):
    frames = []
    index = 0
    for seq, values in enumerate(blocks):
        frames.append(
            encode_v3_frame(
                v3.FrameKind.GPIO_DATA,
                encode_gpio_payload(values, width_bits=4, policy=v3.GpioPolicy.RAW),
                flags=v3.FrameFlag.SYNTHETIC
                | (v3.FrameFlag.EPOCH_START if not seq else v3.FrameFlag(0)),
                run_id=131,
                sequence=seq,
                first_sample_ticks=index,
                item_count=len(values),
            )
        )
        index += len(values)
    return b"".join(frames)


def replay(exe, page, flex, blocks):
    spec = capture(page, flex)
    hz = spec["hz"]
    settings = case_settings(
        dict(
            DEFAULT_CELL,
            source="synthetic",
            width=4,
            rate_profile=page,
            gpio_rate_hz=hz,
        )
    )
    raw = b"".join(dma_input(b, flex) for b in blocks)
    result = subprocess.run(
        [exe, "words"], input=settings.to_bytes() + raw, check=True, capture_output=True
    )
    if result.stdout != reference(blocks):
        raise ValueError("capture differs from packed wire reference")
    parser = V3FrameParser()
    index = seq = 0
    for part in chunks([result.stdout], CHUNKS):
        for frame in parser.feed(part):
            block = decode_v3_block(frame, settings)
            if (
                block.sequence != seq
                or block.payload != blocks[seq]
                or block.first_time_seconds != Fraction(index, hz)
                or block.exact_sample_seconds(-1)
                != Fraction(index + len(blocks[seq]) - 1, hz)
            ):
                raise ValueError("sample or time mismatch")
            seq += 1
            index += block.item_count
    if (
        seq != len(blocks)
        or parser.counters.buffered_bytes
        or parser.counters.corruption_events
    ):
        raise ValueError("incomplete replay")
    return result.stdout


def pairs(revision, executables=None):
    blocks = [bytes(x >> 4 for x in source_bytes(i)) for i in range(4)]
    rows = []
    for rate in FLEX["rates"]:
        page = rate["page"]
        for flex in (False, True):
            if not flex and page not in PSR["pages"]:
                continue
            spec = capture(page, flex)
            wire = (
                replay(executables[flex], page, flex, blocks)
                if executables
                else reference(blocks)
            )
            rows.append(
                dict(
                    page=page,
                    **spec,
                    frames=len(blocks),
                    samples=sum(map(len, blocks)),
                    wire_bytes=len(wire),
                    wire_sha256=hashlib.sha256(wire).hexdigest(),
                    dma_order=FLEX["dma_order"] if flex else "PSR_one_snapshot",
                    dma_sha256=hashlib.sha256(
                        b"".join(dma_input(b, flex) for b in blocks)
                    ).hexdigest(),
                )
            )
    return {"kind": "synthetic", "seed": SEED, "revision": revision, "rows": rows}


def run(args):
    with tempfile.TemporaryDirectory(dir=args.output.parent) as d:
        executables = {False: Path(d) / "psr", True: Path(d) / "flexio"}
        for flex, exe in executables.items():
            compile_probe(exe, flexio4=flex)
        write_once(args.output, pairs(git("rev-parse", "HEAD"), executables))


def validate_campaign(rows, data, *, allow_partial=False):
    """Bind the replay to the tested images and check the common controls."""
    revision = rows[0]["case"]["branch_sha"]
    if data is None and not allow_partial:
        raise ValueError("missing FlexIO4 replay")
    if data is not None and fingerprint(data) != fingerprint(pairs(revision)):
        raise ValueError("FlexIO4 replay mismatch")
    builds = {}
    controls = set()
    for row in rows:
        case = row["case"]
        flags = case["build_flags"]
        flex = "--flexio4" in flags
        page = case["cell"]["rate_profile"]
        spec = capture(page, flex)
        cell = dict(DEFAULT_CELL, width=4, rate_profile=page, gpio_rate_hz=spec["hz"])
        build = case["build"]
        if (
            case["branch_sha"] != revision
            or build["git_commit"] != revision
            or builds.setdefault(flex, build) != build
            or fingerprint(case["capture"]) != fingerprint(spec)
            or case["cell"] != cell
            or case["settings_hex"] != case_settings(cell).to_bytes().hex()
            or case["warmup"] != 5
        ):
            raise ValueError("inconsistent FlexIO4 capture")
        controls.add(
            fingerprint(
                {
                    "flags": [flag for flag in flags if flag != "--flexio4"],
                    **{
                        k: case[k]
                        for k in (
                            "board",
                            "stimulus",
                            "cpus",
                            "transport",
                            "read_size",
                            "in_transfers",
                            "transfer_bytes",
                        )
                    },
                }
            )
        )
    if (
        len(controls) != 1
        or (not allow_partial and len(builds) != 2)
        or len({b["manifest_sha256"] for b in builds.values()}) != len(builds)
    ):
        raise ValueError("unmatched FlexIO4 controls or images")


def backend(case):
    return "FlexIO2" if case["capture"]["samples_per_request"] == 8 else "GPIO2"


def details(report):
    data = report["flexio4"]
    cases = {backend(r["case"]): r["case"] for r in report["attempts"]}
    lines = [
        "FlexIO2 exceeded the confirmed GPIO2 delivery rate under matched controls."
        if report["recommendation"] == "adopt"
        else "Keep GPIO2 as the default. FlexIO2 needs an independently clocked four-lane pattern and a lossless rig comparison before promotion.",
        "",
        "## Capture and transfer budget",
        "",
        "On bare Teensy 4.0, FlexIO2 lanes 0–3 read D10/D12/D11/D13. Swap bits 1 and 2 to restore D10/D11/D12/D13. SHIFTBUF3 presents the oldest nibble first in bits 3–0. Shifter 3 uses DMAMUX source 65 and eDMA channel 2.",
        "",
        "Projected exact clocks use PIT LDVAL or FlexIO2 TIMCMP with the preferred root. An existing shared root must divide exactly. CPU figures give the entire 600 MHz cycle budget per snapshot. Wire demand counts 2,076 bytes per 4,032 snapshots against nominal 480 Mbit/s USB before link overhead.",
        "",
        "| Capture | MS/s | Root MHz | Compare | Requests/sample | DMA MB/s | Cycles/sample | Wire MB/s | USB demand |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for spec in data["rows"]:
        clock = spec["clock"]
        batch = spec["samples_per_request"]
        rate = spec["hz"] / 1e6
        wire = rate * (FULL // 2 + 60) / FULL
        lines.append(
            f"| {'GPIO2' if batch == 1 else 'FlexIO2'} | {rate:g} | {clock['gpio_capture_root_hz'] / 1e6:g} | "
            f"0x{clock['gpio_capture_compare']:04X} | 1/{batch} | {spec['raw_dma_bytes_per_second'] / 1e6:g} | "
            f"{600 / rate:g} | {wire:.2f} | {wire / 60:.2%} |"
        )
    lines += [
        "",
        "The 24 MHz PIT has no integral divisor for 16 or 20 MS/s. Its 24 MS/s zero reload lacks a qualified rearm path. GPIO2 admits only 8 and 12 MS/s here. FlexIO2 rejects 32 MS/s because 480 / (2 × 32) = 7.5 requires a fractional divider.",
        "",
        "At both common rates, FlexIO2 reduces DMA requests and raw bytes by **87.5%** (504 versus 4,032 words per frame). Minimum bus traffic is twice the listed DMA volume for read plus write. Descriptor fetches, cache maintenance and CPU expansion cost extra. Both use the same 2,016 sample bytes and 60 framing bytes per full frame. Both fill 50.68% of a 4 KiB page. Wire savings are zero.",
        "",
        "## Evidence and bounds",
        "",
        f"Tested revision `{data['revision']}`. Both arms use GPIO-only RAW, ADC off, Adler-32 and eight 16 KiB USB reads in flight. Each window follows a 5 s warmup.",
        "",
    ]
    for name, case in sorted(cases.items()):
        memory = case["memory"]
        lower = report["delivery_lower_bound_hz"][name]
        bound = f"{lower / 1e6:g} MS/s" if lower else "UNVERIFIED"
        lines.append(
            f"- {name} `{case['build']['build_id']}` has {memory['ram1']['free_for_locals_bytes']:,} B for locals, "
            f"{memory['ram2']['free_for_heap_bytes']:,} B for heap and {case['irq_bytes']}/256 B USB IRQ. Confirmed delivery lower bound is {bound}."
        )
    lines += [
        "",
        f"The C++ packer and SDK agreed on {data['rows'][0]['sample_count']:,} synthetic snapshots per case across all seven profiles. The final 37 snapshots exercise a modeled partial word. Target STOP waits for a whole word.",
        "",
    ]
    if all(r["kind"] == "simulation" for r in report["attempts"]):
        lines += [
            "No authorized board assignment was available. The 10 s screen, two 60 s repeats and 600 s window at each setting are simulations. The fixture injects 50% host CPU utilization. No physical pass or failure bound, CPU usage, throughput gain or limiting stage was measured. Timing, lane order, STOP gating and signal integrity remain UNVERIFIED.",
            "",
        ]
    lines += [
        "For a fresh replay use the tested revision and an empty WORKING directory. Set MANIFEST to each admitted build and CELL to its case’s cell JSON. Repeat plan and run for pages 6–7 with GPIO2 and 6–10 with FlexIO2. Use the report revision for the final render and check.",
        "",
    ]
    return lines
