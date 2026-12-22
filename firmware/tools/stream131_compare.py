"""Compare pinned stream131 reports without importing candidate code or contacting a rig."""

import json
import re
from pathlib import Path

from firmware.tools import aggregate_experiments as agg
from firmware.tools import experiment_evidence as evidence
from firmware.tools.stream131_cases import BASE, CONTROL, ROOT, fingerprint, git
from firmware.tools.stream131_decisions import decisions, markdown, navigation
from firmware.tools.stream131_report import RECEIPTS, RESULTS
from firmware.tools.stream131_series import driven_output, series

LAB = "c50731f6c8378a04e3018b18d33b7e77ebf0d5c5"
PARENTS = {
    "control": "lab",
    "gpio8": "lab",
    "zero": "gpio8",
    "rle": "gpio8",
    "gpio4": "gpio8",
    "flexio4": "gpio4",
    "static": "lab",
    "pattern": "static",
}
CHECKPOINT = {
    "lab": "lab_base",
    "gpio8": "rate_base",
    "gpio4": "packed_base",
    "static": "static_base",
}
GRADE_KEYS = [
    "case_id",
    "evidence_sha256",
    "cadence",
    "delivery",
    "failures",
    "fixture_check",
    "metrics",
    "missing",
    "pin_values",
    "rankable",
    "recovered",
    "totals",
]
OUTPUT_KEYS = ["output", "output_exclusions", "output_rankable"]
DIRECTORY = RESULTS.relative_to(ROOT).as_posix()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def check_files(obj):
    """Only read local files for digest checks. Never dispatch recorded commands."""
    if isinstance(obj, dict):
        if "sha256" in obj and "path" in obj:
            path = Path(obj["path"])
            if path.exists():
                require(
                    path.is_file() and evidence.sha256_file(path) == obj["sha256"],
                    f"stale {path.name}",
                )
        else:
            for child in obj.values():
                check_files(child)
    elif isinstance(obj, list):
        for child in obj:
            check_files(child)


def sealed_case(row):
    case = row["case"].copy()
    if case["experiment"] == "zero":
        geometry = case["geometry"].copy()
        geometry["samples"] = geometry.pop("items_per_frame")
        case["geometry"] = geometry
    return case


def validate_row(name, pin, row, trees):
    case = sealed_case(row)
    case_hash = fingerprint(case)
    ident = case.pop("case_id")
    require(ident == row["case_id"] == fingerprint(case), "stale case")
    require(
        case["experiment"] == name
        and case["branch"] == pin["branch"]
        and case["branch_sha"] == pin["source"]
        and case["baseline_sha"] == BASE
        and all(case[key] == val for key, val in trees.items()),
        "crossed source",
    )
    build = case["build"]
    require(
        build == pin["builds"].get(build["build_id"])
        and build["git_commit"] == (BASE if name == "control" else pin["source"]),
        "crossed build",
    )
    if name == "control":
        require(build == CONTROL, "changed release")
    require(re.fullmatch(r"attempt-[a-z0-9_]+", row["attempt"]), "invalid attempt")
    require(
        re.fullmatch("[0-9a-f]{64}", row["evidence_sha256"]), "invalid evidence digest"
    )
    hashes = pin["records"].get(row["attempt"], {})
    require(hashes.get("case.json") == case_hash, "stale case seal")
    if row["kind"] == "incomplete":
        require(
            row["evidence_sha256"] == case_hash
            and {"grade.json", "fixture.json", "job/summary.json"}.isdisjoint(hashes)
            and row["delivery"] == row["cadence"] == row["pin_values"] == "UNVERIFIED"
            and row["rankable"] is False
            and not row.get("metrics")
            and row.get("missing"),
            "inconsistent incomplete evidence",
        )
        receipts = row.get("receipt_sha256", {})
        require(
            receipts == {k: hashes[k] for k in RECEIPTS if k in hashes},
            "stale receipt",
        )
        for filename, (_, key) in RECEIPTS.items():
            require(
                bool(row.get(key)) == (filename in receipts),
                "missing receipt identity",
            )
        return
    source = "fixture.json" if row["kind"] == "simulation" else "job/summary.json"
    # Driven physical grades seal the independent output verdict as well.
    output = OUTPUT_KEYS if driven_output(case, row["kind"]) else []
    keys = GRADE_KEYS + output
    require(
        hashes[source] == row["evidence_sha256"]
        and set(OUTPUT_KEYS).intersection(row) == set(output)
        and all(k in row for k in keys)
        and hashes["grade.json"] == fingerprint({k: row[k] for k in keys}),
        "stale evidence or grade",
    )


