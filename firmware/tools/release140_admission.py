"""Exclusive assignment, sealed native inputs and serialized tracking."""

import json
import os
import pwd
import re
import subprocess
import time
import uuid
import zipfile
from pathlib import Path

from firmware.tools import run_native_usb_benchmark as native
from firmware.tools.experiment_evidence import (
    EvidenceError,
    load_json_object,
    sha256_file,
)
from firmware.tools.release140_bench import git, record
from firmware.tools.release140_cases import (
    fingerprint,
    measured_paths,
    restored,
    stimulus_patterns,
)
from firmware.tools.release140_plan import check_vcc_policy
from firmware.tools.release140_static import authorization
from firmware.tools.run_input_isolation import digest, verify_hex

ROOT = native.ROOT


def image(path, profile):
    manifest = load_json_object(path)
    source = manifest["source"]
    data = path.with_name("firmware.ino.hex").read_bytes()
    if (
        sum(record["path"] == "firmware.ino.hex" for record in manifest["artifacts"])
        != 1
    ):
        raise ValueError("missing or ambiguous HEX record")
    verify_hex(data, manifest)
    usb = manifest["usb_profile"]
    if (
        source["firmware_inputs_clean"] is not True
        or source.get("firmware_input_changes")
        or usb["name"] != profile
        or usb.get("capacity_source")
        or source["build_id"] != "thingdaq-" + source["source_id"][:16]
    ):
        raise ValueError("unexpected or diagnostic firmware identity")
    return manifest, {
        "git_commit": source["git_commit"],
        "build_id": source["build_id"],
        "manifest_sha256": sha256_file(path),
        "hex_sha256": digest(data),
    }


def assignment(working, service):
    """Read the operator's current exclusive assignment. Never mine old jobs."""
    record = load_json_object(working / "assignment.json")
    if (
        record.get("authorized") is not True
        or record.get("owner") != pwd.getpwuid(os.getuid()).pw_name
        or record.get("exclusive") is not True
        or record.get("board") != native.rig.BOARD
        or record.get("service") != service
        or not re.fullmatch(r"https?://[\w.-]+(:[0-9]+)?", service)
        or not re.fullmatch("[0-9]+", record.get("hardware_serial", ""))
        or record.get("flash") is not True
        or record.get("restore") is not True
        or not native.rig.valid_timestamp(record.get("expires_at"))
        or record["expires_at"] <= time.time() + 900
    ):
        raise ValueError(
            "no current exclusive assignment for this service, board and owner"
        )
    path = Path(record["serial_manifest"])
    _, serial = image(path, "serial")
    if serial != record["original_serial"]:
        raise ValueError("Serial recovery differs from original assignment")
    return record


def permissions(owner, spec, manifest):
    mode = spec["experiment"]
    opts = {
        "budget": spec["planned_program_seconds"],
        "mode": mode,
        "stimulus": spec["stimulus"],
        "expires_at": owner["expires_at"],
    }
    if spec["stimulus"] not in ("unstimulated", "synthetic"):
        ref = owner.get("stimuli", {}).get(spec["stimulus"], {})
        cell = spec["cells"][0]
        stimulus_patterns(
            spec["stimulus"],
            dict(ref, request_id=spec["slot"], v3_settings_hex=spec["settings"][0]),
            dict(
                cell, v3_settings_hex=spec["settings"][0], gpio_width_bits=cell["width"]
            ),
            spec["slot"],
        )
        if (
            owner.get("pins") != "external"
            or ref.get("authorized") is not True
            or not ref.get("instrument")
            or not ref.get("fixture_id")
        ):
            raise ValueError("missing authorized stimulus")
        opts["reference"] = ref
    elif owner.get("pins") != "unstimulated":
        raise ValueError("unstimulated inputs required")
    if mode == "static":
        bank = spec["cells"][0]["bank"]
        opts["bank"] = {"mode": bank}
        if bank == "walk":
            opts["bank"].update(
                declaration=authorization(owner, manifest),
                binding=manifest["usb_profile"]["static_bank"],
                recovery=owner["original_serial"]["hex_sha256"],
            )
    if mode == "webusb":
        browser = owner.get("browser", {})
        if browser.get("authorized") is not True or not browser.get("profile"):
            raise ValueError("missing pre-authorized browser profile")
        opts["browser"] = browser
    return opts


