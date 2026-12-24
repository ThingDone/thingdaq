"""Offline packet builder. Run with python -m tools.release140_packet --help.

Supply independently retained full revision and seal digests. No rig requests.
"""

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tarfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from thingdone_daq._generated import protocol_v3_constants as v3
from thingdone_daq.models_v3 import decode_v3_response
from thingdone_daq.protocol_v3 import decode_v3_frame

from firmware.tools import experiment_evidence as evidence
from firmware.tools import release140_admission as admission
from firmware.tools import release140_budget as budget
from firmware.tools import release140_freeze as freeze
from firmware.tools import release140_report as report
from firmware.tools.build_composite_usb import require_production
from firmware.tools.native_transitions import transition_cell
from firmware.tools.release140_bench import git, plan, read
from firmware.tools.release140_cases import fingerprint, measured_paths, settings_for
from firmware.tools.release140_grade import grade_transition_leg, valid_run_id
from firmware.tools.release140_plan import check_vcc_policy
from firmware.tools.release140_series import best_repeatable_hz, series

ROOT = freeze.base.REPOSITORY_ROOT
VERSION = freeze.VERSION
SDK = ("thingdone_daq-1.4.0-py3-none-any.whl", "thingdone_daq-1.4.0.tar.gz", "sdk.zip")
SUFFIX = {"serial": "", "composite": "-composite", "bare": "-composite-bare"}
DELIVERY = "host-delivery"
sha = freeze.base.sha256
EVIDENCE_ERRORS = (
    OSError,
    RuntimeError,
    ValueError,
    KeyError,
    IndexError,
    TypeError,
    AttributeError,
    subprocess.CalledProcessError,
    tarfile.TarError,
    zipfile.BadZipFile,
)


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def check_sdk(sources):
    with (
        zipfile.ZipFile(sources["sdk.zip"]) as sdk,
        zipfile.ZipFile(sources[SDK[0]]) as wheel,
        tarfile.open(sources[SDK[1]]) as sdist,
    ):
        runtime = {n: sdk.read(n) for n in sdk.namelist()}
        prefix = "thingdone_daq-1.4.0/src/"
        require(
            runtime
            == {n: wheel.read(n) for n in wheel.namelist() if n.endswith(".py")}
            == {
                m.name.removeprefix(prefix): sdist.extractfile(m).read()
                for m in sdist
                if m.isfile() and m.name.startswith(prefix) and m.name.endswith(".py")
            },
            "SDK distribution mismatch",
        )
        for metadata in (
            wheel.read("thingdone_daq-1.4.0.dist-info/METADATA"),
            sdist.extractfile("thingdone_daq-1.4.0/PKG-INFO").read(),
        ):
            require(b"Version: 1.4.0" in metadata.splitlines(), "SDK package version")


def check_profiles(profiles):
    from thingdone_daq._generated import protocol_v3_constants as v3
    from thingdone_daq.models_v3 import V3Settings

    for kind in ("serial", "composite"):
        pages = v3.SELECTABLE_CONFIGURATIONS
        if kind == "composite":
            pages = pages + v3.EXPERIMENTAL_CONFIGURATIONS
        require(
            profiles[kind]
            == [
                p.hex()
                for p in pages
                if V3Settings.from_bytes(p).cpu_profile == v3.CpuProfile.CPU_600MHZ
            ],
            "unapproved enabled settings",
        )


