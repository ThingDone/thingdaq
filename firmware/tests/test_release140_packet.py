"""Packet fixtures replace hardware and compiler boundaries with local records."""

import json
import subprocess
from pathlib import Path

import pytest
from thingdone_daq.models_v3 import V3Response

from firmware.tools import release140_series as ranking
from firmware.tools.release140_bench import windows
from tools import release140_packet as packet

REV = "a" * 40
SECRET = "/home/private/serial=1234"
RAW_8 = ("gpio8-8m-raw-walking", "gpio8-8m-raw-counter")


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(packet.encode(data))
    return path


@pytest.mark.parametrize(
    "tip,changed",
    [
        ("origin/main", "usb1/__init__.py"),
        ("HEAD", "firmware/soak/validator.py"),
        ("HEAD", "firmware/tests/test_frozen.py"),
    ],
)
def test_packet_checks_worker_and_frozen_tests(tmp_path, monkeypatch, tip, changed):
    path = save(
        tmp_path / "freeze.json",
        {
            "revision": REV,
            "production": "HOLD",
            "files": {"firmware/tests/test_frozen.py": "hash"},
        },
    )
    worker = {"usb1/__init__.py": b"binding", "firmware/soak/validator.py": b"worker"}
    monkeypatch.setattr(packet.freeze, "verify", lambda *a: None)
    monkeypatch.setattr(packet.admission.native, "bundle_files", lambda root: worker)

    def git(command, *args):
        if command == "merge-base":
            return REV
        if command == "diff" and tip in args:
            assert changed in args
            return changed
        return ""

    monkeypatch.setattr(packet, "git", git)
    with pytest.raises(ValueError, match=f"measured inputs changed on {tip}") as error:
        packet.inputs(path, packet.sha(path), REV)
    assert REV in str(error.value) and changed in str(error.value)


def physical(meta, data, rows, summaries):
    """Stand in for the native job grader, retaining real cases for series()."""
    if meta["spec"]["experiment"] in ("rle", "flexio4"):
        case = next(windows(meta))
        rows.append(
            dict(case=case, case_id=case["case_id"], attempt=meta["attempt"], **data)
        )
        summaries[case["case_id"], meta["attempt"]] = data
    return data


def assessed(row, summary):
    assert summary["job_id"] == row["job_id"]
    referenced = row["case"]["stimulus"] != "unstimulated"
    return {
        "attempt": row["attempt"],
        "job_id": row["job_id"],
        "repetition": row["case"]["repetition"],
        "kind": "physical",
        "delivery": row["verdict"],
        "failed": row["verdict"] == "FAIL",
        "throttled": False,
        "cadence": "PASS" if referenced else "UNVERIFIED",
        "pin_values": "PASS" if referenced else "UNVERIFIED",
        "metrics": dict.fromkeys(ranking.METRICS, 1) if row["rankable"] else {},
    }


def job(spec, build, rollback, revision, *, bundle="worker", split=False, failed=False):
    directory = Path(spec["evidence"])
    fixture = "B" if split and spec["repetition"] == 2 else "A"
    binding = {
        "board": packet.digest(b"1"),
        "build": build,
        "recovery": rollback,
        "bundle": bundle,
        "cpus": 2,
        "build_flags": [],
        "options": {"reference": {"fixture_id": fixture}},
    }
    if spec["experiment"] == "flexio4":
        binding["capture"] = {"clock": {}}
    meta = {
        "binding": binding,
        "spec": spec,
        "attempt": spec["slot"],
        "simulated": False,
        "revision": revision,
    }
    save(directory / "attempt.json", meta)
    data = {
        "job_id": "job-" + spec["slot"],
        "verdict": "FAIL" if failed else "PASS",
        "restoration": "PASS",
        "rankable": not failed and spec["stimulus"] != "unstimulated",
        "evidence": [{"raw": {"final_status": {}}}],
    }
    save(directory / "job/summary.json", data)
    return dict(
        data,
        attempt=meta["attempt"],
        metadata=packet.fingerprint(meta),
        evidence=packet.fingerprint(data),
    )


