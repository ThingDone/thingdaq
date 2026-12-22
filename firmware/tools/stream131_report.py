"""Regenerate a sanitized report from every saved attempt, without rig access."""

import re
from fractions import Fraction
from pathlib import Path

from firmware.tools import experiment_evidence as evidence
from firmware.tools.stream131_cases import (
    BASE,
    CONTROL,
    ROOT,
    fingerprint,
    git,
    load_json_object,
    native_args,
    settings_for,
    sha256_file,
    slug,
)
from firmware.tools.stream131_grade import fixture, grade

RESULTS = ROOT / "doc/results/experiments/stream131"
RECEIPTS = {
    "job/submission.json": ("agent_name", "submission_tag"),
    "job/start.json": ("test_id", "job_id"),
}


def sealed_request(path, case):
    from firmware.tools.stream131_campaign import verify_job

    job = path / "job"
    proof = load_json_object(job / "provenance.json")
    if load_json_object(path / "seal.json") != {
        "case_id": case["case_id"],
        "provenance": sha256_file(job / "provenance.json"),
    }:
        raise ValueError("unrelated job")
    return verify_job(job, case, proof["service"])


def read_attempt(path, experiment):
    case = load_json_object(path / "case.json")
    ident = case.pop("case_id")
    if (
        ident != path.parent.name
        or ident != fingerprint(case)
        or case["experiment"] != experiment
        or case["schema_version"] != 1
        or case["baseline_sha"] != BASE
        or not re.fullmatch("[a-f0-9]{40}", case["branch_sha"])
        or case["sdk_tree"] != git("rev-parse", case["branch_sha"] + ":daq_api/src")
        or case["runner_tree"]
        != git("rev-parse", case["branch_sha"] + ":firmware/tools")
        or case["worker_blob"]
        != git(
            "rev-parse",
            case["branch_sha"] + ":firmware/tests/rig_native_usb_benchmark.py",
        )
    ):
        raise ValueError("case identity mismatch")
    if experiment == "control" and (
        case["build"] != CONTROL
        or settings_for(case["cell"], None).to_bytes().hex() != case["settings_hex"]
    ):
        raise ValueError("changed release control")
    case["case_id"] = ident
    simulated = (path / "fixture.json").exists()
    source = path / ("fixture.json" if simulated else "job/summary.json")
    row = {"case": case, "attempt": path.name, "native_arguments": native_args(case)}
    if not source.exists():
        if (path / "grade.json").exists():
            raise ValueError("graded evidence removed")
        if (path / "seal.json").exists():
            row["request_sha256"] = sealed_request(path, case)
        receipts = {}
        for filename, (field, key) in RECEIPTS.items():
            receipt = path / filename
            if receipt.is_file():
                row[key] = load_json_object(receipt)[field]
                receipts[filename] = sha256_file(receipt)
        return dict(
            row,
            case_id=ident,
            kind="incomplete",
            delivery="UNVERIFIED",
            cadence="UNVERIFIED",
            pin_values="UNVERIFIED",
            rankable=False,
            missing=["completed evidence"],
            failures=[],
            evidence_sha256=sha256_file(path / "case.json"),
            receipt_sha256=receipts,
        )
    summary = load_json_object(source)
    if simulated:
        if (path / "job").exists() or summary != fixture(
            case, summary["fixture_reason"]
        ):
            raise ValueError("fixture changed")
        row.update(kind="simulation", reason=summary["fixture_reason"])
    else:
        request = sealed_request(path, case)
        receipt = load_json_object(path / "job/start.json")
        if summary["test_id"] != receipt["test_id"] or any(
            r["request_sha256"] != request for r in summary["evidence"]
        ):
            raise ValueError("unrelated job")
        row.update(
            kind="synthetic" if case["stimulus"] == "synthetic" else "physical",
            job_id=summary["test_id"],
            request_sha256=request,
        )
    record = dict(
        case_id=ident, evidence_sha256=sha256_file(source), **grade(case, summary)
    )
    if record != load_json_object(path / "grade.json"):
        raise ValueError("evidence or grade changed")
    return {**row, **record}


