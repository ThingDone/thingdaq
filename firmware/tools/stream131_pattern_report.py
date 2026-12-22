"""Bind the offline pattern report to the retained builds, plan and replays."""

import argparse
from pathlib import Path

from firmware.tools.stream131_build import inspect_build
from firmware.tools.stream131_cases import (
    fingerprint,
    image,
    load_json_object,
    sha256_file,
    write_once,
)
from firmware.tools.stream131_pattern import (
    CELL,
    PROBES,
    PROGRAMS,
    TOLERANCE,
    check_trace,
)


def build_record(path, revision, enabled):
    m, identity = image(path, "composite")
    checked = inspect_build(path)
    inspection = path.with_name("inspection.json")
    usb = m["usb_profile"]
    if (
        identity["git_commit"] != revision
        or load_json_object(inspection)
        != dict(checked, kind="candidate", commit=revision)
        or bool(usb.get("pattern")) != enabled
        or usb.get("static_bank") != ([0, 0] if enabled else None)
    ):
        raise ValueError("unexpected pattern comparison build")
    binary = m["binary_inspection"]
    return {
        "build_id": identity["build_id"],
        "sha256": {
            name: sha256_file(path.with_name(name))
            for name in (
                "build-manifest.json",
                "inspection.json",
                "firmware.ino.elf",
                "firmware.ino.hex",
                "firmware.ino.map",
            )
        },
        "memory": checked["memory"],
        "pattern": usb.get("pattern"),
        "usb_irq_bytes": checked["irq_bytes"],
        "pages": binary["packet_buffers"]["total_frames"],
        "combined": next(
            row
            for row in binary["experimental_capture_budgets"]["layouts"]
            if (row["rate_profile"], row["gpio_width_bits"], row["stream_mask"])
            == (0, 8, 3)
        ),
    }


def index(working, plan, builds, *, pending=()):
    attempts = []
    for case in plan["cases"]:
        ident = case["case_id"]
        if ident != fingerprint({k: v for k, v in case.items() if k != "case_id"}):
            raise ValueError("invalid plan identity")
        (path,) = (
            p
            for p in (working / "runs/pattern" / ident).glob("attempt-*")
            if (ident, p.name) not in pending
        )
        if not path.resolve().is_relative_to(working.resolve()):
            raise ValueError("redirected attempt")
        attempts.append(
            {
                "case_id": ident,
                "attempt": path.name,
                "hashes": {
                    name: sha256_file(path / name)
                    for name in ("case.json", "fixture.json", "grade.json")
                },
            }
        )
    return {
        "tested_sha": plan["cases"][0]["branch_sha"],
        "reason": plan["reason"],
        "plan_sha256": sha256_file(working / "pattern-plan.json"),
        "probes_sha256": sha256_file(working / "pattern-probes.json"),
        "attempts": attempts,
        "builds": builds,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--working", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--ordinary", type=Path, required=True)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    plan = load_json_object(args.working / "pattern-plan.json")
    revision = plan["cases"][0]["branch_sha"]
    record = index(
        args.working,
        plan,
        {
            "pattern": build_record(args.manifest, revision, True),
            "ordinary": build_record(args.ordinary, revision, False),
        },
    )
    dest = args.working / "pattern-evidence.json"
    if args.check:
        if load_json_object(dest) != record:
            raise ValueError("pattern evidence index drift")
    else:
        write_once(dest, record)


def checked_probes(path):
    probes = load_json_object(path)
    if probes.keys() != PROBES.keys():
        raise ValueError("unexpected probe set")
    return {
        name: check_trace(PROGRAMS["every"], ticks, probes[name], mode)
        for name, (ticks, mode) in PROBES.items()
    }