def support(
    w, f, *, comparison_fault=None, split_trial=False, trials=RAW_8, failed_repeat=None
):
    rollback = f["assignment"]["original_serial"]
    revision = "b" * 40 if comparison_fault == "revision" else f["revision"]
    bundle = "other" if comparison_fault == "worker" else "worker"
    root = w / "controls" / revision[:7]
    plan = packet.plan(root, revision, False)
    save(root / "plan.json", plan)
    images = {"revision": revision, "bundle": bundle, "rollback": rollback}
    bindings = {}
    for stage in ("control", "candidate"):
        images[stage] = {}
        bindings[stage] = {}
        for profile, kind in (("serial", "serial"), ("usb", "composite")):
            if stage == "control":
                build = f["original"][profile]
            else:
                build = f["images"][kind]
                if comparison_fault == "revision":
                    build = dict(build, git_commit=revision)
                elif comparison_fault == "image":
                    digest = packet.fingerprint(["other", kind])
                    build = dict(
                        build,
                        build_id="thingdaq-" + digest[:16],
                        hex_sha256=digest,
                        manifest_sha256=packet.fingerprint(["manifest", kind]),
                    )
            images[stage][profile] = build
            bindings[stage][profile] = str(save(root / stage / profile, build))
    save(root / "bindings.json", bindings)
    records = []
    for spec in plan["jobs"]:
        if spec["stage"] in bindings:
            build = images[spec["stage"]][spec["profile"]]
            grade = job(spec, build, rollback, revision, bundle=bundle)
            records.append(
                {"job": spec, "grade": grade, "physical": "PASS", "restoration": "PASS"}
            )
    save(
        w / "controls/results.json",
        {
            "revision": revision,
            "images": str(save(root / "controls/images.json", images)),
            "baseline": "PASS",
            "transitions": "PASS",
            "physical_jobs": len(records),
            "verified_restorations": len(records),
            "jobs": records,
        },
    )

    revision = "c" * 40
    root = w / "trials" / revision[:7]
    plan = packet.plan(root, revision, False)
    save(root / "plan.json", plan)
    build = dict(f["images"]["composite"], git_commit=revision)
    save(root / "bindings.json", {"trial": {"usb": str(save(root / "usb", build))}})
    records = []
    for spec in plan["jobs"]:
        series_name = spec["name"].rsplit("-", 1)[0]
        if spec["stage"] == "trial" and series_name in trials:
            grade = job(
                spec,
                build,
                rollback,
                revision,
                split=split_trial,
                failed=series_name == failed_repeat and spec["repetition"] == 2,
            )
            records.append(
                {
                    "spec": spec,
                    "physical": grade["verdict"],
                    "planned_hex": build["hex_sha256"],
                    "attempt": grade["attempt"],
                    "metadata": grade["metadata"],
                    "evidence": grade["evidence"],
                    "grade": packet.fingerprint(grade),
                }
            )
    save(
        w / "trials/selection.json",
        {
            "revision": revision,
            "baseline": "PASS",
            "transitions": "PASS",
            "best_repeatable_hz": {"gpio8_raw": 8000000},
            "physical_jobs": len(records),
            "observed_restorations": len(records),
            "current": {
                "revision": revision,
                "jobs": records,
                "images": {"usb": build},
            },
        },
    )