def worker_inputs(revision):
    """Bind the worker only from a clean checkout compatible with the plan."""
    dirty = git("status", "--porcelain", "--untracked-files=all")
    if dirty:
        raise ValueError(f"dirty checkout for plan revision {revision}\n{dirty}")
    head = git("rev-parse", "HEAD")
    if head != revision:
        if not re.fullmatch("[a-f0-9]{40}", revision):
            raise ValueError(f"invalid plan revision {revision}")
        try:
            base = git("merge-base", revision, head)
        except subprocess.CalledProcessError as exc:
            if exc.returncode != 1:
                raise ValueError(f"cannot verify plan revision {revision}") from exc
            base = None  # No common ancestor.
        if base != revision:
            paths = git("diff", "--name-only", revision, head, "--")
            raise ValueError(
                f"HEAD {head} does not descend from plan revision {revision}\n{paths}"
            )
    try:
        worker = native.bundle_files(ROOT)
    except OSError as exc:
        raise ValueError(
            f"unreadable worker for plan revision {revision} - {exc}"
        ) from exc
    if head != revision:
        changed = git(
            "diff", "--name-only", revision, head, "--", *measured_paths(worker)
        )
        if changed:
            raise ValueError(
                f"measured inputs changed since plan revision {revision}\n{changed}"
            )
    tracked = set(git("ls-files").splitlines())
    for name in worker:
        if name not in tracked and name.startswith(
            ("daq_api/", "firmware/", "webusb/", "protocol/", "experiments/")
        ):
            raise ValueError(
                f"untracked bundle member for plan revision {revision} - {name}"
            )
    return {k: digest(v) for k, v in worker.items()}


def bind(root, spec, revision):
    binding, _ = _bind_with_version(root, spec, revision)
    return binding


def _bind_with_version(root, spec, revision):
    """Keep the live capability response separate from the sealed binding."""
    members = worker_inputs(revision)
    owner = load_json_object(root / "assignment.json")
    service = os.environ.get("FW_RIG_SERVICE") or owner["service"]
    owner = assignment(root, service)
    check_vcc_policy(owner, spec)
    path = Path(
        load_json_object(root / "bindings.json")[spec["stage"]][spec["profile"]]
    ).resolve()
    manifest, build = image(
        path, "serial" if spec["transport"] == "serial" else "composite"
    )
    if build["hex_sha256"] == owner["original_serial"]["hex_sha256"]:
        raise ValueError("recovery image cannot be the candidate")
    if spec["stage"] == "control":
        if not build["git_commit"].startswith("fddfd6a") or build["build_id"] != (
            "thingdaq-ccc054958b7f55a3"
            if spec["transport"] == "serial"
            else "thingdaq-786d3f00aba010c3"
        ):
            raise ValueError("wrong control")
    elif build["git_commit"] != revision:
        raise ValueError(f"wrong candidate revision in {path}, required {revision}")
    options = permissions(owner, spec, manifest)
    capture = {}
    flags = []
    if spec["profile"] in ("gpio4", "flexio4"):
        from thingdone_daq import ThingDAQ

        flex = spec["profile"] == "flexio4"
        cell = spec["cells"][0]
        page = cell["rate_profile"]
        if flex:
            flags.append("--flexio4")
            clock = next(
                (
                    c
                    for c in manifest["usb_profile"].get("flexio4_pages", [])
                    if c["page"] == page and c["hz"] == cell["gpio_rate_hz"]
                ),
                None,
            )
            if not clock:
                raise ValueError("missing packed clock")
        else:
            clock = {"root_hz": 24000000, "timcmp": 8 - page}
        with ThingDAQ.simulated(
            protocol_version=3, experimental_rates=True, gpio4_packed=True, flexio4=flex
        ) as daq:
            profile = daq.get_capabilities(page).gpio4_profile
        capture = {
            "profile": json.loads(json.dumps(profile)),
            "hz": cell["gpio_rate_hz"],
            "samples_per_request": 8 if flex else 1,
            "clock": {
                "gpio_capture_id": 5 if flex else 4,
                "gpio_capture_root_hz": clock["root_hz"],
                "gpio_capture_compare": clock["timcmp"],
            },
        }
        options["capture"] = capture
    cpus, version = native.cpu_limit(service)
    if native.rig.vcc_logging_disabled(spec):
        native.rig.require_vcc_option(version)
    binding = {
        "service": service,
        "board": digest(owner["hardware_serial"].encode()),
        "recovery": owner["original_serial"],
        "manifest": str(path),
        "build": build,
        "build_flags": flags,
        "capture": capture,
        "options": options,
        "cpus": cpus,
        "sdk_tree": fingerprint(
            {k: v for k, v in members.items() if k.startswith("daq_api/")}
        ),
        "worker_blob": members["firmware/tests/rig_native_usb_benchmark.py"],
        "bundle": fingerprint(members),
    }
    if spec["duration"] == 600:
        # Seal the requirement outside the worker's raw record. Deleting the
        # whole probe trace must not select the legacy single-read grader.
        binding["temperature_probes_required"] = True
    return binding, version