def inputs(path, seal, revision):
    sys.path.insert(0, str(ROOT / "firmware/tools"))
    try:
        from qualify_protocol_v3 import input_identity
    finally:
        sys.path.pop(0)
    require(
        re.fullmatch("[a-f0-9]{40}", revision) and sha(path) == seal,
        "candidate SHA or freeze seal",
    )
    f = read(path)
    require(f["revision"] == revision, "wrong candidate revision")
    if f["production"] != "GO" or "usb_release" in f:
        freeze.verify(path, seal, revision)
    else:
        for name, digest in f["files"].items():
            require(sha(ROOT / name) == digest, f"changed input {name}")
    require(
        git("merge-base", revision, "origin/main") == revision, "candidate outside main"
    )
    worker = admission.native.bundle_files(ROOT)
    measured = measured_paths(worker)
    measured.extend(n for n in f["files"] if n.startswith("firmware/tests/"))
    for tip in ("origin/main", "HEAD"):
        changed = git("diff", "--name-only", revision, tip, "--", *measured)
        require(
            not changed,
            f"measured inputs changed on {tip} since {revision}\n{changed}",
        )
    dirty = git("status", "--porcelain", "--", *measured)
    require(not dirty, f"dirty measured inputs for {revision}\n{dirty}")
    require(
        f["inputs"] == input_identity() and f["inputs"]["sdk_version"] == VERSION,
        "SDK or runner identity",
    )
    with zipfile.ZipFile(ROOT / f["worker"]) as z:
        require(
            sorted(z.namelist()) == sorted(worker)
            and all(z.read(k) == v for k, v in worker.items()),
            "native worker mismatch",
        )
    bundle = fingerprint({k: hashlib.sha256(v).hexdigest() for k, v in worker.items()})
    root = Path(f["roots"][0])
    sources = {n: root / ("dist" if n != "sdk.zip" else "") / n for n in SDK}
    for p in sources.values():
        require(sha(p) == f["files"][str(p.relative_to(ROOT))], "unsealed SDK")
    require(
        sha(sources["sdk.zip"]) == f["inputs"]["sdk_archive_sha256"],
        "SDK archive mismatch",
    )
    check_sdk(sources)
    check_profiles(f["profiles"])
    return f, bundle, sources


def images(f, sources):
    release = freeze.usb_release(f)
    kinds = set(f["manifests"])
    require(
        {"serial", "composite"} <= kinds <= SUFFIX.keys() and kinds == set(f["images"]),
        "unexpected selected images",
    )
    identities = {}
    for kind, name in f["manifests"].items():
        profile = "serial" if kind == "serial" else "composite"
        path = ROOT / name
        m, identity = admission.image(path, profile)
        usb = m["usb_profile"]
        require(
            identity.items() <= f["images"][kind].items()
            and identity["git_commit"] == f["revision"]
            and sha(path) == f["files"][name],
            "stale image",
        )
        require(
            m["public_protocol"]["firmware_version"] == [1, 4, 0]
            and m["public_protocol"]["protocol_version"] == 3,
            "incompatible firmware",
        )
        if kind == "bare":
            require(
                m["target"]["carrier"] == "bare"
                and usb["flexio4_mask"]
                and not usb.get("research_flags")
                and m["public_protocol"] == freeze.base.public_build_policy(),
                "unexpected bare profile",
            )
        else:
            freeze.selected_image(m, kind, f["revision"], release=release)
        if profile == "composite":
            require(usb["eligibility"] == f["identity"], "inconsistent allocation")
            if f.get("production") == "GO" or f["identity"]["production"]:
                require_production(m, usb["linked_descriptors"])
        require(path.parents[2].name == profile, "wrong budget root")
        budget.inspect(path.parents[3], profile)
        sources["firmware" + SUFFIX[kind] + ".ino.hex"] = path.with_name(
            "firmware.ino.hex"
        )
        identities[kind] = identity
    return identities


def schedule(root, f):
    rows = plan(root, f["revision"], False)["jobs"]
    scope = f.get("qualification_scope", "full")
    require(scope in ("full", DELIVERY), "unknown qualification scope")
    if scope == DELIVERY:
        # The planner defines the supported stock cases for this release.
        # Keep physical regression, recovery and 8 MS/s endurance on that pair.
        require(
            set(f["images"]) == {"serial", "composite"},
            "research image in host delivery",
        )

    def enabled(j):
        if scope == DELIVERY and (
            j["stimulus"] not in ("unstimulated", "synthetic")
            or j["experiment"] == "webusb"
        ):
            return False
        if j["profile"] == "flexio4" and "bare" in f["images"]:
            m = read(ROOT / f["manifests"]["bare"])
            return bool(
                m["usb_profile"]["flexio4_mask"]
                & (1 << (j["cells"][0]["rate_profile"] - 6))
            )
        return j["profile"] in ("usb", "serial") and (
            j["experiment"] != "rle" or j["name"].startswith("gpio8-8m-raw-")
        )

    return [j for j in rows if j["stage"] == "final" and enabled(j)]


