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
from firmware.tools.stream131_cases import DEFAULT_CELL, git, write_once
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
        "pins": PSR["pins_by_bit"],
        "max_samples": FULL,
        "max_encoded_sample_bytes": FULL // 2,
        "backend": (FLEX if flex else PSR)["backend"],
    }
    if flex:
        profile.update(lane_pins=FLEX["lane_pins"], snapshots_per_request=batch)
    else:
        profile.update(gpio2_bits=PSR["gpio2_bits"])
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