def verify(meta):
    spec, b = meta["spec"], meta["binding"]
    directory = Path(spec["evidence"])
    job = directory / "job"
    proof = load_json_object(job / "provenance.json")
    req = load_json_object(job / "request.json")
    native.rig.check_vcc_receipt(spec, req)
    if native.rig.vcc_logging_disabled(spec):
        native.rig.require_vcc_option(proof["version"])
    wire = (json.dumps(req, sort_keys=True) + "\n").encode()
    expected = {
        k: spec[k]
        for k in (
            "duration",
            "warmup",
            "transport",
            "repetition",
            "in_transfers",
            "transfer_bytes",
        )
    }
    expected.update(
        cases=spec["cells"],
        cpus=b["cpus"],
        usb=True,
        schema_version=2,
        build_id=b["build"]["build_id"],
        firmware_sha256=b["build"]["hex_sha256"],
        manifest_sha256=b["build"]["manifest_sha256"],
        serial_build_id=b["recovery"]["build_id"],
        serial_hex_sha256=b["recovery"]["hex_sha256"],
        campaign=dict(b["options"], attempt_sha256=fingerprint(meta)),
    )
    if (
        any(req.get(k) != v for k, v in expected.items())
        or digest(req["hardware_serial"].encode()) != b["board"]
        or proof["service"] != b["service"]
        or proof["request_sha256"] != digest(wire)
        or proof["version"]["job_limits"]["cpus_max"] != b["cpus"]
        or proof["planned_program_seconds"] != spec["planned_program_seconds"]
        or not spec["rollback_seconds"] >= 180
        or proof["planned_program_seconds"] > 850
        or sha256_file(job / "firmware.ino.hex") != expected["firmware_sha256"]
        or sha256_file(job / "build-manifest.json") != expected["manifest_sha256"]
        or sha256_file(job / "rig-program.py") != proof["program_sha256"]
        or sha256_file(job / "folder.zip") != proof["folder_sha256"]
    ):
        raise ValueError("prepared bytes or resources differ from case")
    members = dict(req["bundle_sha256"])
    with zipfile.ZipFile(job / "folder.zip") as archive:
        if (
            sorted(archive.namelist()) != sorted([*members, "request.json"])
            or archive.read("request.json") != wire
            or any(digest(archive.read(k)) != v for k, v in members.items())
        ):
            raise ValueError("changed archive")
    if (
        members.pop("serial/firmware.ino.hex") != b["recovery"]["hex_sha256"]
        or members.pop("serial/build-manifest.json") != b["recovery"]["manifest_sha256"]
        or fingerprint(members) != b["bundle"]
    ):
        raise ValueError("changed worker or recovery")
    return {
        "metadata": fingerprint(meta),
        "provenance": sha256_file(job / "provenance.json"),
    }


def validate_result(meta, summary):
    b = meta["binding"]
    directory = Path(meta["spec"]["evidence"])
    job = directory / "job"
    if verify(meta) != load_json_object(directory / "seal.json"):
        raise ValueError("changed job seal")
    req = load_json_object(job / "request.json")
    replay = native.summarize(
        req,
        load_json_object(job / "provenance.json"),
        load_json_object(job / "results.json"),
    )
    # Plain dict equality accepts numeric 0 in place of JSON false.
    if fingerprint(replay) != fingerprint(summary):
        raise ValueError("summary differs from downloaded results")
    submission = load_json_object(job / "submission.json")
    native.verify_vcc_receipt(job, req, submission)
    if (
        not summary.get("test_id")
        or summary["test_id"] != load_json_object(job / "start.json")["test_id"]
        or native.rig.submission_identity(submission) != req["submission"]
        or submission["service"] != b["service"]
        or "fixture_reason" in summary
    ):
        raise ValueError("damaged receipt")
    if (
        not restored(b, summary)
        or summary["rollback"][0].get("info_serial") != req["hardware_serial"]
    ):
        raise ValueError("Serial restoration uncertain")
    if meta["spec"]["cells"][0].get("bank") == "walk":
        from firmware.tools.release140_static import check_bank

        failures, missing = [], []
        if len(summary["evidence"]) != 1:
            raise ValueError("uncertain drive cleanup")
        check_bank("walk", summary["evidence"][0]["raw"], failures, missing)
        if failures or missing:
            raise ValueError("uncertain drive cleanup")
    return req, submission