def check_control_refusals(spec, binding, data, grade):
    """Retain v1.3.1 START refusals as negative controls, never as a passing job."""
    require(
        spec["stage"] == "control"
        and spec["experiment"] == "transitions"
        and binding["build"]["build_id"]
        == (
            "thingdaq-ccc054958b7f55a3"
            if spec["transport"] == "serial"
            else "thingdaq-786d3f00aba010c3"
        )
        and grade["verdict"] == "FAIL"
        and grade["reasons"]
        == [
            "failed or incomplete job",
            "failed or simulated worker",
            "incomplete or failed transition",
        ]
        and data["outcome"] == "TEST_FAIL"
        and data["exit_code"] == 1
        and data["resources_match"] is True
        and data["unthrottled"] is True
        and [r["case"] for r in data["evidence"]] == spec["cells"],
        "incomplete or wrong control matrix",
    )
    controls = {
        "native": {"read_size": spec["read_size"]},
        "vendor": {k: spec[k] for k in ("transfer_bytes", "in_transfers")},
    }
    refusals = 0
    for row in data["evidence"]:
        require(row["evidence_kind"] == "physical", "simulated control")
        if row["result"] == "PASS":
            require(
                not report.check_transitions(spec, [row], binding),
                "bad control transition",
            )
            continue
        raw = row["raw"]
        board = raw["board"]
        legs = raw["legs"]
        require(
            row["result"] == "FAIL"
            and len(legs) in (1, 2)
            and raw["simulated"] is False
            and board["simulated"] is False
            and board["build_id"] == binding["build"]["build_id"]
            and digest(board["hardware_serial"].encode()) == binding["board"]
            and raw["usb"]["negotiated_mbps"] == 480,
            "unverified control transition",
        )
        source, destination = map(transition_cell, row["case"]["transition"])
        if len(legs) == 2:
            first = dict(legs[0], errors=list(legs[0]["errors"]))
            grade_transition_leg(source, first, False, controls)
            require(
                first["role"] == "source"
                and first["cell"] == source
                and not first["errors"],
                "bad control source",
            )
        failed = legs[-1]
        cell = source if len(legs) == 1 else destination
        trace = failed["responses"]
        ids = [r["request_id"] for r in trace]
        require(
            failed["role"] == ("source" if len(legs) == 1 else "destination")
            and failed["cell"] == cell
            and cell["streams"] in ("adc", "combined")
            and failed["status"]["state"] == v3.DeviceState.STOPPED
            and failed["start_counters"]
            == {
                "adc_resource_conflicts": 0,
                "adc_start_errors": 1,
                "gpio_resource_conflicts": 0,
                "gpio_start_errors": 0,
            }
            and failed["settings_hex"]
            == failed["applied_settings_hex"]
            == settings_for(cell).to_bytes().hex()
            and failed["start_attempts"] == 1
            and not failed.get("trace_truncated")
            and [r["command"] for r in trace]
            == [
                "CONFIGURE",
                "GET_SETTINGS",
                "INFO",
                "GET_SETTINGS",
                "INFO",
                "START",
                "GET_STATUS",
                "GET_CARRIER",
            ]
            and len(set(ids)) == len(ids)
            and all(map(valid_run_id, ids))
            and all(
                "error" not in r
                and r["run_id"] == failed["status"]["run_id"]
                and r["error_code"]
                == (v3.ErrorCode.INTERNAL_ERROR if r["command"] == "START" else 0)
                for r in trace
            ),
            "bad control refusal trace",
        )
        start = decode_v3_response(
            decode_v3_frame(bytes.fromhex(trace[5]["response_hex"]))
        )
        message = f"DeviceCommandError: START_REQUEST request {start.request_id} failed with INTERNAL_ERROR"
        require(
            start.kind == v3.FrameKind.START_RESPONSE
            and start.error_code == v3.ErrorCode.INTERNAL_ERROR
            and start.request_id == ids[5]
            and start.run_id == failed["status"]["run_id"]
            and (len(legs) == 1 or start.run_id == legs[0]["run_id"])
            and raw["errors"] == failed["errors"] == [message],
            "unmatched control refusal",
        )
        refusals += 1
    require(refusals, "failed control without a refusal")
    return refusals