def read_pair(name, pin):
    commit = pin["report_commit"]
    require(re.fullmatch("[0-9a-f]{40}", commit), "unpinned Git object")
    blobs = {}
    for ext in ("md", "json"):
        ref = pin["reports"][ext]
        path = f"{DIRECTORY}/{name}.{ext}"
        require(ref["path"] == path, "wrong report path")
        data = agg._git_blob(ROOT, commit, path)
        require(agg._sha256(data) == ref["sha256"], "stale report")
        blobs[f"{name}.{ext}"] = data.decode()
    blobs[name + ".md"] = navigation(blobs[name + ".md"], commit)
    report = agg._json_object(blobs[name + ".json"].encode(), name)
    require(
        report["experiment"] == name and report["schema_version"] == 1, "crossed report"
    )
    evidence.validate_content_policy(report)
    require(
        not re.search(
            r"(/home/|/Users/|file://|Bearer |gh[pousr]_|github_pat_)",
            blobs[name + ".md"],
        ),
        "unsafe Markdown",
    )
    return report, blobs


def import_branch(index, name, saved):
    """Strip workstation paths, retaining plans and sealed per-attempt digests."""
    key = "lab" if name == "control" else name
    item = index[name]
    source = (
        index["lab_base"]
        if name == "control"
        else item.get("tested_sha", item.get("clean_control"))
    )
    reports = {}
    for ext, ref in item["reports"].items():
        path = f"{DIRECTORY}/{name}.{ext}"
        require(Path(ref["path"]).parts[-5:] == Path(path).parts, "wrong report path")
        reports[ext] = {"path": path, "sha256": ref["sha256"]}
    pin = {
        "branch": index[key + "_branch"],
        "parent": index[CHECKPOINT[PARENTS[name]]],
        "source": source,
        "report_commit": item["report_commit"],
        "reports": reports,
        "evidence_index_sha256": item["evidence_index"]["sha256"],
    }
    check_files(item)
    index_path = Path(item["evidence_index"]["path"])
    if not index_path.is_file() and saved:
        require(all(saved[k] == v for k, v in pin.items()), "stale index")
        return saved
    local = evidence.load_json_object(index_path)
    check_files(local)
    builds = {}
    memory = {}
    entries = item.get(
        "builds",
        {
            CONTROL["build_id"]: {
                "manifest": item.get("composite_manifest"),
                "hex": item.get("composite_hex"),
            }
        },
    )
    for label, entry in entries.items():
        ident = entry.get("build_id", label)
        manifest = entry.get("manifest") or entry["build-manifest.json"]
        image = entry.get("hex") or entry["firmware.ino.hex"]
        build = {
            "build_id": ident,
            "git_commit": BASE if name == "control" else source,
            "manifest_sha256": manifest["sha256"],
            "hex_sha256": image["sha256"],
        }
        path = Path(manifest["path"])
        if path.exists():
            data = evidence.load_json_object(path)
            require(
                all(data["source"][k] == build[k] for k in ("build_id", "git_commit"))
                and [
                    a["sha256"]
                    for a in data["artifacts"]
                    if a["path"] == "firmware.ino.hex"
                ]
                == [image["sha256"]],
                "crossed manifest",
            )
            if name in ("static", "pattern"):
                ram = data["memory_usage"]
                memory[ident] = {
                    "itcm": ram["ram1"]["code_bytes"],
                    "locals": ram["ram1"]["free_for_locals_bytes"],
                    "heap": ram["ram2"]["free_for_heap_bytes"],
                }
        elif saved and ident in saved.get("memory_bytes", {}):
            memory[ident] = saved["memory_bytes"][ident]
        builds[ident] = build
    pin["builds"] = builds
    if memory:
        pin["memory_bytes"] = memory
    plans = local.get("plans") or [item["plan"]]
    pin["plans_sha256"] = sorted(p["sha256"] for p in plans)
    planned = []
    for ref in plans:
        if not Path(ref["path"]).is_file() and saved:
            planned = saved["planned"]
            break
        plan = json.loads(Path(ref["path"]).read_bytes())
        planned.extend(
            c["case_id"] for c in (plan if isinstance(plan, list) else plan["cases"])
        )
    pin["planned"] = sorted(planned)
    records = {}
    for row in local["attempts"]:
        if "records" in row:
            attempt = Path(row["directory"]).name
            hashes = {k: v["sha256"] for k, v in row["records"].items()}
        else:
            attempt = row["attempt"]
            hashes = row["hashes"]
        require(attempt not in records, "duplicate attempt")
        records[attempt] = hashes
    pin["records"] = records
    report, _ = read_pair(name, pin)
    pin["commands"] = report["commands"]
    return pin


def unique_rows(reports):
    jobs = {}
    rows = []
    for name in PARENTS:
        for row in sorted(
            reports.get(name, {}).get("attempts", []),
            key=lambda x: (x["case_id"], x["attempt"]),
        ):
            job = row.get("job_id")
            if job:
                signature = fingerprint(
                    {k: v for k, v in row.items() if k != "attempt"}
                )
                if job in jobs:
                    require(jobs[job] == signature, "conflicting job")
                    continue
                jobs[job] = signature
            rows.append(row)
    return rows