def packed_replay(report, working, profiles, required):
    """Allow an interrupted schedule to predate the portable replay."""
    experiment = report["experiment"]
    planned = {(profile, window) for profile in profiles for window in required}
    completed = set()
    for row in report["attempts"]:
        case = row["case"]
        cell = case["cell"]
        arm = (
            "--flexio4" in case["build_flags"]
            if experiment == "flexio4"
            else cell["width"]
        )
        key = ((arm, cell["rate_profile"]), (case["duration"], case["repetition"]))
        if key not in planned:
            raise ValueError("unexpected packed window")
        if row["kind"] != "incomplete":
            completed.add(key)
    path = working / f"{experiment}-pairs.json"
    if planned != completed:
        report["missing_windows"] = len(planned - completed)
        if report["recommendation"] == "adopt":
            report["recommendation"] = "defer"
        if not path.exists() and not path.is_symlink():
            return None
    data = load_json_object(path)
    report["pairs_sha256"] = sha256_file(path)
    return data


def collect(working, experiment):
    root = working / "runs" / slug(experiment)
    rows = []
    for path in root.glob("*/attempt-*"):
        if not path.resolve().is_relative_to(working.resolve()) or not re.fullmatch(
            "attempt-[a-z0-9_]+", path.name
        ):
            raise ValueError("unsafe evidence path")
        rows.append(read_attempt(path, experiment))
    if not rows:
        raise ValueError("no saved attempts")
    rows.sort(
        key=lambda r: (
            r["case"]["cell"]["gpio_rate_hz"],
            r["case"]["duration"],
            r["case"]["repetition"],
            r["attempt"],
        )
    )
    decision = (
        "revise"
        if any(r["failures"] or "FAIL" in (r["cadence"], r["pin_values"]) for r in rows)
        else "defer"
    )
    # Only compare a complete screen and repeats with identical build, stimulus and host settings.
    comparable = {}
    groups = {}
    for row in rows:
        if row["rankable"]:
            case = row["case"]
            group = fingerprint(
                {
                    k: v
                    for k, v in case.items()
                    if k not in ("case_id", "duration", "repetition")
                }
            )
            groups[group] = case
            comparable.setdefault(group, set()).add(
                (case["duration"], case["repetition"])
            )
    required = {(10, 1), (60, 1), (60, 2)}
    if experiment in ("gpio8", "gpio4", "flexio4"):
        required.add((600, 1))
    confirmed = [groups[k] for k, windows in comparable.items() if windows == required]
    qualified = [case["cell"]["gpio_rate_hz"] for case in confirmed]
    if decision == "defer" and qualified:
        decision = "adopt"
    options = (
        "" if experiment == "control" else ' --manifest "$MANIFEST" --cell "$CELL"'
    )
    created = max(
        git("show", "-s", "--format=%cs", r["case"]["branch_sha"]) for r in rows
    )
    report = {
        "schema_version": 1,
        "experiment": experiment,
        "created": created,
        "attempts": rows,
        "recommendation": decision,
        "commands": [
            f"python -m firmware.tools.stream131 {cmd} --experiment {experiment}"
            + (options if cmd != "report" else "")
            + (' --working "$WORKING"' if cmd != "plan" else "")
            for cmd in ("plan", "run", "report")
        ],
    }
    if experiment == "control":
        report["historical_only"] = {
            "release": "1.3.1",
            "snapshots": 480037824,
            "seconds": 60.0044,
        }
    if experiment == "gpio8":
        from firmware.tools.stream131 import gpio8_budget, simulate_gpio8

        observed = [r["metrics"]["gpio_items_s"] for r in rows if r["rankable"]]
        report["gpio8"] = {
            "delivery_lower_bound_hz": max(qualified, default=None),
            "observed_delivery_hz": [min(observed), max(observed)]
            if observed
            else None,
            "first_limiting_stage": "UNVERIFIED",
            "independent_reference": any(r["cadence"] == "PASS" for r in rows),
            "budgets": [
                gpio8_budget(hz) for hz in (8000000, 12000000, 16000000, 24000000)
            ],
            "pattern_replays": [simulate_gpio8(hz) for hz in (8000000, 12000000)],
            "builds": {
                r["case"]["build"]["build_id"]: r["case"]["branch_sha"] for r in rows
            },
        }
        report["commands"][:0] = [
            "python -m firmware.tools.stream131 rates",
            "python -m firmware.tools.stream131 build",
            "python -m firmware.tools.stream131 build --gpio8-index",
        ]
    if experiment == "gpio4":
        from firmware.tools.stream131_gpio4 import report_pairs

        profiles = {(width, page) for width in (4, 8) for page in (6, 7)}
        data = packed_replay(report, working, profiles, required)
        revisions = {r["case"]["branch_sha"] for r in rows}
        if (
            len(revisions) != 1
            or len({r["case"]["build"]["manifest_sha256"] for r in rows}) != 1
        ):
            raise ValueError("unmatched GPIO4 revisions or manifests")
        if data is not None:
            report["gpio4"] = report_pairs(data, revisions.pop())
        report["commands"][:0] = [
            "python -m firmware.tools.stream131 build --gpio8-index --gpio4-packed",
            'python -m firmware.tools.stream131 gpio4-pairs --output "$WORKING/gpio4-pairs.json"',
        ]
        if not any(r["case"]["cell"]["width"] == 4 and r["rankable"] for r in rows):
            report["recommendation"] = "revise" if decision == "revise" else "defer"
    if experiment == "flexio4":
        from firmware.tools.stream131_flexio4 import (
            FLEX,
            PSR,
            backend,
            validate_campaign,
        )

        profiles = {(False, page) for page in PSR["pages"]}
        profiles.update((True, rate["page"]) for rate in FLEX["rates"])
        data = packed_replay(report, working, profiles, required)
        validate_campaign(rows, data, allow_partial="missing_windows" in report)
        if data is not None:
            for profile in data["rows"]:
                profile["sample_count"] = profile.pop("samples")
            report["flexio4"] = data
        passed = {
            name: {c["cell"]["gpio_rate_hz"] for c in confirmed if backend(c) == name}
            for name in ("GPIO2", "FlexIO2")
        }
        report.update(
            delivery_lower_bound_hz={
                name: max(values, default=None) for name, values in passed.items()
            },
        )
        if decision == "adopt" and (
            not passed["GPIO2"].intersection(passed["FlexIO2"])
            or max(passed["FlexIO2"]) <= max(passed["GPIO2"])
            or any(
                r["cadence"] != "PASS" or r["pin_values"] != "PASS"
                for r in rows
                if r["rankable"]
            )
        ):
            report["recommendation"] = "defer"
        build = "python -m firmware.tools.stream131 build --gpio8-index --gpio4-packed"
        report["commands"][:0] = [
            build,
            build + " --flexio4",
            'python -m firmware.tools.stream131 flexio4-pairs --output "$WORKING/flexio4-pairs.json"',
        ]
    evidence.validate_content_policy(report)
    return report