def add_results(working, report):
    """An interrupted replay can predate the probes and sealed index."""
    source = working / "pattern-evidence.json"
    plan_path = working / "pattern-plan.json"
    probes_path = working / "pattern-probes.json"
    schedule = [
        (name, duration, rep)
        for name in PROGRAMS
        for duration, rep in [(10, 1), (60, 1), (60, 2), (600, 1)]
        if duration != 600 or name == "every"
    ]
    report.update(
        physical="UNVERIFIED",
        commands=[
            "python -m firmware.tools.stream131 build --pattern --static-bank 0 0",
            "python -m firmware.tools.stream131 build",
            'python -m firmware.tools.stream131_pattern --working "$WORKING" --manifest "$MANIFEST"',
            'python -m firmware.tools.stream131_pattern_report --working "$WORKING" --manifest "$MANIFEST" --ordinary "$ORDINARY"',
            'python -m firmware.tools.stream131 report --experiment pattern --working "$WORKING"',
        ],
    )
    if report["recommendation"] == "adopt":
        report["recommendation"] = "defer"

    def window(case):
        return case["pattern"], case["duration"], case["repetition"]

    pending = set()
    rows = {}
    for row in report["attempts"]:
        case = row["case"]
        if (
            window(case) not in schedule
            or case["cell"] != CELL
            or case["warmup"] != 5
            or fingerprint(case.get("program"))
            != fingerprint(PROGRAMS[case["pattern"]])
            or case.get("tolerance") != TOLERANCE
        ):
            raise ValueError("inconsistent pattern window")
        if row["kind"] == "incomplete":
            pending.add((row["case_id"], row["attempt"]))
        elif row["kind"] != "simulation" or row["case_id"] in rows:
            raise ValueError("expected unique simulated pattern windows")
        else:
            rows[row["case_id"]] = row

    missing = set(schedule) - {window(r["case"]) for r in rows.values()}
    if pending or missing:
        report["missing_windows"] = len(missing)
    if missing and not source.exists() and not source.is_symlink():
        if plan_path.exists() or plan_path.is_symlink():
            plan = load_json_object(plan_path)
            if [window(c) for c in plan["cases"]] != schedule or any(
                r["case"] not in plan["cases"]
                or r.get("reason", plan["reason"]) != plan["reason"]
                for r in report["attempts"]
            ):
                raise ValueError("changed pattern plan")
            report["plan_sha256"] = sha256_file(plan_path)
        if probes_path.exists() or probes_path.is_symlink():
            report["probes"] = checked_probes(probes_path)
            report["probes_sha256"] = sha256_file(probes_path)
        return

    # A supplied index always binds every original attempt and probe. A
    # subsequent interrupted retry must not hide missing or changed evidence.
    plan = load_json_object(plan_path)
    saved = load_json_object(source)
    builds = saved["builds"]
    cases = plan["cases"]
    if (
        [window(c) for c in cases] != schedule
        or set(rows) != {c["case_id"] for c in cases}
        or any(r["case"] not in cases for r in report["attempts"])
        or index(working, plan, builds, pending=pending) != saved
    ):
        raise ValueError("changed pattern evidence")
    candidate = builds["pattern"]
    for c in cases:
        row = rows[c["case_id"]]
        if (
            c != row["case"]
            or row["kind"] != "simulation"
            or row["fixture_check"] != "PASS"
            or row["rankable"]
            or row["reason"] != plan["reason"]
            or c["branch_sha"] != saved["tested_sha"]
            or c["build"]
            != {
                "build_id": candidate["build_id"],
                "git_commit": saved["tested_sha"],
                "manifest_sha256": candidate["sha256"]["build-manifest.json"],
                "hex_sha256": candidate["sha256"]["firmware.ino.hex"],
            }
        ):
            raise ValueError("inconsistent pattern window")
    if not pending:
        report["attempts"] = [rows[c["case_id"]] for c in cases]
    report.update(
        builds=builds,
        evidence_index_sha256=sha256_file(source),
        plan_sha256=saved["plan_sha256"],
        probes_sha256=saved["probes_sha256"],
        probes=checked_probes(probes_path),
    )


if __name__ == "__main__":
    main()