@dataclass
class Campaign:
    """Keep series local to a campaign and reject job reuse across all phases."""

    revision: str
    bundle: str
    owner: dict
    seen: set
    rows: list = field(default_factory=list)
    summaries: dict = field(default_factory=dict)
    refusals: dict = field(default_factory=dict)

    def regrade(self, spec, identity, *, comparison=False):
        check_vcc_policy(self.owner, spec)
        directory = Path(spec["evidence"])
        meta = read(directory / "attempt.json")
        b = meta["binding"]
        require(
            fingerprint(meta["spec"]) == fingerprint(spec)
            and meta["revision"] == self.revision
            and meta["simulated"] is False
            and meta["attempt"],
            "stale or simulated attempt",
        )
        rollback = self.owner["original_serial"]
        require(
            b["build"] == identity
            and b["bundle"] == self.bundle
            and b["board"] == digest(self.owner["hardware_serial"].encode())
            and b["recovery"] == rollback
            and identity["hex_sha256"] != rollback["hex_sha256"],
            "wrong image, worker, assignment or rollback",
        )
        data = read(directory / "job/summary.json")
        # physical verifies the sealed request, downloaded bytes, first START
        # traces for transitions, and the original Serial restoration.
        grade = report.physical(meta, data, self.rows, self.summaries)
        job = grade["job_id"]
        require(job and job not in self.seen, "reused job")
        self.seen.add(job)
        require(grade["restoration"] == "PASS", "unverified restoration")
        if comparison:
            self.refusals[spec["transport"]] = check_control_refusals(
                spec, b, data, grade
            )
        elif spec["stage"] != "trial":
            require(grade["verdict"] == "PASS", f"failed physical job {spec['name']}")
        return dict(
            grade,
            attempt=meta["attempt"],
            metadata=fingerprint(meta),
            evidence=fingerprint(data),
        )


def supporting_plan(root, revision, stages):
    document = plan(root, revision, False)
    require(
        fingerprint(read(root / "plan.json")) == fingerprint(document),
        "changed or simulated campaign plan",
    )
    return {j["slot"]: j for j in document["jobs"] if j["stage"] in stages}


def bound_image(bindings, stage, profile, expected, revision):
    path = Path(bindings[stage][profile])
    _, identity = admission.image(
        path, "serial" if profile == "serial" else "composite"
    )
    require(
        identity.items() <= expected.items() and identity["git_commit"] == revision,
        f"wrong {stage} {profile} image",
    )
    return identity


def supporting_summary(w, q, name):
    bindings = q.get("supporting_campaigns", {})
    require(isinstance(bindings, dict), "invalid supporting_campaigns")
    if name not in bindings:
        return read(w / name)

    ref = bindings[name]
    require(isinstance(ref, dict) and ref.get("path"), f"invalid binding for {name}")
    path = (w / ref["path"]).resolve()
    require(path.is_relative_to(w.resolve()), f"{name} outside working root")
    require(path.is_file(), f"missing campaign summary {path}")
    # Apply the strict evidence parser to the exact bytes covered by the seal.
    data = path.read_bytes()
    require(digest(data) == ref.get("sha256"), f"{name} SHA-256 mismatch")
    summary = json.loads(
        data.decode("utf-8"),
        object_pairs_hook=evidence._object_without_duplicates,
        parse_constant=evidence._reject_constant,
    )
    require(isinstance(summary, dict), f"{name} must contain one JSON object")
    return summary


