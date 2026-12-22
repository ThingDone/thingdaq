"""Regenerate a sanitized report from every saved attempt, without rig access."""

import re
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
        receipt = path / "job/start.json"
        if receipt.is_file():
            row["job_id"] = load_json_object(receipt)["test_id"]
        return dict(
            row,
            kind="incomplete",
            delivery="UNVERIFIED",
            cadence="UNVERIFIED",
            pin_values="UNVERIFIED",
            rankable=False,
            missing=["completed evidence"],
            failures=[],
            evidence_sha256=sha256_file(path / "case.json"),
        )
    summary = load_json_object(source)
    if simulated:
        expected = fixture(case, summary["fixture_reason"])
        if "bank" in case["cell"]:
            expected["evidence"][0]["raw"]["bank"] = summary["evidence"][0]["raw"][
                "bank"
            ]
        if experiment == "pattern":
            # The independent replay is validated by grade(), not fixture().
            expected["evidence"][0]["raw"]["pattern"] = summary["evidence"][0]["raw"][
                "pattern"
            ]
        if (path / "job").exists() or summary != expected:
            raise ValueError("fixture changed")
        row.update(kind="simulation", reason=summary["fixture_reason"])
    else:
        from firmware.tools.stream131_campaign import verify_job

        job = path / "job"
        proof = load_json_object(job / "provenance.json")
        request = verify_job(job, case, proof["service"])
        if (
            load_json_object(path / "seal.json")
            != {"case_id": ident, "provenance": sha256_file(job / "provenance.json")}
            or summary["test_id"] != load_json_object(job / "start.json")["test_id"]
            or any(r["request_sha256"] != request for r in summary["evidence"])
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
        key=lambda r: (r["case"]["duration"], r["case"]["repetition"], r["attempt"])
    )
    decision = (
        "revise"
        if any(r["failures"] or "FAIL" in (r["cadence"], r["pin_values"]) for r in rows)
        else "defer"
    )
    # Only compare a complete screen and repeats with identical build, stimulus and host settings.
    comparable = {}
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
            comparable.setdefault(group, set()).add(
                (case["duration"], case["repetition"])
            )
    if decision == "defer" and any(
        group == {(10, 1), (60, 1), (60, 2)} for group in comparable.values()
    ):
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
    if experiment == "pattern":
        from firmware.tools.stream131_pattern_report import add_results

        add_results(working, report)
    evidence.validate_content_policy(report)
    return report


def markdown(report):
    name = report["experiment"]
    if name == "pattern":
        from firmware.tools.stream131_pattern_report import markdown as pattern_markdown

        return pattern_markdown(report)
    title = f"Stream131 USB {name}"
    links = ["[[protocol-v3]]", "[[release-1.3.1]]", "[[gpio8-8msps-20261209]]"]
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
            "Only offline counter fixtures ran. They exercise accounting and cannot establish hardware throughput. No physical result is available for comparison. An authorized board assignment and a rig service are required for the live screen and both repeats.",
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
        lines.append(
            f"| {r['attempt']} | {r['kind']} | {c['duration']} s | {c['repetition']} | {r.get('fixture_check') or '—'} | {r['delivery']} | {r['cadence']} | {r['pin_values']} | {r['rankable']} |"
        )
    lines += ["", "## Evidence", ""]
    for r in report["attempts"]:
        c = r["case"]
        lines += [
            f"### {r['attempt']}",
            "",
            f"- Case `{c['case_id']}`",
            f"- Evidence SHA-256 `{r['evidence_sha256']}`",
            f"- Native arguments `{' '.join(r['native_arguments'])}`",
        ]
        if "job_id" in r:
            lines.append(f"- Job `{r['job_id']}`")
        if r["kind"] == "physical" and r.get("metrics", {}).get("gpio_items_s"):
            lines.append(
                f"- Host delivery {r['metrics']['gpio_items_s']:,.0f} snapshots/s"
            )
        for item in [r.get("reason"), *r["failures"], *r["missing"]]:
            if item:
                lines.append(f"- {item}")
        lines.append("")
    lines += [
        "## Reproduction",
        "",
        "Use the recorded tooling revision and set `WORKING` to the campaign directory. Run `report --check` with the same arguments to verify the saved pair. A new run adds attempts.",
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