def load_inputs(path):
    local = evidence.load_json_object(path)
    summaries = {}
    saved = RESULTS / "inputs.json"
    locked = evidence.load_json_object(saved)["branches"] if saved.exists() else {}
    if "base_sha" in local:
        require(
            local["base_sha"] == BASE and local["lab_base"] == LAB, "wrong baseline"
        )
        pins = {
            n: import_branch(local, n, locked.get(n)) for n in PARENTS if n in local
        }
        manifest = {"release": BASE, "lab_base": LAB, "branches": pins}
    else:
        manifest = local
        pins = manifest["branches"]
        require(
            manifest["release"] == BASE and manifest["lab_base"] == LAB,
            "wrong baseline",
        )
    require(agg._is_ancestor(ROOT, BASE, LAB), "wrong release ancestry")
    evidence.validate_content_policy(manifest)
    reports = {}
    files = {"inputs.json": evidence.canonical_json_text(manifest)}
    for name, pin in pins.items():
        require(name in PARENTS, "unknown branch")
        parent = PARENTS[name]
        expected = (
            LAB if parent == "lab" else (pins.get(parent) or locked[parent])["source"]
        )
        source = pin["source"]
        require(
            re.fullmatch("[0-9a-f]{40}", source)
            and pin["parent"] == expected
            and pin["branch"]
            == "experiment/stream131-" + ("lab" if name == "control" else name),
            "wrong parent or branch",
        )
        report, blobs = read_pair(name, pin)
        if name in locked:
            require(pin == locked[name], "campaign index drift")
        require(
            agg._is_ancestor(ROOT, expected, source)
            and agg._is_ancestor(ROOT, source, pin["report_commit"]),
            "wrong ancestry",
        )
        require(pin["commands"] == report["commands"], "changed commands")
        trees = {
            k: git("rev-parse", source + ":" + p)
            for k, p in {
                "sdk_tree": "daq_api/src",
                "runner_tree": "firmware/tools",
                "worker_blob": "firmware/tests/rig_native_usb_benchmark.py",
            }.items()
        }
        for row in report["attempts"]:
            validate_row(name, pin, row, trees)
            if "base_sha" in local:
                directory = (
                    path.parent / "runs" / name / row["case_id"] / row["attempt"]
                )
                for filename, sha in pin["records"][row["attempt"]].items():
                    evidence.validate_repository_relative_path(
                        filename, "attempt record"
                    )
                    target = directory / filename
                    if target.exists():
                        require(
                            evidence.sha256_file(target) == sha, "stale local record"
                        )
                        if filename in ("fixture.json", "job/summary.json"):
                            summaries[row["case_id"], row["attempt"]] = (
                                evidence.load_json_object(target)
                            )
        require(
            set(pin["records"]) == {r["attempt"] for r in report["attempts"]},
            "missing retained attempt",
        )
        reports[name] = report
        files.update(blobs)
    return manifest, reports, files, summaries


def missing_cases(manifest, rows):
    seen = {r["case_id"] for r in rows}
    missing = []
    for name in PARENTS:
        pin = manifest["branches"].get(name)
        if not pin:
            missing.append(
                {
                    "experiment": name,
                    "delivery": "UNVERIFIED",
                    "reason": "missing report",
                }
            )
            continue
        for ident in sorted(set(pin["planned"]) - seen):
            missing.append(
                {
                    "experiment": name,
                    "case_id": ident,
                    "delivery": "UNVERIFIED",
                    "reason": "missing attempt",
                }
            )
    return missing


def compare(args):
    manifest, reports, files, summaries = load_inputs(args.index)
    rows = unique_rows(reports)
    gaps = missing_cases(manifest, rows)
    groups, matches = series(rows, summaries)
    analysis = {
        "schema_version": 1,
        "inputs_sha256": fingerprint(manifest),
        "missing": gaps,
        "groups": groups,
        "matches": matches,
    }
    decisions(manifest, reports, analysis)
    files["comparison.md"] = markdown(manifest, analysis)
    files["comparison.json"] = evidence.canonical_json_text(analysis)
    evidence.validate_content_policy(json.loads(files["comparison.json"]))
    output = args.output_dir.absolute()
    require(output.resolve() == output, "redirected output")
    for filename, content in files.items():
        path = output / filename
        require(not path.is_symlink(), "redirected file")
        if args.check:
            require(path.read_bytes() == content.encode(), f"drift in {filename}")
        else:
            evidence.atomic_write_text(path, content)
    print(f"{len(reports)} reports, {len(rows)} attempts, {len(gaps)} missing")


def command(sub):
    parser = sub.add_parser("compare", help="compare pinned stream131 reports offline")
    parser.add_argument("--index", type=Path, default=RESULTS / "inputs.json")
    parser.add_argument("--output-dir", type=Path, default=RESULTS)
    parser.add_argument("--check", action="store_true")
    parser.set_defaults(handler=compare)