def markdown(report):
    rows = report["attempts"]
    first = rows[0]["case"]
    metrics = [r["metrics"]["pattern"] for r in rows]
    ticks = sum(p["register_ticks_checked"] for p in metrics)
    prefix = sum(p["simulated_ticks_checked"] for p in metrics)
    builds = report["builds"]
    p = builds["pattern"]["pattern"]
    lines = [
        f"""---
type: report
title: Preloaded D16–D23 patterns during combined acquisition
created: {report["created"]}
tags: [stream131, gpio, dma, usb]
related: ['[[static]]', '[[output_idea]]', '[[protocol-v3]]', '[[hardware-safety]]']
---

# Preloaded D16–D23 patterns during combined acquisition

**Recommendation — {report["recommendation"]}.** Physical performance is **UNVERIFIED**.
The campaign ran offline because there was {rows[0]["reason"]}. No flash, drive,
rig job or recovery took place. The clean pattern image has zero board and
fixture IDs. It cannot arm a physical bank. The extension defaults off.

## What preloading buys

The [[static]] simulator took 1.105 ms median and 1.130 ms p95 over 27 host
writes. Here two one-microsecond segments alternate 0x55 and 0xAA for
605 million steps in the longest replay with one ARM and no per-edge host
transactions. This demonstrates the scheduling benefit proposed in
[[output_idea]]. Neither simulation measures physical latency.

Under [[protocol-v3]], two slots each hold {p["segments"]:,} segments. Each duration and
the entire cycle must fit 1–4,294,967,295 µs. An idle byte sets the prior state.
Repeat 1 plays once, N plays N times and 0 runs until STOP. Finite duration
times eight must fit an unsigned 64-bit timestamp. COMMIT checks the generation,
segment order, count, duration and checksum before replacing the active slot.

## Linked budgets

| Build | ITCM B | Locals B | Heap B | USB IRQ B | Packet pages | Empty pool ms |
|---|---:|---:|---:|---:|---:|---:|"""
    ]
    for name, b in builds.items():
        m = b["memory"]
        lines.append(
            f"| {name} `{b['build_id']}` | {m['ram1']['code_bytes']:,} | {m['ram1']['free_for_locals_bytes']:,} | {m['ram2']['free_for_heap_bytes']:,} | {b['usb_irq_bytes']} | {b['pages']} | {b['combined']['empty_packet_pool_capacity_us'] / 1000:.3f} |"
        )
    lines.append(f"""
Two diagnostic builds used 33,272 and 33,016 ITCM bytes. A second 32 KiB
bank left just 256 bytes for locals. Moving cold paths including synthetic work
to flash restored the stack floor. The estimated pattern IRQ uses {p["irq_estimate_bytes"]} B
against a 256 B budget. These estimates cannot establish worst-case nesting.

Reserving 16 KiB each from DTCM and OCRAM costs eight 4 KiB packet pages.
At 8 MB/s of RAW payload, 4,032 bytes per page gives 4.032 ms less buffering.
This is a capacity bound. Concurrent USB service and stalls remain unmeasured.

PIT1 feeds ADC_ETC and XBARA1 output 1. DMAMUX 31 and eDMA channel 3
are exclusive with GPIO16. The {p["blocks"]} × {p["words"]:,} cache-flushed toggle words
require one refill per 1,024 µs on average, or 614,400 shared cycles at
600 MHz. GPIO service also recurs every 604,800 cycles. Output adds at
least 2 million bus beats/s to the 12 million input floor. Arbitration,
refill deadlines and interrupt latency need hardware measurement at full rate.

## Offline acquisition and waveform coverage

The target is 1 MHz output with RAW D6–D13 at 4 MS/s and both ADCs at
1 MS/s each. USB geometry is eight 16 KiB transfers and 64 KiB reads.
The independent C++ observer compared the fake GPIO1 latch against a
separate pin map and segment loop on all **{ticks:,}** emitted ticks.
The simulator checked **{prefix:,}** samples across bounded prefixes
(up to 4,096 per run) plus final state and count. Each attempt decoded one
simulated frame of 1,008 ADC pairs and one of 4,032 GPIO samples.

All full-run input counters, rates, CPU and drain metrics in the JSON are
constructed fixtures. They reconcile four snapshots per pair, zero dropped
frames or items and empty queues through STOP. Physical loss, delivery,
edge order, phase, jitter and held levels remain UNVERIFIED.

Windows exclude 5 s warmup. Emissions include warmup. Input totals include
warmup and a constructed STOP tail of 32 ADC pairs and 128 GPIO samples.
Walk advances one bit every 16 µs. Long holds 0x01 for 1,000,003 µs then
0xFF for 2,000,011 µs. Finite and indefinite use 10/5/20 µs at 0x01/05/00.
Finite ends after two plays at timestamp 560 while capture continues.

| Program | Window s | Rep | Emitted | Held | ADC pairs | GPIO samples | Attempt |
|---|---:|---:|---:|---:|---:|---:|---|""")
    for r, v in zip(rows, metrics, strict=True):
        c = r["case"]
        held = f"0x{v['held']:02X}" if v["arm_requests"] else "inputs"
        lines.append(
            f"| {c['pattern']} | {c['duration']} | {c['repetition']} | {v['emitted']:,} | {held} | {r['totals']['adc']['items']['decoded']:,} | {r['totals']['gpio']['items']['decoded']:,} | {r['attempt']} |"
        )
    lines.append("""
## Separate every-tick probes

| Probe | Emitted | Held | Fault | Released |
|---|---:|---:|---:|---|""")
    for name, v in report["probes"].items():
        lines.append(
            f"| {name} | {v['emitted']:,} | 0x{v['held']:02X} | {v['fault']} | {v['released']} |"
        )
    lines.append(f"""
Stall skips host polling with healthy refill. It does not model USB saturation.
With refill suppressed the ring stops after three blocks. STOP and faults
disable triggers before retiring DMA and reading the actual latch. CLEAR
returns the pins to inputs. After each register replay the same peer rejected
a stale completion and emitted a fresh one-tick program. Lease loss releases
the bank. Reconnect requires explicit upload and ARM. Reset and power loss
carry no hold guarantee.

Before adoption, require a bound bare board and protected or isolated loads
under [[hardware-safety]]. Match an independent trace to START and check
four GPIO samples per interval, a 1,000 ns period, ±50 ns edge error,
±125 ns phase error and zero state errors outside edge bands. Repeat the
full schedule with the same inputs and measure USB stalls and drain.

## Evidence

Tested source `{first["branch_sha"]}` against release `{first["baseline_sha"]}`.
The [JSON report](pattern.json) includes build hashes, flags, settings,
SDK and runner identities, per-stream accounting and unranked verdicts.

| Attempt | Case ID | Fixture SHA-256 |
|---|---|---|""")
    for row in rows:
        lines.append(
            f"| {row['attempt']} | `{row['case_id']}` | `{row['evidence_sha256']}` |"
        )
    lines.append("""
## Reproduction

Use the tested source for the first three commands in a fresh WORKING directory.
Set MANIFEST and ORDINARY to the first and second build manifest paths respectively.
Use the report revision for the last two commands. With retained artifacts append
`--check` to each of the last two commands to verify the index and report pair.

```bash""")
    return "\n".join([*lines, *report["commands"], "```", ""])