def campaign(
    w,
    monkeypatch,
    bare=False,
    *,
    aggregates=False,
    split=None,
    scope=None,
    **trial_options,
):
    monkeypatch.setattr(packet, "ROOT", w)
    sources = {n: save(w / n, n) for n in packet.SDK}
    ids = {}
    manifests = {}
    for kind, suffix in packet.SUFFIX.items():
        if kind == "bare" and not bare:
            continue
        name = f"firmware{suffix}.ino.hex"
        sources[name] = save(w / name, kind)
        ids[kind] = {
            "build_id": "thingdaq-" + packet.sha(sources[name])[:16],
            "hex_sha256": packet.sha(sources[name]),
            "git_commit": REV,
            "manifest_sha256": "manifest-" + kind,
            "serial": SECRET,
        }
        manifests[kind] = str(save(w / kind, {"usb_profile": {"flexio4_mask": 1}}))
    rollback = {"hex_sha256": "old"}
    monkeypatch.setattr(
        packet.admission,
        "image",
        lambda path, profile: (
            {},
            rollback if str(path) == SECRET else packet.read(path),
        ),
    )
    f = {
        "identity": {"production": True},
        "production": "GO",
        "revision": REV,
        "internal": False,
        "pending": [],
        "assignment": {
            "exclusive": True,
            "authorized": True,
            "restore": True,
            "flash": True,
            "hardware_serial": "1",
            "original_serial": rollback,
            "serial_manifest": SECRET,
        },
        "images": ids,
        "original": {
            profile: {
                "git_commit": "fddfd6a" + "1" * 33,
                "build_id": "thingdaq-" + suffix,
                "hex_sha256": "control-" + profile,
                "manifest_sha256": "manifest-" + profile,
            }
            for profile, suffix in (
                ("serial", "ccc054958b7f55a3"),
                ("usb", "786d3f00aba010c3"),
            )
        },
        "manifests": manifests,
        "files": {n: packet.sha(p) for n, p in sources.items()},
        "worker": str(save(w / "worker", 1)),
    }
    if aggregates:
        save(
            w / "controls/results.json",
            {
                "baseline": "PASS",
                "transitions": "PASS",
                "physical_jobs": 8,
                "verified_restorations": 8,
            },
        )
        save(
            w / "trials/selection.json", {"best_repeatable_hz": {"gpio8_raw": 8000000}}
        )
    else:
        support(w, f, split_trial=split == "trial", **trial_options)
    if scope is not None:
        f["qualification_scope"] = scope
    specs = packet.schedule(w / "freeze/id/campaign", f)
    f["case_plan"] = str(save(w / "selected", specs))
    cases = []
    for spec in specs:
        kind = {"serial": "serial", "usb": "composite", "flexio4": "bare"}[
            spec["profile"]
        ]
        grade = job(spec, ids[kind], rollback, REV, split=spec["name"] == split)
        cases.append(
            dict(slot=spec["slot"], evidence_sha256=grade.pop("evidence"), **grade)
        )
    q = {
        "candidate_id": "id",
        "revision": REV,
        "production": True,
        "freeze_sha256": "seal",
        "worker_sha256": packet.sha(w / "worker"),
        "plan_sha256": packet.sha(w / "selected"),
        "physical_attempts": len(specs),
        "physical_passes": len(specs),
        "measured_seconds": 1,
        "exclusions": ["disabled adaptive RLE"],
        "rollback_reference": rollback,
        "cases": cases,
        "verdict": "GO",
    }
    if scope is not None:
        q["qualification_scope"] = scope
    monkeypatch.setattr(packet, "inputs", lambda *a: (f, "worker", sources))
    monkeypatch.setattr(packet, "images", lambda *a: ids)
    monkeypatch.setattr(packet.report, "physical", physical)
    monkeypatch.setattr(ranking, "assess", assessed)
    return f, q


def run(w, q):
    path = save(w / "final/id/qualification.json", q)
    return packet.evaluate(w, "id", REV, "seal", packet.sha(path))


def test_host_delivery_keeps_physical_jobs_and_reports_limits(tmp_path, monkeypatch):
    f, q = campaign(tmp_path, monkeypatch, scope=packet.DELIVERY, trials=())
    specs = packet.schedule(tmp_path, f)
    assert len(specs) == 29
    assert {j["stimulus"] for j in specs} == {"unstimulated", "synthetic"}
    assert {j["name"] for j in specs} >= {
        "serial-transitions",
        "usb-transitions",
        "read-pause",
        "lease-expiry",
        "reset-reconnect",
        "gpio8-8m-raw-unstimulated-600s",
    }
    verdict, sources = run(tmp_path, q)
    assert verdict["verdict"] == "GO", verdict
    validation = json.loads(packet.render(verdict, sources)["release-validation.json"])
    assert validation["physical_jobs"] == validation["restorations"] == 29
    assert validation["qualification_scope"] == packet.DELIVERY
    assert all(
        validation[k] == "UNVERIFIED"
        for k in (
            "external_stimulus",
            "independent_cadence",
            "physical_webusb",
            "electrical",
        )
    )


@pytest.mark.parametrize(
    "fault", ["allocation", "scope", "rate", "restoration", "endurance", "transitions"]
)
def test_host_delivery_rejects_incomplete_evidence(tmp_path, monkeypatch, fault):
    f, q = campaign(tmp_path, monkeypatch, scope=packet.DELIVERY, trials=())
    if fault == "allocation":
        f["identity"]["production"] = False
    elif fault == "scope":
        del q["qualification_scope"]
    elif fault == "rate":
        q["best_repeatable_hz"] = {"gpio8_raw": 8000000}
    elif fault == "restoration":
        q["cases"][0]["restoration"] = "UNVERIFIED"
    else:
        name = (
            "serial-transitions"
            if fault == "transitions"
            else "gpio8-8m-raw-unstimulated-600s"
        )
        i = next(
            i for i, s in enumerate(packet.schedule(tmp_path, f)) if s["name"] == name
        )
        q["cases"][i]["verdict"] = "FAIL"
    assert run(tmp_path, q)[0]["verdict"] == "HOLD"