def gpio8_details(report):
    result = report["gpio8"]
    lines = ["## RAW GPIO8 limit", ""]
    if result["delivery_lower_bound_hz"]:
        lines += [
            f"Repeatable delivery lower bound {result['delivery_lower_bound_hz']:,} snapshots/s."
        ]
    else:
        lines += [
            "**Physical ceiling UNVERIFIED.** No rate has a qualifying hardware screen, two independent repeats and a soak."
        ]
    if result["observed_delivery_hz"]:
        low, high = result["observed_delivery_hz"]
        lines.append(
            f"Eligible measured delivery ranged from {low:,.0f} to {high:,.0f} snapshots/s."
        )
    else:
        lines.append("There is no measured delivery range or observed upper failure.")
    lines += [
        "",
        "The input bank is D6–D13 only. ADC and auxiliary capture are off. Both builds use RAW, Adler-32, 600 MHz and frame-tail Composite USB. The plan uses a 480 Mb/s link, eight 16 KiB reads and 5 s warmup.",
        "",
        "| MS/s | PIT divider | LDVAL | CPU cycles/sample | DMA MB/s | Frame µs | Protocol MB/s | ACK budget (IPG cycles) |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for b in result["budgets"]:
        if b["admitted"]:
            lines.append(
                f"| {b['hz'] // 1000000} | {b['divider']} | {b['ldval']} | {b['cycles_per_sample']} | {b['raw_dma_bytes_s'] / 1e6:g} | {b['frame_deadline_us']} | {float(Fraction(b['protocol_bytes_s'])) / 1e6:.6f} | {float(Fraction(b['dma_ack_deadline_ipg_cycles'])):g} |"
            )
    lines += [
        "",
        "One 4,032-sample frame occupies 4,092 protocol bytes. Page 6 uses one 8 MHz tick per sample. Page 7 uses a START-relative 64-bit sample index, with time equal to index / 12,000,000 s. The replay checked 12,133 known samples per rate, including a 37-sample tail.",
        "",
        "The 24 MHz PIT cannot produce 16 MHz exactly. Divide-by-one has no proven low interval to rearm the rising edge. No exact intermediate divider exists between 3 and 2. The [RT1060 reference manual](https://www.pjrc.com/teensy/IMXRT1060RM_rev3.pdf#page=3037) (§§53.4–6 and 61.3.5) describes PIT reload and the XBAR request latch. DMA acknowledgement must clear that latch before the next edge.",
        "",
        "## Builds",
        "",
    ]
    for key, sha in result["builds"].items():
        case = next(
            r["case"]
            for r in report["attempts"]
            if r["case"]["build"]["build_id"] == key
        )
        m = case["memory"]
        lines.extend(
            [
                f"- Page {case['cell']['rate_profile']} · `{key}` · `{sha}`",
                f"  - ITCM {m['ram1']['code_bytes']:,} B, locals {m['ram1']['free_for_locals_bytes']:,} B, heap {m['ram2']['free_for_heap_bytes']:,} B, IRQ {case['irq_bytes']}/256 B.",
            ]
        )
    lines += ["", "## Limits of the evidence", ""]
    if all(r["kind"] == "simulation" for r in report["attempts"]):
        lines += [
            "No board or CPU allocation was assigned. Fixture counters model the requested windows. PIT and DMA progress, ring occupancy, pack and checksum cycles, USB backpressure, host queues and CPU were unmeasured. The first limiting stage remains unknown. No timing or pin reference was available. A missed trigger can leave sequence and sample counts continuous. Keep the profile opt-in until a physical sweep with an independent reference establishes the limit.",
            "",
        ]
    return lines


def evidence_lines(row):
    lines = [
        f"- Case `{row['case_id']}`",
        f"- Evidence SHA-256 `{row['evidence_sha256']}`",
    ]
    if "native_arguments" in row:
        lines.append(f"- Native arguments `{' '.join(row['native_arguments'])}`")
    if row.get("job_id"):
        lines.append(f"- Job `{row['job_id']}`")
    if row["kind"] == "incomplete":
        if "submission_tag" in row:
            lines.append(f"- Submission `{row['submission_tag']}`")
        if "request_sha256" in row:
            lines.append(f"- Request SHA-256 `{row['request_sha256']}`")
        for name, digest in sorted(row.get("receipt_sha256", {}).items()):
            lines.append(f"- `{name}` SHA-256 `{digest}`")
    return lines


def markdown(report):
    name = report["experiment"]
    title = f"Stream131 USB {name}"
    links = ["[[protocol-v3]]", "[[release-1.3.1]]", "[[gpio8-8msps-20261209]]"]
    if name == "gpio4":
        links.append("[[gpio8]]")
    if name == "flexio4":
        links.extend(["[[gpio4]]", "[[gpio8]]", "[[stream131-flexio4-plan]]"])
    if name != "control":
        links.append("[[control]]")
    lines = [
        "---",
        "type: report",
        f"title: {title}",
        f"created: {report['created']}",
        "tags: [usb, stream131, gpio]",
        f"related: {links}",
        "---",
        "",
        f"# {title}",
        "",
        f"**Recommendation — {report['recommendation']}.**",
        "",
    ]
    if "missing_windows" in report:
        lines += [
            f"Incomplete campaign. {report['missing_windows']} planned windows lack completed evidence.",
            "",
        ]
        if name not in report:
            lines += ["The portable replay is unavailable.", ""]
    if name == "gpio8":
        lines += gpio8_details(report)
    if name == "gpio4" and name in report:
        from firmware.tools.stream131_gpio4 import details

        lines += details(report)
    if name == "flexio4":
        from firmware.tools.stream131_flexio4 import backend, details

        if name in report:
            lines += details(report)
    if report.get("historical_only"):
        first = report["attempts"][0]["case"]
        lines += [
            f"The control requests 8 MS/s GPIO8 RAW with a 5 s warmup and eight 16 KiB USB transfers. The frozen Composite image is `{CONTROL['build_id']}`.",
            "",
            f"- Tooling revision `{first['branch_sha']}`",
            f"- Firmware revision `{BASE}`",
            f"- HEX SHA-256 `{CONTROL['hex_sha256']}`",
            "",
            "The v1.3.1 release delivered 480,037,824 GPIO snapshots in 60.0044 s. This historical window is excluded from the campaign.",
            "",
        ]
    if all(r["kind"] == "simulation" for r in report["attempts"]):
        lines += [
            "All campaign windows used offline counter fixtures. They exercise accounting and cannot establish hardware throughput. No physical result is available for comparison. An authorized board assignment and a rig service are required for the live screen and both repeats.",
            "",
        ]
    lines += [
        "Each window excludes warmup and STOP. Loss checks span START through drain. Unstimulated inputs leave independent cadence and pin values unverified.",
        "",
        "| Attempt | Evidence | Window | Repetition | Fixture | Delivery | Cadence | Pin values | Rankable |",
        "|---|---|---:|---:|---|---|---|---|---|",
    ]
    for r in report["attempts"]:
        c = r["case"]
        label = r["attempt"]
        if name == "flexio4":
            label = (
                f"{backend(c)} · {c['cell']['gpio_rate_hz'] // 1000000} MS/s · {label}"
            )
        if name == "gpio4":
            label = f"GPIO{c['cell']['width']} · {c['cell']['gpio_rate_hz'] // 1000000} MS/s · {label}"
        if name == "gpio8":
            label = f"{c['cell']['gpio_rate_hz'] // 1000000} MS/s · {label}"
        lines.append(
            f"| {label} | {r['kind']} | {c['duration']} s | {c['repetition']} | {r.get('fixture_check') or '—'} | {r['delivery']} | {r['cadence']} | {r['pin_values']} | {r['rankable']} |"
        )
    lines += ["", "## Evidence", ""]
    for r in report["attempts"]:
        lines += [f"### {r['attempt']}", "", *evidence_lines(r)]
        if r["kind"] == "physical" and r.get("metrics", {}).get("gpio_items_s"):
            lines.append(
                f"- Host delivery {r['metrics']['gpio_items_s']:,.0f} snapshots/s"
            )
        for item in [r.get("reason"), *r["failures"]]:
            if item:
                lines.append(f"- {item}")
        for item in r["missing"]:
            lines.append(
                f"- Missing {item}" if r["kind"] == "incomplete" else f"- {item}"
            )
        lines.append("")
    lines += [
        "## Reproduction",
        "",
        "For GPIO4, build and capture at the tested SHA in a fresh campaign directory. Set `MANIFEST` to the clean build manifest and repeat plan and run with each of the four `CELL` files. Add `--live` for board admission with offline fallback. Omit that flag for offline replay. Use the report commit for rendering and verification. For saved evidence, run only the report command with `--check`."
        if report["experiment"] == "gpio4"
        else "Use the recorded tooling revision and set `WORKING` to the campaign directory. Run `report --check` with the same arguments to verify the saved pair. A new run adds attempts.",
        "",
        "```bash",
        *report["commands"],
        "```",
        "",
        "Related work includes " + ", ".join(links) + ".",
        "",
    ]
    return "\n".join(lines)


def render(args):
    report = collect(args.working, args.experiment)
    if RESULTS.resolve() != RESULTS:
        raise ValueError("report directory redirected")
    RESULTS.mkdir(parents=True, exist_ok=True)
    for ext, text in (
        ("json", evidence.canonical_json_text(report)),
        ("md", markdown(report)),
    ):
        path = RESULTS / (args.experiment + "." + ext)
        if path.is_symlink():
            raise ValueError("report redirected")
        if args.check:
            if path.read_bytes() != text.encode():
                raise ValueError("report drift")
        else:
            evidence.atomic_write_text(path, text)
        print(path)


def command(sub):
    cmd = sub.add_parser(
        "report", help="render all retained attempts or check the pair"
    )
    cmd.add_argument("--experiment", default="control")
    cmd.add_argument("--working", type=Path, required=True)
    cmd.add_argument("--check", action="store_true")
    cmd.set_defaults(handler=render)