def check_controls(w, f, q, bundle, ids, seen):
    result = supporting_summary(w, q, "controls/results.json")
    require(result.get("jobs") and result.get("images"), "missing control campaign")
    require(f["assignment"], "missing control assignment and rollback")
    path = Path(result["images"])
    root = path.parents[1]
    images = read(path)
    revision = f["revision"]
    require(
        result["revision"] == images["revision"] == revision,
        "comparison revision differs from freeze",
    )
    require(images["bundle"] == bundle, "comparison worker differs from freeze")
    specs = supporting_plan(root, revision, ("control", "candidate"))
    require(
        images["rollback"] == f["assignment"]["original_serial"]
        and result["baseline"] == result["transitions"] == "PASS"
        and result["physical_jobs"] == result["verified_restorations"] == len(specs)
        and len(result["jobs"]) == len(specs),
        "incomplete control or candidate results",
    )
    bindings = read(root / "bindings.json")
    builds = {}
    for stage, profile in sorted({(s["stage"], s["profile"]) for s in specs.values()}):
        expected = images[stage][profile]
        source = (
            f["original"][profile]["git_commit"] if stage == "control" else revision
        )
        identity = bound_image(bindings, stage, profile, expected, source)
        if stage == "control":
            require(
                identity.items() <= f["original"][profile].items(),
                "wrong baseline image",
            )
        else:
            kind = {"serial": "serial", "usb": "composite"}[profile]
            require(
                identity == ids[kind], f"candidate {profile} image differs from freeze"
            )
        builds[stage, profile] = identity

    campaign = Campaign(revision, bundle, f["assignment"], seen)
    for row in result["jobs"]:
        spec = specs.pop(row["job"]["slot"], None)
        require(
            spec is not None and fingerprint(spec) == fingerprint(row["job"]),
            "missing, repeated or changed control slot",
        )
        grade = campaign.regrade(
            spec,
            builds[spec["stage"], spec["profile"]],
            comparison=row["physical"] == "FAIL",
        )
        require(
            row["physical"] == grade["verdict"]
            and row["restoration"] == "PASS"
            and fingerprint(grade) == fingerprint(row["grade"]),
            "changed control grade",
        )
    require(
        campaign.refusals == result.get("control_start_refusals", {}),
        "unreported v1.3.1 refusals",
    )
    return campaign.refusals


def check_trials(w, f, q, bundle, seen):
    selection = supporting_summary(w, q, "trials/selection.json")
    current = selection.get("current", {})
    require(current.get("jobs"), "missing trial campaign")
    require(f["assignment"], "missing trial assignment and rollback")
    revision = selection["revision"]
    require(
        current["revision"] == revision
        and selection["baseline"] == selection["transitions"] == "PASS",
        "stale trial campaign or unverified controls",
    )
    root = Path(current["jobs"][0]["spec"]["evidence"]).parents[1]
    specs = supporting_plan(root, revision, ("trial",))
    bindings = read(root / "bindings.json")
    campaign = Campaign(revision, current.get("bundle", bundle), f["assignment"], seen)
    builds = {}
    count = 0
    for row in current["jobs"]:
        spec = specs.pop(row["spec"]["slot"], None)
        require(spec == row["spec"], "missing, repeated or changed trial slot")
        # The selection can include offline-only slots for deferred modes.
        # Regrade every retained live attempt, including unsuccessful trials.
        if row["physical"] == "UNVERIFIED" and not Path(spec["evidence"]).exists():
            continue
        profile = spec["profile"]
        if profile not in builds:
            builds[profile] = bound_image(
                bindings, "trial", profile, current["images"][profile], revision
            )
        grade = campaign.regrade(spec, builds[profile])
        require(
            row["planned_hex"] == builds[profile]["hex_sha256"]
            and row["physical"] == grade["verdict"]
            and all(row[k] == grade[k] for k in ("attempt", "metadata", "evidence"))
            and row["grade"] == fingerprint(grade),
            "changed trial grade",
        )
        count += 1
    require(
        count == selection["physical_jobs"] == selection["observed_restorations"]
        and not any(Path(s["evidence"]).exists() for s in specs.values()),
        "incomplete trial history",
    )
    groups, _ = series(campaign.rows, campaign.summaries)
    best = best_repeatable_hz(groups)
    claimed = selection["best_repeatable_hz"]
    require(
        best.get("gpio8_raw", 0) >= 8000000,
        "no independent GPIO8 RAW repeats for walking and counter "
        "at the same rate (8 MS/s minimum)",
    )
    require(
        best == {k: v for k, v in claimed.items() if v is not None},
        "changed trial rates",
    )