def test_delivery_excludes_research_profiles_and_unknown_scopes(tmp_path):
    f = {
        "revision": REV,
        "qualification_scope": packet.DELIVERY,
        "images": dict.fromkeys(packet.SUFFIX),
    }
    with pytest.raises(ValueError, match="research image"):
        packet.schedule(tmp_path, f)
    with pytest.raises(ValueError, match="unknown qualification"):
        packet.schedule(tmp_path, dict(f, qualification_scope="unknown"))


@pytest.fixture
def control_refusal():
    v3 = packet.v3
    cell = packet.transition_cell("adc")
    settings = packet.settings_for(cell).to_bytes().hex()
    case = {"transition": ["adc", "gpio8"], "pass": 1}
    spec = {
        "stage": "control",
        "experiment": "transitions",
        "transport": "usb",
        "read_size": 65536,
        "in_transfers": 8,
        "transfer_bytes": 16384,
        "cells": [case],
    }
    build = "thingdaq-786d3f00aba010c3"
    binding = {"build": {"build_id": build}, "board": packet.digest(b"1")}
    board = {"hardware_serial": "1", "build_id": build, "simulated": False}
    responses = [
        {"command": name, "request_id": i, "run_id": 2, "error_code": 0}
        for i, name in enumerate(
            (
                "CONFIGURE",
                "GET_SETTINGS",
                "INFO",
                "GET_SETTINGS",
                "INFO",
                "START",
                "GET_STATUS",
                "GET_CARRIER",
            ),
            start=1,
        )
    ]
    response = V3Response(
        v3.FrameKind.START_RESPONSE,
        6,
        2,
        v3.ResponseStatus.ERROR,
        v3.ErrorCode.INTERNAL_ERROR,
    )
    responses[5].update(
        error_code=int(response.error_code), response_hex=response.to_bytes().hex()
    )
    errors = ["DeviceCommandError: START_REQUEST request 6 failed with INTERNAL_ERROR"]
    leg = {
        "role": "source",
        "cell": cell,
        "settings_hex": settings,
        "applied_settings_hex": settings,
        "responses": responses,
        "start_attempts": 1,
        "errors": list(errors),
        "status": {"state": int(v3.DeviceState.STOPPED), "run_id": 2},
        "start_counters": {
            "adc_resource_conflicts": 0,
            "adc_start_errors": 1,
            "gpio_start_errors": 0,
            "gpio_resource_conflicts": 0,
        },
    }
    raw = {
        "board": board,
        "simulated": False,
        "usb": {"negotiated_mbps": 480},
        "errors": errors,
        "legs": [leg],
    }
    data = {
        "outcome": "TEST_FAIL",
        "exit_code": 1,
        "resources_match": True,
        "unthrottled": True,
        "evidence": [
            {"case": case, "evidence_kind": "physical", "result": "FAIL", "raw": raw}
        ],
    }
    grade = {
        "verdict": "FAIL",
        "reasons": [
            "failed or incomplete job",
            "failed or simulated worker",
            "incomplete or failed transition",
        ],
    }
    return spec, binding, data, grade


def test_control_refusal_preserves_failure(control_refusal):
    assert packet.check_control_refusals(*control_refusal) == 1
    assert control_refusal[-1]["verdict"] == "FAIL"


@pytest.mark.parametrize(
    "fault",
    [
        "candidate",
        "final",
        "baseline",
        "image",
        "retry",
        "refusal",
        "missing",
        "throttled",
        "resource",
        "source",
        "other error",
        "epoch",
        "simulation",
        "crc",
    ],
)
def test_control_refusal_never_excuses_other_failures(control_refusal, fault):
    spec, binding, data, grade = control_refusal
    raw = data["evidence"][0]["raw"]
    leg = raw["legs"][0]
    if fault in ("candidate", "final"):
        spec["stage"] = fault
    elif fault == "baseline":
        spec["experiment"] = "baseline"
    elif fault == "image":
        binding["build"]["build_id"] = "unknown"
    elif fault == "retry":
        leg["start_attempts"] = 2
    elif fault == "refusal":
        leg["responses"][5]["error_code"] = 0
    elif fault == "missing":
        data["evidence"] = []
    elif fault == "throttled":
        data["unthrottled"] = False
    elif fault == "resource":
        leg["start_counters"]["adc_resource_conflicts"] = 1
    elif fault == "source":
        leg["role"] = "destination"
    elif fault == "other error":
        raw["errors"].append("unexpected STOP")
    elif fault == "epoch":
        leg["status"]["run_id"] += 1
    elif fault == "simulation":
        raw["simulated"] = True
    elif fault == "crc":
        leg["responses"][5]["response_hex"] = "0000"
    with pytest.raises(ValueError):
        packet.check_control_refusals(spec, binding, data, grade)


