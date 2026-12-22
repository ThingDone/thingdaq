"""Counterbalanced GPIO8 RAW experiments. Both arms use the indexed build."""

import fcntl
import os
from collections import defaultdict

from firmware.tests.rig_native_usb_benchmark import case_settings
from firmware.tools import stream131_campaign as campaign
from firmware.tools.stream131_cases import (
    DEFAULT_CELL,
    FLAGS,
    attempt_dir,
    digest,
    plan,
    write_once,
)
from firmware.tools.stream131_grade import fixture, save_grade

MODES = ("adler32", "zero")
RATES = ((6, 8000000), (7, 12000000))
WINDOWS = ((10, 1), (60, 1), (60, 2), (600, 1))


def match_key(case):
    """Strip only measured image identity, build resource usage and trailer choice."""
    mode = case["cell"]["checksum_mode"]
    flags = [*FLAGS, "--gpio8-index"] + (["--gpio8-zero"] if mode == "zero" else [])
    if (
        mode not in MODES
        or case["build_flags"] != flags
        or case_settings(case["cell"]).to_bytes().hex() != case["settings_hex"]
        or case["build"]["git_commit"] != case["branch_sha"]
    ):
        raise ValueError("invalid arm identity")
    return {
        **{
            k: v
            for k, v in case.items()
            if k
            not in (
                "case_id",
                "build",
                "memory",
                "irq_bytes",
                "settings_hex",
                "build_flags",
                "cell",
            )
        },
        "cell": {k: v for k, v in case["cell"].items() if k != "checksum_mode"},
    }


def matched(a, b):
    return (
        match_key(a) == match_key(b)
        and a["cell"]["checksum_mode"] != b["cell"]["checksum_mode"]
        and all(
            a["build"][k] != b["build"][k]
            for k in ("build_id", "hex_sha256", "manifest_sha256")
        )
    )


def schedule(paths, **host):
    for page, hz in RATES:
        arms = {
            mode: plan(
                "zero",
                paths[mode],
                cell=dict(
                    DEFAULT_CELL, rate_profile=page, gpio_rate_hz=hz, checksum_mode=mode
                ),
                **host,
            )
            for mode in MODES
        }
        for i, pair in enumerate(zip(*arms.values(), strict=True)):
            if (
                not matched(*pair)
                or (pair[0]["duration"], pair[0]["repetition"]) != WINDOWS[i]
            ):
                raise ValueError("unmatched GPIO8 geometry or experiment settings")
            yield pair[::-1] if i % 2 else pair