def check_endurance(campaign, expected):
    """Check every workload at every enabled rate, including lower FlexIO steps."""
    groups, _ = series(campaign.rows, campaign.summaries)
    complete = set()
    for group in groups:
        profile = group["profile"]
        for hz, rate in group["rates"].items():
            windows = rate["windows"]
            attempts = [
                (seconds, a)
                for seconds, window in windows.items()
                for a in window["attempts"]
            ]
            require(
                profile["kind"] == "physical"
                and not profile["throttled"]
                and sorted((s, a["repetition"]) for s, a in attempts)
                == [(10, 1), (60, 1), (60, 2), (600, 1)]
                and all(a["delivery"] == "PASS" for _, a in attempts),
                f"incomplete {profile['experiment']} {profile['stimulus']} series at {hz} Hz",
            )
            # Unstimulated controls exercise delivery but cannot establish a rate.
            if profile["stimulus"] != "unstimulated":
                require(
                    profile["coverage"] == "independent"
                    and all(w["verdict"] == "PASS" for w in windows.values()),
                    f"unverified {profile['stimulus']} series at {hz} Hz",
                )
            complete.update(a["job_id"] for _, a in attempts)
    require(complete == expected, "missing mandatory endurance jobs")


def check_usb(f, q):
    """Only a matching, independently sealed qualification can use the exception."""
    release = freeze.usb_release(f)
    if release is None:
        require("usb_release" not in q, "unexpected temporary USB qualification")
        require(
            f["identity"]["production"] is True and q["production"] is True,
            f["identity"].get("reason", "no production allocation"),
        )
    else:
        require(
            q.get("production") is False
            and fingerprint(q.get("usb_release")) == fingerprint(release),
            "temporary USB qualification mismatch",
        )
    return release