def bind_summary(w, q, name, summary):
    path = save(w / "candidate" / name, summary)
    q.setdefault("supporting_campaigns", {})[name] = {
        "path": str(path),
        "sha256": packet.sha(path),
    }
    return path


@pytest.mark.parametrize("bound_passes", [True, False])
def test_qualification_selects_supporting_campaigns(
    tmp_path, monkeypatch, bound_passes
):
    _, q = campaign(tmp_path, monkeypatch)
    for name in ("controls/results.json", "trials/selection.json"):
        fixed = tmp_path / name
        passing = packet.read(fixed)
        failing = dict(passing, baseline="FAIL")
        bind_summary(tmp_path, q, name, passing if bound_passes else failing)
        if bound_passes:
            save(fixed, failing)

    v, _ = run(tmp_path, q)
    assert v["verdict"] == ("GO" if bound_passes else "HOLD")
    assert set(v["reasons"]) == (set() if bound_passes else {"10", "11"})


def test_partial_campaign_binding_uses_fixed_path_only_for_unbound_phase(
    tmp_path, monkeypatch
):
    _, q = campaign(tmp_path, monkeypatch)
    name = "controls/results.json"
    path = bind_summary(tmp_path, q, name, packet.read(tmp_path / name))
    q["supporting_campaigns"][name]["path"] = str(path.relative_to(tmp_path))
    save(tmp_path / name, {})
    save(tmp_path / "trials/selection.json", {})
    v, _ = run(tmp_path, q)
    assert v["reasons"] == {"11": "missing trial campaign"}


@pytest.mark.parametrize(
    "name,phase", [("controls/results.json", "10"), ("trials/selection.json", "11")]
)
@pytest.mark.parametrize("fault", ["missing", "changed", "outside", "symlink", "empty"])
def test_invalid_supporting_campaign(tmp_path, monkeypatch, name, phase, fault):
    w = tmp_path / "Working"
    _, q = campaign(w, monkeypatch)
    path = bind_summary(w, q, name, packet.read(w / name))
    binding = q["supporting_campaigns"][name]
    if fault == "missing":
        binding["path"] = str(path.with_name("missing.json"))
    elif fault == "changed":
        path.write_bytes(path.read_bytes()[:-1] + b" ")
    elif fault == "empty":
        binding.clear()
    else:
        outside = path.rename(tmp_path / path.name)
        if fault == "symlink":
            path.symlink_to(outside)
        else:
            binding["path"] = str(outside)

    v, _ = run(w, q)
    assert v["verdict"] == "HOLD"
    assert set(v["reasons"]) == {phase}


def test_aggregates_without_supporting_jobs(tmp_path, monkeypatch):
    _, q = campaign(tmp_path, monkeypatch, aggregates=True)
    v, _ = run(tmp_path, q)
    assert v["verdict"] == "HOLD"
    assert set(v["reasons"]) == {"10", "11"}


@pytest.mark.parametrize(
    "split,phase",
    [
        ("gpio8-8m-raw-counter-60s", "13"),
        ("flexio4-8m-counter-60s", "13"),
        ("trial", "11"),
    ],
)
def test_incompatible_repeats(tmp_path, monkeypatch, split, phase):
    _, q = campaign(
        tmp_path, monkeypatch, bare=split.startswith("flexio4"), split=split
    )
    v, _ = run(tmp_path, q)
    assert v["verdict"] == "HOLD"
    assert set(v["reasons"]) == {phase}
    assert ("series" if phase == "13" else "repeats") in v["reasons"][phase]


