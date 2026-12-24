"""Rebuild grades from immutable attempts, ignoring cached indexes."""

from pathlib import Path

from firmware.tools.experiment_evidence import load_json_object as read
from firmware.tools.release140_bench import record, windows
from firmware.tools.release140_cases import fingerprint
from firmware.tools.release140_grade import grade


def offline(meta, summary):
    if meta["spec"]["experiment"] == "transitions":
        spec = meta["spec"]
        matrix = summary.get("matrix", [])
        failed = len(matrix) != len(spec["cells"]) or bool(
            check_transitions(
                spec,
                [
                    {"case": case, "raw": raw}
                    for case, raw in zip(spec["cells"], matrix, strict=True)
                ],
                meta["binding"],
                simulated=True,
            )
        )
        results = []
    else:
        if any(
            "fixture_reason" not in data
            or any(r.get("evidence_kind") != "simulation" for r in data["evidence"])
            for data in summary["windows"]
        ):
            raise ValueError("physical claim in simulation")
        results = [
            grade(case, data)
            for case, data in zip(windows(meta), summary["windows"], strict=True)
        ]
        failed = any(r["failures"] for r in results)
    reasons = ["simulation", "no physical restoration"]
    if failed:
        reasons.append("failed simulated window or transition")
    if meta["spec"]["stimulus"] not in ("synthetic", "unstimulated"):
        reasons.append("no independent stimulus")
    return {
        "verdict": "FAIL" if failed else "UNVERIFIED",
        "rankable": False,
        "reasons": reasons,
        "windows": results,
    }


def check_transitions(spec, rows, b, *, simulated=False):
    from firmware.tools.native_transitions import transition_cell
    from firmware.tools.release140_grade import grade_transition_leg
    from firmware.tools.run_input_isolation import digest

    controls = {
        "native": {"read_size": spec["read_size"]},
        "vendor": {k: spec[k] for k in ("transfer_bytes", "in_transfers")},
    }
    errors = []
    for item in rows:
        raw = item["raw"]
        board = raw.get("board", {})
        if (
            raw.get("simulated") is not simulated
            or board.get("simulated") is not simulated
            or (
                not simulated
                and (
                    board.get("build_id") != b["build"]["build_id"]
                    or digest(board.get("hardware_serial", "").encode()) != b["board"]
                    or raw.get("usb", {}).get("negotiated_mbps") != 480
                )
            )
            or raw.get("errors") != []
            or len(raw.get("legs", [])) != 2
        ):
            errors.append("incomplete or failed transition")
            continue
        previous = None
        for role, name, leg in zip(
            ("source", "destination"),
            item["case"]["transition"],
            raw["legs"],
            strict=True,
        ):
            cell = transition_cell(name)
            if (
                leg["role"] != role
                or leg["cell"] != cell
                or (
                    previous is not None
                    and leg["run_id"] != ((previous + 1) & 0xFFFFFFFF or 1)
                )
            ):
                errors.append("wrong transition epoch or layout")
            checked = dict(leg, errors=list(leg["errors"]))
            grade_transition_leg(cell, checked, simulated, controls)
            errors.extend(checked["errors"])
            previous = leg["run_id"]
    return errors


def observations(raw):
    result = {
        "host_load": raw.get("end", {}).get("load"),
        "health": raw.get("health_samples"),
        "temperatures": raw.get("temperatures"),
        "queues": {
            k: v for k, v in raw.get("final_reader", {}).items() if "high_water" in k
        },
        "codec": {
            k: v
            for k, v in raw.get("final_status", {}).items()
            if any(word in k for word in ("codec", "cycles", "fallback", "high_water"))
        },
        "checked": raw.get("final_checked"),
        "mismatches": raw.get("final_mismatches"),
        "hashes": raw.get("payload_sha256"),
    }
    if "temperature_probes" in raw:
        result["temperature_probes"] = raw["temperature_probes"]
    return result