def qualify(w, cid, f, q, bundle, ids, errors, verdict):
    scope = f.get("qualification_scope", "full")
    require(
        scope == q.get("qualification_scope", "full"), "qualification scope mismatch"
    )
    release = None
    try:
        release = check_usb(f, q)
        if release is not None:
            verdict["usb_release"] = release
    except EVIDENCE_ERRORS as exc:
        errors["08"] = str(exc)
    seen = set()
    try:
        refusals = check_controls(w, f, q, bundle, ids, seen)
        if refusals:
            verdict["control_start_refusals"] = refusals
    except EVIDENCE_ERRORS as exc:
        errors.setdefault("10", str(exc))
    if scope == DELIVERY:
        require(not q.get("best_repeatable_hz"), "unverified rate claim")
    else:
        try:
            check_trials(w, f, q, bundle, seen)
        except EVIDENCE_ERRORS as exc:
            errors.setdefault("11", str(exc))
    if (
        not f["assignment"]
        or (f["production"] != "GO" and release is None)
        or f["internal"]
        or f["pending"]
    ):
        errors["12"] = "internal freeze or missing assignment and rollback binding"
    if f["assignment"]:
        owner = f["assignment"]
        require(
            owner["exclusive"] is True
            and owner["authorized"] is True
            and owner["restore"] is True
            and owner["flash"] is True,
            "unverified assignment",
        )
        _, original = admission.image(Path(owner["serial_manifest"]), "serial")
        require(
            original == owner["original_serial"] == q["rollback_reference"]
            and all(original["hex_sha256"] != i["hex_sha256"] for i in ids.values()),
            "unbound rollback",
        )
    jobs = schedule(w / "freeze" / cid / "campaign", f)
    require(
        jobs
        and fingerprint(jobs)
        == fingerprint(json.loads((ROOT / f["case_plan"]).read_text()))
        and [j["slot"] for j in jobs] == [r["slot"] for r in q["cases"]],
        "missing or changed mandatory slots",
    )
    campaign = Campaign(f["revision"], bundle, f["assignment"], seen)
    final_jobs = []
    endurance = set()
    tested = set()
    for spec, row in zip(jobs, q["cases"], strict=True):
        if (
            row["verdict"] != "PASS"
            or row["restoration"] != "PASS"
            or not row["attempt"]
        ):
            errors["13"] = "mandatory physical jobs or restorations incomplete"
            continue
        kind = {"serial": "serial", "usb": "composite", "flexio4": "bare"}[
            spec["profile"]
        ]
        grade = campaign.regrade(spec, ids[kind])
        require(
            grade["attempt"] == row["attempt"]
            and grade["job_id"] == row["job_id"]
            and grade["rankable"] is row["rankable"]
            and grade["evidence"] == row["evidence_sha256"],
            "changed physical job",
        )
        if spec["experiment"] in ("flexio4", "rle"):
            if spec["stimulus"] != "unstimulated":
                require(grade["rankable"], "missing independent verification")
            endurance.add(grade["job_id"])
        final_jobs.append(grade["job_id"])
        tested.add(kind)
    if (
        tested != set(ids)
        or q["verdict"] != "GO"
        or q["physical_passes"] != len(jobs)
        or q["physical_attempts"] != len(jobs)
    ):
        errors.setdefault("13", "qualification or counts failed")
    if "13" not in errors:
        check_endurance(campaign, endurance)
    return sorted(final_jobs)


def evaluate(w, cid, revision, seal, qualification):
    errors = {}
    verdict = {
        "candidate_id": cid,
        "revision": revision,
        "freeze_sha256": seal,
        "qualification_sha256": qualification,
        "reasons": errors,
    }
    sources = {}
    phase = "12"
    try:
        f, bundle, sources = inputs(w / "freeze" / cid / "freeze.json", seal, revision)
        verdict["images"] = images(f, sources)
        verdict["inventory"] = {
            n: f["files"][str(p.relative_to(ROOT))] for n, p in sources.items()
        }
        phase = "13"
        path = w / "final" / cid / "qualification.json"
        require(sha(path) == qualification, "qualification seal mismatch")
        q = read(path)
        require(
            q["candidate_id"] == cid
            and q["revision"] == revision
            and q["freeze_sha256"] == seal
            and q["worker_sha256"] == sha(ROOT / f["worker"])
            and q["plan_sha256"] == sha(ROOT / f["case_plan"]),
            "stale qualification",
        )
        for row in q["cases"]:
            if "offline" in row:
                for name, expected in row["offline"]["sha256"].items():
                    require(
                        sha(Path(row["offline"]["path"]) / name) == expected,
                        "changed offline evidence",
                    )
        errors.update(q.get("corrective_phases", {}))
        if f.get("qualification_scope") == DELIVERY:
            verdict["qualification_scope"] = DELIVERY
        verdict.update(
            worker_sha256=q["worker_sha256"],
            slots=[r["slot"] for r in q["cases"]],
            measured_seconds=q["measured_seconds"],
            physical_passes=q["physical_passes"],
            exclusions=q["exclusions"],
        )
        verdict["jobs"] = qualify(
            w, cid, f, q, bundle, verdict["images"], errors, verdict
        )
    except EVIDENCE_ERRORS as exc:
        errors[phase] = str(exc)
    verdict.update(
        verdict="HOLD" if errors else "GO", earliest_phase=min(errors, default=None)
    )
    return verdict, sources