@pytest.mark.parametrize("stage", ["control", "candidate"])
@pytest.mark.parametrize("transport", ["serial", "usb"])
def test_transition_regrade_vetoes_cached_pass(tmp_path, monkeypatch, stage, transport):
    _, q = campaign(tmp_path, monkeypatch)

    def refused_start(meta, data, rows, summaries):
        spec = meta["spec"]
        if spec["stage"] == stage and spec["name"] == transport + "-transitions":
            assert len(spec["cells"]) == 40
            return dict(data, verdict="FAIL", reasons=["expected exactly one START"])
        return physical(meta, data, rows, summaries)

    monkeypatch.setattr(packet.report, "physical", refused_start)
    v, _ = run(tmp_path, q)
    assert v["verdict"] == "HOLD"
    assert transport + "-transitions" in v["reasons"]["10"]


@pytest.mark.parametrize(
    "fault",
    [
        "duplicate slot",
        "count",
        "simulated",
        "build",
        "board",
        "bundle",
        "recovery",
        "changed evidence",
        "restoration",
        "reused job",
    ],
)
def test_control_evidence(tmp_path, monkeypatch, fault):
    _, q = campaign(tmp_path, monkeypatch)
    path = tmp_path / "controls/results.json"
    result = packet.read(path)
    row = result["jobs"][-1]
    directory = Path(row["job"]["evidence"])
    if fault == "duplicate slot":
        result["jobs"][-1] = result["jobs"][0]
    elif fault == "count":
        result["physical_jobs"] = result["verified_restorations"] = 1
    elif fault in ("changed evidence", "restoration", "reused job"):
        summary = directory / "job/summary.json"
        data = packet.read(summary)
        if fault == "changed evidence":
            data["extra"] = True
        elif fault == "restoration":
            data["restoration"] = "FAIL"
        else:
            data["job_id"] = result["jobs"][0]["grade"]["job_id"]
        save(summary, data)
    else:
        meta = packet.read(directory / "attempt.json")
        if fault == "simulated":
            meta["simulated"] = True
        else:
            meta["binding"][fault] = "different"
        save(directory / "attempt.json", meta)
        row["grade"]["metadata"] = packet.fingerprint(meta)
    save(path, result)
    v, _ = run(tmp_path, q)
    assert v["verdict"] == "HOLD"
    assert set(v["reasons"]) == {"10"}


@pytest.mark.parametrize(
    "fault",
    ["inflated", "missing repeat", "changed grade", "simulation", "rle", "baseline"],
)
def test_trial_evidence(tmp_path, monkeypatch, fault):
    _, q = campaign(tmp_path, monkeypatch)
    path = tmp_path / "trials/selection.json"
    selection = packet.read(path)
    records = selection["current"]["jobs"]
    if fault == "inflated":
        selection["best_repeatable_hz"]["gpio8_raw"] = 12000000
    elif fault == "baseline":
        selection["baseline"] = "UNVERIFIED"
    elif fault == "rle":
        selection["best_repeatable_hz"]["gpio8_rle_auto"] = 8000000
    elif fault == "missing repeat":
        records.pop()
        selection["physical_jobs"] = selection["observed_restorations"] = len(records)
    elif fault == "changed grade":
        records[-1]["grade"] = "stale"
    else:
        attempt = Path(records[-1]["spec"]["evidence"]) / "attempt.json"
        save(attempt, dict(packet.read(attempt), simulated=True))
    save(path, selection)
    v, _ = run(tmp_path, q)
    assert v["verdict"] == "HOLD"
    assert set(v["reasons"]) == {"11"}


@pytest.mark.parametrize(
    "trials,failed_repeat",
    [
        (("gpio8-8m-raw-constant",), None),
        ((*RAW_8, "gpio8-8m-raw-constant"), "gpio8-8m-raw-counter"),
        (("gpio8-8m-raw-walking", "gpio8-12m-raw-counter"), None),
        (("gpio8-8m-raw-counter", "gpio8-8m-compressed-walking"), None),
    ],
    ids=[
        "constant-only",
        "failed-counter-repeat",
        "different-rates",
        "different-policies",
    ],
)
def test_trial_requires_both_stimuli(tmp_path, monkeypatch, trials, failed_repeat):
    _, q = campaign(tmp_path, monkeypatch, trials=trials, failed_repeat=failed_repeat)
    v, _ = run(tmp_path, q)
    assert v["verdict"] == "HOLD"
    assert set(v["reasons"]) == {"11"}
    assert "no independent GPIO8 RAW repeats" in v["reasons"]["11"]


