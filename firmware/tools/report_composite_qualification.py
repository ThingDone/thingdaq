"""Reproduce the final Phase 08 operating report from the two indexed evidence sets."""

import argparse
from collections import Counter
from pathlib import Path

from firmware.tools import composite_usb_qualification as q

RESULTS = q.ROOT / "doc/results"
PREFIX = "composite-usb-qualification"
read = q.evidence.load_json_object
sha = q.evidence.sha256_file


def check_refs(base, value):
    """Verify nested path/digest receipts relative to their owning index."""
    if isinstance(value, dict):
        if "path" in value and "sha256" in value:
            q.artifact(base, value)
        else:
            for child in value.values():
                check_refs(base, child)
    elif isinstance(value, list):
        for child in value:
            check_refs(base, child)


def replay(working):
    candidate = read(q.CANDIDATE)
    local_path = RESULTS / f"{PREFIX}-local.json"
    admission_path = RESULTS / f"{PREFIX}-admission.json"
    local, admission = read(local_path), read(admission_path)
    build = working / local["retained_directory_relative_to_working"]
    live = working / admission["retained_directory_relative_to_working"]
    q.require(
        local["collector_sha256"] == q.collector_fingerprint(), "collector changed"
    )
    for checkpoint in (local, admission):
        q.require(
            q.artifact(q.ROOT, checkpoint["candidate"]) == q.CANDIDATE,
            "wrong candidate",
        )
    for key in ("commands", "distributions", "gate_evidence", "lint"):
        check_refs(build, local[key])
    for image in local["images"].values():
        manifest = q.artifact(build, image["manifest"])
        check_refs(manifest.parent, image["artifacts"])
    for key in ("retained_evidence", "rig"):
        check_refs(live, admission[key])
    index = read(live / "retained-index.json")
    check_refs(live, index)
    # The retained job receipts also name the exact worker and prepared HEX bytes.
    for job in index["jobs"].values():
        provenance = read(live / job["provenance"]["path"])
        directory = (live / job["job"]["path"]).parent
        for filename, key in (
            ("rig-program.py", "program_sha256"),
            ("firmware.ino.hex", "firmware_sha256"),
        ):
            q.artifact(directory, {"path": filename, "sha256": provenance[key]})
        q.require(
            q.digest(read(live / job["job"]["path"])) == provenance["job_sha256"],
            "changed job",
        )
    directories = [
        (base / row["request"]["path"]).parent
        for base, rows in (
            (build, local["gate_evidence"]),
            (live, index["acquisition_admissions"]),
        )
        for row in rows.values()
    ]
    report = q.aggregate(directories)
    previous = read(live / "admission-grade.json")
    for run, record in report["runs"].items():
        relative = Path(record["directory"]).relative_to(working)
        old = previous["runs"][run]
        q.require(
            Path(old["directory"]).parts[-len(relative.parts) :] == relative.parts,
            "moved run identity",
        )
        old["directory"] = relative.as_posix()
        record["directory"] = relative.as_posix()
    q.require(
        report == previous, "replayed qualification differs from sealed admission"
    )
    counts = Counter(row["status"] for row in report["cells"].values())
    q.require(
        counts == Counter(admission["required_gate_counts"]), "gate counts differ"
    )
    # This publication describes admission before the loader reached a worker.
    # A later measurement belongs to a new checkpoint with its own operating limits.
    q.require(
        admission["physical_measurement_windows"]
        == admission["physical_measured_seconds"]
        == 0
        and not any("metrics" in run for run in report["runs"].values())
        and not report["promotion_eligible"]
        and not report["comparisons"],
        "expected the frozen pre-acquisition admission checkpoint",
    )
    report["run_directory_base"] = "playbook Working"
    report["evidence"] = [
        {"path": path.relative_to(q.ROOT).as_posix(), "sha256": sha(path)}
        for path in (q.CANDIDATE, local_path, admission_path)
    ]
    report["required_gate_counts"] = {
        key: counts[key] for key in ("passed", "failed", "unverified")
    }
    report["physical_measured_seconds"] = admission["physical_measured_seconds"]
    report["physical_measurement_windows"] = admission["physical_measurement_windows"]
    return report, candidate, admission