def encode(data):
    return (json.dumps(data, indent=2, sort_keys=True) + "\n").encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def render(v, sources):
    require(v["verdict"] == "GO" and not v["reasons"], "not eligible")
    require(re.fullmatch("[0-9a-f]{40}", v["revision"]), "unsafe revision")
    labels = {}
    if "usb_release" in v:
        release = freeze.temporary_usb_release()
        require(
            fingerprint(v["usb_release"]) == fingerprint(release),
            "invalid public USB release",
        )
        labels["usb_release"] = release
    assets = {n: sources[n].read_bytes() for n in SDK}
    public = {}
    for kind, record in v["images"].items():
        suffix = SUFFIX[kind]
        name = f"firmware{suffix}.ino.hex"
        assets[name] = sources[name].read_bytes()
        require(
            re.fullmatch("thingdaq-[0-9a-f]{16}", record["build_id"])
            and digest(assets[name]) == record["hex_sha256"],
            "invalid build ID or HEX",
        )
        public[kind] = {
            "build_id": record["build_id"],
            "path": name,
            "sha256": record["hex_sha256"],
        }
        assets[f"build-manifest{suffix}.json"] = encode(
            dict(
                version=VERSION,
                protocol=3,
                revision=v["revision"],
                **public[kind],
                **labels,
            )
        )
    require(
        {n: digest(b) for n, b in assets.items() if n in SDK or n.endswith(".hex")}
        == v["inventory"],
        "changed SDK or HEX",
    )
    assets["release-validation.json"] = encode(
        {
            "verdict": "GO",
            **labels,
            **(
                {
                    "qualification_scope": DELIVERY,
                    "external_stimulus": "UNVERIFIED",
                    "independent_cadence": "UNVERIFIED",
                    "electrical": "UNVERIFIED",
                    "physical_webusb": "UNVERIFIED",
                }
                if v.get("qualification_scope") == DELIVERY
                else {}
            ),
            **(
                {"control_start_refusals": v["control_start_refusals"]}
                if v.get("control_start_refusals")
                else {}
            ),
            "physical_jobs": len(v["jobs"]),
            "restorations": len(v["jobs"]),
            "images": public,
        }
    )
    assets["release-manifest.json"] = encode(
        {
            "version": VERSION,
            **labels,
            "revision": v["revision"],
            "sha256": {n: digest(b) for n, b in assets.items()},
        }
    )
    assets["SHA256SUMS"] = "".join(
        f"{digest(b)}  {n}\n" for n, b in sorted(assets.items())
    ).encode()
    return assets


def verify(directory, expected):
    require(
        {p.name for p in directory.iterdir()} == set(expected),
        "packet inventory mismatch",
    )
    for name, data in expected.items():
        path = directory / name
        require(
            not path.is_symlink() and path.read_bytes() == data,
            f"checksum mismatch {name}",
        )


def write(out, v, sources):
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    if v["verdict"] == "GO":
        try:
            assets = render(v, sources)
            stage = out / ".staging"
            stage.mkdir()
            for name, data in assets.items():
                (stage / name).write_bytes(data)
            verify(stage, assets)
            stage.rename(out / "assets")
            v["checksums_sha256"] = digest(assets["SHA256SUMS"])
        except (ValueError, OSError, KeyError, freeze.base.BuildError) as exc:
            v.update(verdict="HOLD", reasons={"14": str(exc)}, earliest_phase="14")
    (out / "verdict.json").write_bytes(encode(v))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("working", type=Path)
    parser.add_argument("candidate")
    parser.add_argument("revision")
    parser.add_argument("freeze_sha256")
    parser.add_argument("qualification_sha256")
    args = parser.parse_args()
    if not re.fullmatch("[A-Za-z0-9][A-Za-z0-9._-]*", args.candidate):
        parser.error("invalid candidate ID")
    w = args.working.resolve()
    v, sources = evaluate(
        w, args.candidate, args.revision, args.freeze_sha256, args.qualification_sha256
    )
    out = w / "release" / args.candidate
    write(out, v, sources)
    print(v["verdict"], out, v["reasons"])
    return 0 if v["verdict"] == "GO" else 1


if __name__ == "__main__":
    sys.exit(main())