def paired(args):
    work = args.working
    paths = dict(zip(MODES, (args.manifest, args.zero_manifest), strict=True))
    work.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (work / "stream131.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        reason = campaign.prerequisites(args, tracking=True)
        if not reason:
            service = os.environ["FW_RIG_SERVICE"]
            previous = campaign.retained_jobs(work, service)
            campaign.check_recovery(previous, "zero")
            if not any(paths.values()):
                # Explicit status-only invocation, with no new schedule.
                return 0
            reason = campaign.prerequisites(args)
        if not all(paths.values()):
            raise ValueError("paired schedule requires both build manifests")
        host = {}
        if not reason:
            owner = campaign.assignment(work, service)
            cpus, _ = campaign.native.cpu_limit(service)
            host = {
                "board": digest(owner["hardware_serial"].encode()),
                "cpus": cpus,
                "serial": owner["original_serial"],
            }
        else:
            print("UNVERIFIED", reason)
        failed = set()
        for pair in list(schedule(paths, **host)):
            for case in pair:
                mode = case["cell"]["checksum_mode"]
                key = (mode, case["cell"]["rate_profile"])
                if key in failed:
                    continue
                if reason:
                    attempt = attempt_dir(work, case)
                    summary = fixture(case, reason)
                    write_once(attempt / "fixture.json", summary)
                    if save_grade(attempt, case, summary)["fixture_check"] != "PASS":
                        return 1
                else:
                    if (
                        case["case_id"] not in previous
                        and campaign.assignment(work, service) != owner
                    ):
                        raise ValueError("assignment changed")
                    attempt, summary = campaign.live_case(
                        work, case, service, owner, paths[mode], previous=previous
                    )
                    result = save_grade(attempt, case, summary)
                    if not result["recovered"]:
                        raise ValueError("unresolved restoration")
                    if result["delivery"] != "PASS":
                        failed.add(key)


def comparisons(rows):
    groups = defaultdict(dict)
    for row in rows:
        c = row["case"]
        key = c["cell"]["gpio_rate_hz"], c["duration"], c["repetition"]
        groups[key].setdefault(c["cell"]["checksum_mode"], []).append(row)
    results = []
    for _, hz in RATES:
        for duration, repeat in WINDOWS:
            arms = groups[hz, duration, repeat]
            entry = {
                "hz": hz,
                "duration": duration,
                "repetition": repeat,
                "order": list(
                    MODES[::-1] if WINDOWS.index((duration, repeat)) % 2 else MODES
                ),
                "status": "unmatched",
                "delta": None,
            }
            results.append(entry)
            if any(len(arms.get(mode, [])) != 1 for mode in MODES):
                continue
            a, b = (arms[mode][0] for mode in MODES)
            if (
                a["kind"] == "incomplete"
                or a["kind"] != b["kind"]
                or not matched(a["case"], b["case"])
            ):
                continue
            entry["status"] = "matched"
            if a["rankable"] and b["rankable"]:
                entry["delta"] = {
                    k: b["metrics"][k] - a["metrics"][k]
                    for k in ("cpu_percent", "gpio_items_s", "wire_MB_s")
                }
    return results


def corruption():
    """Compare identical sample edits against a separate deterministic reference."""

    from thingdone_daq.protocol_v3 import (
        V3ChecksumMismatchError,
        decode_v3_block,
        decode_v3_frame,
    )

    from firmware.tools import stream131 as lab

    reference = lab.source_bytes(0)
    sample = 17
    offset = lab.v3.HEADER_SIZE + lab.v3.DATA_PREFIX_BYTES + sample
    for zero in (False, True):
        wire = bytearray(lab.wire_frame(0, zero_gpio=zero))
        kw = {"zero_run": lab.RUN_ID if zero else None}
        settings = lab.SETTINGS.with_zero_gpio(zero)
        clean = decode_v3_block(decode_v3_frame(wire, **kw), settings, **kw)
        if clean.payload != reference or len(wire) != 4092:
            raise ValueError("bad reference")
        wire[offset] ^= 1
        try:
            block = decode_v3_block(decode_v3_frame(wire, **kw), settings, **kw)
        except V3ChecksumMismatchError:
            if zero:
                raise
            continue
        if not zero or [
            i
            for i, (x, y) in enumerate(zip(reference, block.payload, strict=True))
            if x != y
        ] != [sample]:
            raise ValueError("wrong corruption result")
    return {
        "changed_sample": sample,
        "wire_offset": offset,
        "expected": reference[sample],
        "observed": block.payload[sample],
        "adler32": "rejected",
        "zero": "accepted",
        "wire_bytes": len(wire),
    }


def summarize(rows):
    pairs = comparisons(rows)
    rates = []
    for _, hz in RATES:
        repeats = [
            p["delta"]
            for p in pairs
            if p["hz"] == hz and p["duration"] == 60 and p["delta"]
        ]
        rates.append(
            {
                "hz": hz,
                "trailer_bytes_per_second": hz * 4 / 4032,
                "eligible_repeats": len(repeats),
                "repeat_range": {
                    key: [min(r[key] for r in repeats), max(r[key] for r in repeats)]
                    for key in repeats[0]
                }
                if len(repeats) == 2
                else None,
            }
        )
    return {
        "pairs": pairs,
        "rates": rates,
        "corruption": corruption(),
        "firmware_checksum_cycles": None,
        "builds": {
            r["case"]["cell"]["checksum_mode"]: r["case"]["build"] for r in rows
        },
    }


def details(report):
    summary = report["zero"]
    flip = summary["corruption"]
    lines = [
        "Keep Adler-32 enabled. Removing the scan saves no wire bytes and permits silent corruption. A throughput benefit would need independent hardware evidence and a separate way to check payloads.",
        "",
        "## Wire cost and integrity",
        "",
        "Both builds use the same source revision, 600 MHz CPU clock, PIT timing, DMA layout and frame-tail Composite USB. Each RAW frame carries 4,032 samples in 4,092 bytes including the same four trailer bytes. A 37-sample tail occupies 97 bytes in either mode. The target discards unfinished capture batches at STOP.",
        "",
        f"At wire offset {flip['wire_offset']}, toggling bit 0 changed sample {flip['changed_sample']} from `0x{flip['expected']:02x}` to `0x{flip['observed']:02x}`. Adler rejected the frame. Zero mode accepted the altered byte with the original sequence and item count. An independent byte comparison exposed the mismatch. Both modes detected a missing frame and truncation.",
        "",
        "The portable C++ probe counted one checksum dispatch on ordinary data and zero on marked data, including reused buffers. Dispatch counts do not measure CPU savings. USB cycle counters cover transport work only.",
        "",
        "## Paired windows",
        "",
        "A selects Adler-32 and B requests marked zero trailers. The plan uses a 480 Mb/s link, eight 16 KiB transfers, 64 KiB host reads and 5 s warmup. Each rate uses AB for the screen, BA then AB for the repeats and BA for the soak. The next higher PIT setting lacks a proven rearm interval.",
        "",
        "| MS/s | Trailer B/s per arm | Eligible 60 s pairs | Host CPU Δ (pp) | Delivery Δ (samples/s) | Wire Δ (MB/s) |",
        "|---:|---:|---:|---:|---:|---:|",
    ]
    for rate in summary["rates"]:
        spans = rate["repeat_range"]
        cells = [
            f"{spans[k][0]:.4g} to {spans[k][1]:.4g}" if spans else "—"
            for k in ("cpu_percent", "gpio_items_s", "wire_MB_s")
        ]
        lines.append(
            f"| {rate['hz'] // 1000000} | {rate['trailer_bytes_per_second']:,.1f} | {rate['eligible_repeats']} | "
            + " | ".join(cells)
            + " |"
        )
    unmatched = sum(p["status"] != "matched" for p in summary["pairs"])
    matching = (
        f"{unmatched} planned pairs were unmatched."
        if unmatched
        else "All eight planned pairs matched."
    )
    lines += [
        "",
        f"{matching} Ranges show the minimum and maximum paired differences (zero minus Adler). A dash means the two repeats lack eligible measurements.",
    ]
    if not any(p["delta"] for p in summary["pairs"]):
        lines += [
            "",
            "**Physical delivery and byte fidelity remain UNVERIFIED.** No measured CPU margin, sustained rate change or repeat variability is available. Simulated counter values in the JSON exercise grading only.",
        ]
    lines += ["", "## Build identities", ""]
    for mode, build in summary["builds"].items():
        lines += [
            f"- {mode} `{build['build_id']}` at `{build['git_commit']}`",
            f"  - HEX SHA-256 `{build['hex_sha256']}`",
            f"  - Manifest SHA-256 `{build['manifest_sha256']}`",
        ]
    lines += [
        "",
        "Set `ADLER` and `ZERO` to the respective build manifests. The paired command uses fixtures when rig admission is unavailable.",
        "",
    ]
    return lines
