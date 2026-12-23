"""Offline ThingDAQ 1.4.0 preview of the v3 GPIO8 wire codec."""

import argparse
import random
import shlex
import subprocess
from dataclasses import asdict, replace
from datetime import datetime, timezone
from itertools import cycle, pairwise
from pathlib import Path

from thingdone_daq._generated import protocol_v3_constants as c
from thingdone_daq.models_v3 import V3Rate, V3Settings
from thingdone_daq.protocol_v3 import (
    V3FrameParser,
    decode_v3_block,
    encode_gpio_payload,
    encode_v3_frame,
)

from firmware.tools import experiment_evidence as evidence

FAULTS = ("none", "drop", "corrupt", "truncate")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--fault", choices=FAULTS, default="none")
    return parser.parse_args(argv)


FULL = 4032
SEED = 140
PINS = tuple(range(6, 14))
CHUNKS = (1, 3, 43, 14, 509, 2, 1024, 3071, 5)
PATTERNS = {
    "constant": b"\x5a" * FULL,
    "walking": bytes(1 << i for i in range(8)) * (FULL // 8),
    "long": bytes(i // 1008 for i in range(FULL)),
    "triples": bytes((i // 3) % 256 for i in range(FULL)),
    "alternating": b"\x00\xff" * (FULL // 2),
    "noise": random.Random(SEED).randbytes(FULL),
    "tail": bytes(36) + b"\xff",
}


def settings(page, policy):
    rate = V3Rate.for_profile(c.RateProfile(page))
    return replace(
        V3Settings.defaults(),
        stream_mask=c.StreamMask.GPIO,
        source=c.Source.SYNTHETIC,
        checksum_algorithm=c.ChecksumAlgorithm.ADLER32,
        cpu_profile=c.CpuProfile.CPU_600MHZ,
        rate_profile=rate.rate_profile,
        gpio_sample_rate_hz=rate.gpio_sample_rate_hz,
        gpio_width_bits=8,
        aux_bank_mode=c.AuxBankMode.DISABLED,
        gpio_policy=policy,
        adc_policy=c.AdcPolicy.RAW,
    )


RUNS = {
    "raw": (1401, settings(0, c.GpioPolicy.RAW)),
    "adaptive": (1402, settings(0, c.GpioPolicy.RLE_AUTO)),
    "control": (1403, settings(6, c.GpioPolicy.RAW)),
}


def flags(seq):
    return c.FrameFlag.SYNTHETIC | (c.FrameFlag.EPOCH_START if seq == 0 else 0)


def encode_run(run_id, config):
    period = V3Rate.for_profile(config.rate_profile).gpio_sample_period_ticks
    frames = []
    tick = 0
    for seq, samples in enumerate(PATTERNS.values()):
        payload = encode_gpio_payload(samples, width_bits=8, policy=config.gpio_policy)
        frames.append(
            encode_v3_frame(
                c.FrameKind.GPIO_DATA,
                payload,
                flags=flags(seq),
                run_id=run_id,
                sequence=seq,
                first_sample_ticks=tick,
                item_count=len(samples),
            )
        )
        tick += len(samples) * period
    return frames


def transmit(frames, fault):
    frames = frames.copy()
    middle = len(frames) // 2
    if fault == "drop":
        del frames[middle]
    elif fault == "corrupt":
        damaged = bytearray(frames[middle])
        damaged[c.HEADER_SIZE + c.DATA_PREFIX_BYTES] ^= 1
        frames[middle] = bytes(damaged)
    elif fault == "truncate":
        frames[-1] = frames[-1][:-1]
    elif fault != "none":
        raise ValueError(fault)
    return b"".join(frames)


def chunks(data, sizes):
    if not sizes or min(sizes) <= 0:
        raise ValueError("positive chunk sizes required")
    offset = 0
    for size in cycle(sizes):
        if offset >= len(data):
            break
        yield data[offset : offset + size]
        offset += size


def verify(run_id, config, data, sizes=CHUNKS):
    parser = V3FrameParser()
    period = c.TIMESTAMP_HZ // config.gpio_sample_rate_hz
    rows = []
    start = 0
    for seq, (name, source) in enumerate(PATTERNS.items()):
        rows.append(
            {
                "sequence": seq,
                "pattern": name,
                "start": start,
                "stop": start + len(source),
                "error": "missing frame",
            }
        )
        start += len(source)

    next_seq = samples = accepted = 0
    lanes = []
    for chunk in chunks(data, sizes):
        for frame in parser.feed(chunk):
            seq = frame.header.sequence
            if not next_seq <= seq < len(rows):
                rows[min(next_seq, len(rows) - 1)]["sequence_error"] = (
                    f"unexpected sequence {seq}"
                )
                continue
            next_seq = seq + 1
            row = rows[seq]
            source = PATTERNS[row["pattern"]]
            runs = 1 + sum(a != b for a, b in pairwise(source))
            rle = config.gpio_policy == c.GpioPolicy.RLE_AUTO and 3 * runs < len(source)
            expected = c.Encoding.GPIO_RLE if rle else c.Encoding.RAW
            try:
                block = decode_v3_block(frame, config)
            except ValueError as exc:
                row["error"] = str(exc)
                continue
            samples += block.item_count
            accepted += block.wire_bytes
            if (
                block.run_id != run_id
                or block.flags != flags(seq)
                or block.pins_by_bit != PINS
                or block.item_count != len(source)
                or block.sample_period_ticks != period
                or block.first_sample_ticks != row["start"] * period
                or block.end_tick_exclusive != row["stop"] * period
            ):
                row["error"] = "metadata mismatch"
            elif frame.payload[0] != expected or block.wire_bytes != 60 + (
                3 * runs if rle else len(source)
            ):
                row["error"] = "codec or cost mismatch"
            elif block.payload != source:
                row["error"] = "sample mismatch"
            else:
                row["error"] = None
                if row["pattern"] == "walking":
                    for bit, pin in enumerate(PINS):
                        values = block.channel(pin)[:24]
                        if values != tuple(bool(x & (1 << bit)) for x in source[:24]):
                            row["error"] = "pin mismatch"
                        lanes.append(
                            f"D{pin:<2} " + "".join("#" if v else "." for v in values)
                        )

    for row in rows:
        row["error"] = row.pop("sequence_error", row["error"])
    counters = parser.counters
    if counters.buffered_bytes:
        rows[-1]["error"] = "incomplete EOF"
    if counters.checksum_errors:
        for row in rows:
            if row["error"] == "missing frame":
                row["error"] = "checksum mismatch"
                break
    if not any(r["error"] for r in rows) and (
        counters.corruption_events
        or counters.resynchronizations
        or counters.bytes_discarded
        or counters.frames_decoded != len(rows)
        or counters.bytes_received != accepted
        or samples != start
    ):
        rows[-1]["error"] = "parser or count mismatch"
    return {
        "run_id": run_id,
        "settings": asdict(config),
        "period_ticks": period,
        "samples": samples,
        "expected_samples": start,
        "parser": asdict(counters),
        "waveform": lanes,
        "frames": rows,
    }


def replay(fault):
    results = {}
    for name, (run_id, config) in RUNS.items():
        frames = encode_run(run_id, config)
        data = transmit(frames, fault if name == "adaptive" else "none")
        result = verify(run_id, config, data)
        for row, wire in zip(result["frames"], frames, strict=True):
            row["wire_bytes"] = len(wire)
            row["codec"] = c.Encoding(wire[c.HEADER_SIZE]).name
        results[name] = result
    return results


def report(args):
    runs = replay(args.fault)
    errors = [
        f"{name} seq {r['sequence']} [{r['start']}, {r['stop']}): {r['error']}"
        for name, run in runs.items()
        for r in run["frames"]
        if r["error"]
    ]
    table = []
    for raw, auto, control in zip(
        *(run["frames"] for run in runs.values()), strict=True
    ):
        saved = raw["wire_bytes"] - auto["wire_bytes"]
        table.append(
            {
                "pattern": raw["pattern"],
                "raw": raw["wire_bytes"],
                "adaptive": auto["wire_bytes"],
                "codec": auto["codec"],
                "saved": saved,
                "percent": round(100 * saved / raw["wire_bytes"], 2),
                "faults": sum(bool(r["error"]) for r in (raw, auto, control)),
            }
        )
    commit = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=evidence.REPOSITORY_ROOT, text=True
    ).strip()
    return {
        "created": datetime.now(timezone.utc).date().isoformat(),
        "commit": commit,
        "command": shlex.join(
            [
                "python",
                "-m",
                "firmware.tools.release140_replay",
                "--fault",
                args.fault,
                "--output-dir",
                str(args.output_dir),
            ]
        ),
        "fault": args.fault,
        "fault_run": "adaptive",
        "seed": SEED,
        "timestamp_hz": c.TIMESTAMP_HZ,
        "runs": runs,
        "comparison": table,
        "errors": errors,
        "projected_raw_MB_per_s": {
            str(rate): round(rate * (FULL + 60) / FULL, 6) for rate in (8, 12)
        },
        "offline_verdict": "FAIL" if errors else "PASS",
        "physical_verdict": "UNVERIFIED",
        "new_rates_enabled": False,
    }


def summary(data):
    lines = [
        f"Offline {data['offline_verdict']} | Physical UNVERIFIED | No new rates enabled",
        f"Adaptive fault {data['fault']} | Walking bit (# high, . low)",
        *data["runs"]["adaptive"]["waveform"],
        "Encoded bytes before injection (triples tie selects RAW)",
        "Pattern       RAW  AUTO     Saved    Codec Faults",
    ]
    for r in data["comparison"]:
        lines.append(
            f"{r['pattern']:<12} {r['raw']:4} {r['adaptive']:5} "
            f"{r['percent']:8.2f}% {r['codec']:>8} {r['faults']:4}"
        )
    for name in RUNS:
        run = data["runs"][name]
        p = run["parser"]
        lines.append(
            f"{name} {run['samples']}/{run['expected_samples']} samples, "
            f"{p['bytes_received']} B received, {p['checksum_errors']} checksum errors, "
            f"{p['resynchronizations']} resyncs, {p['buffered_bytes']} B pending"
        )
    for rate in ("8", "12"):
        cost = data["projected_raw_MB_per_s"][rate]
        lines.append(f"Projected full-frame RAW at {rate} MS/s = {cost:.6f} MB/s")
    return "\n".join(lines + data["errors"])


def markdown(data):
    return f"""---
type: report
title: ThingDAQ 1.4.0 GPIO8 replay
created: {data["created"]}
tags: [gpio8, replay, v3]
related: ['[[protocol-v3]]', '[[release-1.3.1]]']
---

# ThingDAQ 1.4.0 GPIO8 replay

Host-only [[protocol-v3]] codec preview against the [[release-1.3.1]] baseline.
Commit `{data["commit"]}`, noise seed {data["seed"]}.
Synthetic GPIO8 only, CPU 600 MHz, auxiliary disabled, ADC policy RAW, Adler-32.
Page 0 compares RAW and RLE_AUTO at 4 MS/s (2 ticks per sample).
Page 6 controls with RAW at 8 MS/s (1 tick per sample). Timestamp clock 8 MHz.

```bash
{data["command"]}
```

```text
{summary(data)}
```
"""


def main(argv=None):
    args = parse_args(argv)
    data = report(args)
    print(summary(data))
    for filename, contents in (
        ("replay.json", evidence.canonical_json_text(data)),
        ("replay.md", markdown(data)),
    ):
        path = args.output_dir / filename
        evidence.atomic_write_text(path, contents)
        print(path.resolve())
    return int(bool(data["errors"]))


if __name__ == "__main__":
    raise SystemExit(main())