def follow(root, meta, allow):
    spec, b = meta["spec"], meta["binding"]
    directory = Path(spec["evidence"])
    job = directory / "job"
    seal = directory / "seal.json"
    summary = job / "summary.json"
    if summary.exists():
        return load_json_object(summary)
    if (directory / "grade.json").exists():
        raise ValueError("graded evidence removed")
    base = ["--service", b["service"], "--output", str(job)]

    def authorize():
        if not allow:
            raise ValueError("admission suspended")
        if not seal.is_file():
            raise ValueError("unsealed job requires reconciliation")
        binding, version = _bind_with_version(root, spec, meta["revision"])
        if binding != b:
            raise ValueError("assignment changed")
        if verify(meta) != load_json_object(seal):
            raise ValueError("job changed before admission")
        assignment(root, b["service"])
        return version

    # A kill during --prepare-only can leave anything from an empty directory
    # to a complete archive. Never replace or reseal a possible submission.
    receipts = {"start.json", "submission.json"}
    markers = receipts | {"preflight.json", "status.json", "results.json"}
    if (
        allow
        and job.is_dir()
        and not seal.exists()
        and markers.isdisjoint(path.name for path in job.iterdir())
    ):
        try:
            verified = verify(meta)
        except (EvidenceError, ValueError, KeyError, zipfile.BadZipFile):
            job.rename(directory / f"job.partial-{uuid.uuid4().hex}")
        else:
            record(seal, verified)

    if not job.exists():
        if not allow or seal.exists():
            raise ValueError("missing job")
        owner = assignment(root, b["service"])
        native.main(
            [
                *base,
                "--prepare-only",
                "--experiment",
                str(ROOT),
                "--source",
                "hardware",
                "--hardware-serial",
                owner["hardware_serial"],
                "--build-manifest",
                b["manifest"],
                "--serial-manifest",
                owner["serial_manifest"],
                "--transport",
                spec["transport"],
                "--duration",
                str(spec["duration"]),
                "--warmup",
                str(spec["warmup"]),
                "--repetition",
                str(spec["repetition"]),
                "--in-transfers",
                str(spec["in_transfers"]),
                "--transfer-bytes",
                str(spec["transfer_bytes"]),
                *(["--transitions"] if spec["experiment"] == "transitions" else []),
            ],
            campaign=(spec, dict(b["options"], attempt_sha256=fingerprint(meta))),
        )
        record(seal, verify(meta))
    retained = any((job / name).exists() for name in receipts)
    if not retained:
        authorize()
    native.main(
        [*base, "--resume" if retained else "--submit-prepared"],
        authorize_start=authorize,
        bind_submission=True,
    )
    return load_json_object(summary)


def resume_all(root, attempts, selected):
    """Follow all accepted jobs before allowing even a same-tag retry."""
    pending = []
    errors = []
    seen = set()
    for slot, meta in attempts.items():
        directory = Path(meta["spec"]["evidence"])
        job = directory / "job"
        if not (job / "summary.json").exists():
            pending.append(slot)
            continue
        try:
            summary = load_json_object(job / "summary.json")
            validate_result(meta, summary)
            if summary["test_id"] in seen:
                raise ValueError("duplicate accepted job")
            seen.add(summary["test_id"])
            if (directory / "grade.json").exists() and load_json_object(
                directory / "grade.json"
            )["evidence"] != fingerprint(summary):
                raise ValueError("changed completed result")
            if (
                meta["spec"]["cells"][0].get("bank") == "walk"
                and summary["outcome"] != "PASS"
            ):
                raise ValueError("uncertain drive cleanup")
        except (OSError, RuntimeError, ValueError, KeyError, zipfile.BadZipFile) as exc:
            errors.append(exc)
    for slot in pending:
        try:
            meta = attempts[slot]
            allow = not errors and len(pending) == 1 and slot in selected
            summary = follow(root, meta, allow)
            validate_result(meta, summary)
            if summary["test_id"] in seen:
                raise ValueError("duplicate accepted job")
            seen.add(summary["test_id"])
        except (OSError, RuntimeError, ValueError, KeyError, zipfile.BadZipFile) as exc:
            errors.append(exc)
    if errors:
        raise errors[0]