def physical(meta, data, rows, summaries):
    from firmware.tools.release140_admission import validate_result
    from firmware.tools.release140_cases import check_request
    from firmware.tools.release140_series import check_observations

    spec, b = meta["spec"], meta["binding"]
    job = Path(spec["evidence"]) / "job"
    req, receipt = validate_result(meta, data)
    proof = read(job / "provenance.json")
    failures = []
    missing = []
    evidence = data["evidence"]
    if data["outcome"] != "PASS" or [r["case"] for r in evidence] != spec["cells"]:
        failures.append("failed or incomplete job")
    if data["resources_match"] is not True or data["unthrottled"] is not True:
        failures.append("resources or throttling")
    if any(
        r.get("evidence_kind") != "physical" or r.get("result") != "PASS"
        for r in evidence
    ):
        failures.append("failed or simulated worker")
    reference = (
        read(job / "reference.json") if (job / "reference.json").exists() else None
    )
    if "reference" in b["options"]:
        expected = b["options"]["reference"]
        if not reference:
            missing.append("missing independent stimulus")
        elif any(
            reference.get(k) != expected[k]
            for k in ("fixture_id", "instrument", "periodic_words_from_sample_zero")
        ):
            failures.append("wrong stimulus")
    results = []
    if spec["experiment"] == "transitions":
        failures.extend(check_transitions(spec, evidence, b))
    for case, item in zip(windows(meta), evidence):
        summary = dict(
            data,
            evidence=[item],
            native_request=req,
            submission=receipt,
            reference=reference,
        )
        result = grade(case, summary, reference)
        raw = item["raw"]
        check_observations(case, raw, result)
        if "reference" in b["options"] and "UNVERIFIED" in (
            result["cadence"],
            result["pin_values"],
        ):
            missing.append("incomplete independent reference coverage")
        if result["metrics"].get("throttled_periods"):
            result["failures"].append("window throttled")
        if "FAIL" in (result["cadence"], result["pin_values"]):
            result["failures"].append("independent reference mismatch")
        if result["failures"]:
            result["delivery"] = "FAIL"
        elif result["missing"]:
            result["delivery"] = "UNVERIFIED"
        failures.extend(result["failures"])
        missing.extend(result["missing"])
        eligible = bool(
            result["rankable"]
            and result["delivery"] == "PASS"
            and result["recovered"]
            and not failures
            and not missing
        )
        result["rankable"] = (
            eligible
            and spec["experiment"] not in ("static", "webusb")
            and result["cadence"] == result["pin_values"] == "PASS"
        )
        row = dict(
            result,
            case=case,
            kind="physical",
            case_id=case["case_id"],
            job_id=data["test_id"],
            attempt=meta["attempt"],
            submission_tag=receipt["agent_name"],
            request_sha256=proof["request_sha256"],
        )
        if spec["experiment"] == "static":
            # Keep the job-level gates for the control/walk comparison, even
            # though unstimulated inputs cannot qualify an independent rate.
            row["static_comparable"] = eligible
        check_request(case, row, summary)
        if spec["experiment"] in ("rle", "gpio4", "flexio4", "static"):
            rows.append(row)
            summaries[case["case_id"], meta["attempt"]] = summary
        results.append(
            dict(result, case_id=case["case_id"], observations=observations(raw))
        )
    verdict = "FAIL" if failures else "UNVERIFIED" if missing else "PASS"
    return {
        "verdict": verdict,
        "job_id": data["test_id"],
        "restoration": "PASS",
        "rankable": verdict == "PASS"
        and bool(results)
        and all(r["rankable"] for r in results),
        "reasons": sorted(set(failures + missing)),
        "windows": results,
        "receipt": fingerprint(receipt),
        "reference": fingerprint(reference) if reference else None,
    }


def report(attempts):
    from firmware.tools.release140_series import series

    jobs = {}
    seen = set()
    groups = {}
    for slot, meta in attempts.items():
        directory = Path(meta["spec"]["evidence"])
        path = directory / (
            "simulation.json" if meta["simulated"] else "job/summary.json"
        )
        if not path.exists():
            if (directory / "grade.json").exists():
                raise ValueError("graded evidence removed")
            jobs[slot] = {"verdict": "UNVERIFIED", "reasons": ["incomplete attempt"]}
            continue
        data = read(path)
        if meta["simulated"]:
            result = offline(meta, data)
        else:
            if data["test_id"] in seen:
                raise ValueError("duplicate accepted job")
            seen.add(data["test_id"])
            rows, summaries = groups.setdefault(meta["spec"]["stage"], ([], {}))
            try:
                result = physical(meta, data, rows, summaries)
            except (KeyError, ValueError, RuntimeError, TypeError, IndexError) as exc:
                result = {
                    "verdict": "FAIL",
                    "rankable": False,
                    "restoration": "UNVERIFIED",
                    "reasons": [str(exc)],
                }
        result.update(
            attempt=meta["attempt"],
            metadata=fingerprint(meta),
            evidence=fingerprint(data),
        )
        # A separately captured observation may arrive after the download.
        # Retain the initial grade and never accept changes to the job itself.
        original = directory / "grade.json"
        supplement = directory / "observed-grade.json"
        if supplement.exists() or (
            original.exists()
            and result.get("reference")
            and not read(original).get("reference")
        ):
            initial = read(original)
            if any(
                initial.get(k) != result.get(k)
                for k in ("attempt", "metadata", "evidence", "receipt")
            ):
                raise ValueError("changed job before independent observation")
            if initial["verdict"] == "FAIL" and result["verdict"] != "FAIL":
                raise ValueError("cannot replace a failed grade")
            record(supplement, result)
        else:
            record(original, result)
        jobs[slot] = result
    return {"jobs": jobs, "series": {k: series(*v) for k, v in groups.items()}}