def test_trial_keeps_highest_common_rate(tmp_path, monkeypatch):
    trials = (*RAW_8, "gpio8-8m-raw-constant", "gpio8-12m-raw-walking")
    _, q = campaign(tmp_path, monkeypatch, trials=trials)
    v, _ = run(tmp_path, q)
    assert v["verdict"] == "GO", v


@pytest.mark.parametrize("bare", [False, True])
def test_packet(tmp_path, monkeypatch, bare):
    _, q = campaign(tmp_path, monkeypatch, bare)
    v, s = run(tmp_path, q)
    assert v["verdict"] == "GO", v
    out = tmp_path / "output"
    packet.write(out, v, s)
    assets = out / "assets"
    expected = packet.render(v, s)
    assert len(expected) == (12 if bare else 10)
    assert SECRET.encode() not in b"".join(expected.values())
    assert ("firmware-composite-bare.ino.hex" in expected) == bare
    packet.verify(assets, expected)
    subprocess.run(["sha256sum", "-c", "SHA256SUMS"], cwd=assets, check=True)
    with pytest.raises(FileExistsError):
        packet.write(out, v, s)
    (assets / "release-validation.json").write_text(SECRET)
    with pytest.raises(ValueError, match="checksum"):
        packet.verify(assets, expected)


@pytest.mark.parametrize(
    "fault",
    [
        "allocation",
        "recovery",
        "reuse",
        "missing",
        "source",
        "simulation",
        "failed rate",
        "stale rank",
        "image",
        "sdk",
        "leak",
        "bare",
    ],
)
def test_hold(tmp_path, monkeypatch, fault):
    f, q = campaign(tmp_path, monkeypatch, fault == "bare")
    row = q["cases"][0]
    if fault == "allocation":
        f["identity"]["production"] = False
    elif fault == "recovery":
        row["restoration"] = None
    elif fault == "reuse":
        path = tmp_path / "freeze/id/campaign/jobs" / row["slot"] / "job/summary.json"
        row["job_id"] = q["cases"][1]["job_id"]
        data = dict(packet.read(path), job_id=row["job_id"])
        save(path, data)
        row["evidence_sha256"] = packet.fingerprint(data)
    elif fault == "missing":
        q["cases"].pop()
    elif fault == "source":
        q["revision"] = "old"
    elif fault == "simulation":
        path = tmp_path / "freeze/id/campaign/jobs" / row["slot"] / "attempt.json"
        save(path, dict(packet.read(path), simulated=True))
    elif fault == "stale rank":
        next(case for case in q["cases"] if case["rankable"])["rankable"] = False
    elif fault in ("failed rate", "bare"):
        profile = "flexio4" if fault == "bare" else "usb"
        i = next(
            i
            for i, j in enumerate(json.loads((tmp_path / "selected").read_text()))
            if j["profile"] == profile and j["experiment"] in ("rle", "flexio4")
        )
        q["cases"][i]["verdict"] = "FAIL"
    elif fault == "leak":
        f["images"]["serial"]["build_id"] = SECRET
    v, s = run(tmp_path, q)
    if fault in ("image", "sdk"):
        s["sdk.zip" if fault == "sdk" else "firmware.ino.hex"].write_bytes(b"altered")
    out = tmp_path / "out"
    packet.write(out, v, s)
    assert v["verdict"] == "HOLD" and v["earliest_phase"]
    assert list(out.iterdir()) == [out / "verdict.json"]


@pytest.mark.parametrize("version,protocol", [([1, 3, 1], 3), ([1, 4, 0], 2)])
def test_version_pair(tmp_path, monkeypatch, version, protocol):
    path = save(tmp_path / "manifest", {})
    identity = {"git_commit": REV}
    manifest = {
        "usb_profile": {},
        "public_protocol": {"firmware_version": version, "protocol_version": protocol},
    }
    monkeypatch.setattr(packet.admission, "image", lambda *a: (manifest, identity))
    kinds = ["serial", "composite"]
    f = {
        "revision": REV,
        "files": {str(path): packet.sha(path)},
        "manifests": dict.fromkeys(kinds, str(path)),
        "images": dict.fromkeys(kinds, identity),
    }
    with pytest.raises(ValueError, match="incompatible"):
        packet.images(f, {})


def test_falsely_advertised_page():
    with pytest.raises(ValueError, match="unapproved"):
        packet.check_profiles({"serial": ["12MS/s"]})