def generate(working, output):
    report, candidate, admission = replay(working.resolve())
    prior_path = RESULTS / "composite-usb-rate-envelope.json"
    prior_ref = next(
        r
        for r in candidate["evidence_inputs"]
        if r["path"] == prior_path.relative_to(q.ROOT).as_posix()
    )
    prior = read(q.artifact(q.ROOT, prior_ref))
    for base, refs in (
        (RESULTS, prior["evidence"]["committed_sha256"]),
        (working, prior["evidence"]["retained_sha256"]),
    ):
        for path, digest in refs.items():
            q.artifact(base, {"path": path, "sha256": digest})
    contents = q.evidence.canonical_json_text(report)
    envelope = {
        "schema_version": 1,
        "kind": "composite-usb-qualification-rate-envelope",
        "candidate_sha256": report["candidate_sha256"],
        "qualification": {"path": f"{PREFIX}.json", "sha256": q.digest(report)},
        "phase07_envelope": prior_ref,
        "control": candidate["control"],
        "opt_in_gpio_hz": candidate["firmware"]["rates"]["opt_in_gpio_hz"],
        "physical_measured_seconds": report["physical_measured_seconds"],
        "verified_capture_rates_hz": report["verified_capture_rates_hz"],
        "acquisition": [
            {
                **{k: row[k] for k in ("streams", "gpio_width_bits")},
                "measured_seconds": 0,
                "sustained_runs": 0,
                "max_verified_lossless_gpio_hz": None,
                "useful_payload_MB_s": None,
                "wire_MB_s": None,
                "cadence_error_ppm": None,
            }
            for row in prior["acquisition"]
        ],
        "matched_vendor_minus_serial": {key: None for key in q.METRICS},
        "promotion_eligible": report["promotion_eligible"],
        "recommendation": report["recommendation"],
    }
    fw = candidate["firmware"]["rates"]
    identities = [
        (p + " build / HEX", v["build_id"] + " / " + q.hex_digest(candidate, p))
        for p, v in candidate["firmware"].items()
    ]
    identities += [
        ("Firmware source", candidate["source_revision"]),
        ("Upstream core " + fw["core_version"], fw["upstream_core_sha256"]),
        ("Patched core", fw["staged_core_sha256"]),
        *fw["patch_sha256"].items(),
    ]
    for key in ("sdk", "browser"):
        item = candidate[key]
        identities.append(
            (
                f"{key} {item['version']} source commit / SHA-256",
                item["source_revision"] + " / " + item["source_sha256"],
            )
        )
    for item in candidate["toolchain"].values():
        identities.append((item["identity"], item["executable_sha256"]))
    template = Path(__file__).with_suffix(".md.in").read_text()
    counts = report["required_gate_counts"]
    markdown = (
        template.replace("{{date}}", admission["date"])
        .replace(
            "{{recommendation}}",
            report["recommendation"][0].upper() + report["recommendation"][1:],
        )
        .replace("{{counts}}", ", ".join(f"{v} {k}" for k, v in counts.items()))
        .replace("{{job}}", admission["rig"]["job_id"])
        .replace(
            "{{identity_rows}}", "\n".join(f"| {k} | `{v}` |" for k, v in identities)
        )
        .replace("{{grade_tables}}", "\n".join(q.comparison_tables(report)))
    )
    output.mkdir(parents=True, exist_ok=True)
    for filename, data in (
        (f"{PREFIX}.json", contents),
        (f"{PREFIX}.md", markdown),
        (f"{PREFIX}-rate-envelope.json", q.evidence.canonical_json_text(envelope)),
    ):
        q.evidence.atomic_write_text(output / filename, data)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--working", required=True, type=Path)
    parser.add_argument("--output-dir", type=Path, default=RESULTS)
    args = parser.parse_args()
    generate(args.working, args.output_dir)
