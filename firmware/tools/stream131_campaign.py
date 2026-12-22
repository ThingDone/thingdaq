"""One owned native job at a time, with immutable inputs and retained receipts."""

import fcntl
import json
import os
import pwd
import re
import time
import zipfile
from pathlib import Path

from firmware.tools import run_native_usb_benchmark as native
from firmware.tools.stream131_cases import (
    ROOT,
    attempt_dir,
    digest,
    fingerprint,
    git,
    image,
    load_json_object,
    native_args,
    plan,
    sha256_file,
    write_once,
)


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
        or record.get("pins") != "unstimulated"
        or record.get("expires_at", 0) <= time.time() + 900
    ):
        raise ValueError(
            "no current exclusive assignment for this service, board and owner"
        )
    path = Path(record["serial_manifest"])
    _, serial = image(path, "serial")
    if serial != record["original_serial"]:
        raise ValueError("Serial recovery differs from original assignment")
    return record


def verify_job(job, case, service, *, fresh=False):
    proof = load_json_object(job / "provenance.json")
    request = load_json_object(job / "request.json")
    serial = case["recovery"]
    encoded = (json.dumps(request, sort_keys=True) + "\n").encode()
    expected = {
        key: case[key]
        for key in (
            "duration",
            "warmup",
            "repetition",
            "transport",
            "cpus",
            "transfer_bytes",
            "in_transfers",
        )
    }
    expected.update(
        usb=True,
        schema_version=2,
        cases=[case["cell"]],
        build_id=case["build"]["build_id"],
        firmware_sha256=case["build"]["hex_sha256"],
        manifest_sha256=case["build"]["manifest_sha256"],
        serial_hex_sha256=serial["hex_sha256"],
        serial_build_id=serial["build_id"],
    )
    if case["cell"].get("bank") == "walk":
        from firmware.tools.stream131_static import validate_fixture

        manifest = load_json_object(job / "build-manifest.json")
        validate_fixture(
            request.get("declaration"),
            request["hardware_serial"],
            manifest["usb_profile"].get("static_bank"),
            serial["hex_sha256"],
            now=proof["fixture_checked_at"],
        )
    elif "declaration" in request:
        raise ValueError("unexpected output authorization")
    if (
        any(request.get(k) != v for k, v in expected.items())
        or digest(request["hardware_serial"].encode()) != case["board"]
        or proof["service"] != service
        or proof["request_sha256"] != digest(encoded)
        or proof["planned_program_seconds"]
        != case["duration"] + case["warmup"] + 8 + 45 + 180
        or proof["planned_program_seconds"] > 850
        or sha256_file(job / "build-manifest.json") != expected["manifest_sha256"]
        or sha256_file(job / "firmware.ino.hex") != expected["firmware_sha256"]
        or sha256_file(job / "rig-program.py") != proof["program_sha256"]
        or sha256_file(job / "folder.zip") != proof["folder_sha256"]
    ):
        raise ValueError("job seal differs from case")
    members = request["bundle_sha256"]
    if (
        members["serial/firmware.ino.hex"] != serial["hex_sha256"]
        or members["serial/build-manifest.json"] != serial["manifest_sha256"]
    ):
        raise ValueError("wrong rollback bundle")
    with zipfile.ZipFile(job / "folder.zip") as archive:
        if (
            sorted(archive.namelist()) != sorted([*members, "request.json"])
            or archive.read("request.json") != encoded
        ):
            raise ValueError("wrong archive contents")
        for name, expected_hash in members.items():
            native.check_payload_name(name)
            if digest(archive.read(name)) != expected_hash:
                raise ValueError("changed archive member")
    if fresh:
        files = native.bundle_files(ROOT)
        tracked = set(git("ls-files").splitlines())
        if (
            git("status", "--porcelain")
            or git("rev-parse", "HEAD") != case["branch_sha"]
            or git("branch", "--show-current") != case["branch"]
            or set(members)
            != {*files, "serial/firmware.ino.hex", "serial/build-manifest.json"}
            or any(
                digest(data) != members[name]
                or (
                    name.startswith(("firmware/", "daq_api/", "webusb/", "protocol/"))
                    and name not in tracked
                )
                for name, data in files.items()
            )
        ):
            raise ValueError("uncommitted or mismatched experiment sources")
    return proof["request_sha256"]


def restored(case, summary):
    rollback = summary.get("rollback") or []
    if len(rollback) != 1:
        return False
    row = rollback[0]
    board = row.get("board", {})
    return (
        row.get("result") == "PASS"
        and board.get("present") is True
        and not board.get("flashing")
        and bool(row.get("cdc_port"))
        and digest(board.get("usb_serial", "").encode()) == case["board"]
        and row.get("build_id") == case["recovery"]["build_id"]
        and row.get("hex_sha256") == case["recovery"]["hex_sha256"]
    )


def follow(work, attempt, case, service):
    job = attempt / "job"
    seal = load_json_object(attempt / "seal.json")
    if seal != {
        "case_id": case["case_id"],
        "provenance": sha256_file(job / "provenance.json"),
    }:
        raise ValueError("retained job changed")
    retained = any((job / n).exists() for n in ("submission.json", "start.json"))
    request_id = verify_job(job, case, service, fresh=not retained)
    if not (job / "summary.json").exists():
        if not (job / "start.json").exists():
            owner = assignment(work, service)
            if case["cell"].get("bank") == "walk":
                from firmware.tools.stream131_static import authorization

                if (
                    authorization(owner, load_json_object(job / "build-manifest.json"))
                    != load_json_object(job / "request.json")["declaration"]
                ):
                    raise ValueError("fixture changed before admission")
            if (
                digest(owner["hardware_serial"].encode()) != case["board"]
                or owner["original_serial"] != case["recovery"]
            ):
                raise ValueError("assignment changed")
        mode = "--resume" if retained else "--submit-prepared"
        native.main([mode, "--output", str(job), "--service", service])
    summary = load_json_object(job / "summary.json")
    if (
        not summary.get("test_id")
        or summary["test_id"] != load_json_object(job / "start.json")["test_id"]
    ):
        raise ValueError("job identity mismatch")
    rows = summary.get("evidence", [])
    if rows and (
        len(rows) != 1
        or rows[0]["request_sha256"] != request_id
        or rows[0]["case"] != case["cell"]
    ):
        raise ValueError("unrelated worker evidence")
    return summary


def live_case(work, case, service, owner, manifest):
    if case["cell"].get("bank") == "walk":
        from firmware.tools.stream131_static import authorization

        authorization(owner, load_json_object(manifest))
    attempt = attempt_dir(work, case)
    job = attempt / "job"
    native.main(
        [
            "--prepare-only",
            "--output",
            str(job),
            "--experiment",
            str(ROOT),
            "--build-manifest",
            str(manifest),
            "--serial-manifest",
            owner["serial_manifest"],
            "--service",
            service,
            "--hardware-serial",
            owner["hardware_serial"],
            *native_args(case),
            *(
                ["--assignment-dir", str(work)]
                if case["cell"].get("bank") == "walk"
                else []
            ),
        ]
    )
    write_once(
        attempt / "seal.json",
        {
            "case_id": case["case_id"],
            "provenance": sha256_file(job / "provenance.json"),
        },
    )
    return attempt, follow(work, attempt, case, service)


def retained_jobs(work, service):
    """Resolve earlier ownership across experiments before admitting any new job."""
    completed = {}
    for job in sorted(work.glob("runs/*/*/attempt-*/job")):
        if not any(
            (job / name).exists()
            for name in ("submission.json", "start.json", "summary.json")
        ):
            continue
        attempt = job.parent
        case = load_json_object(attempt / "case.json")
        ident = case["case_id"]
        if ident != attempt.parent.name or ident != fingerprint(
            {k: v for k, v in case.items() if k != "case_id"}
        ):
            raise ValueError("changed retained case")
        summary = follow(work, attempt, case, service)
        if ident in completed:
            raise ValueError("duplicate live case requires reconciliation")
        completed[ident] = (attempt, summary)
    return completed


def prerequisites(args):
    if not args.live:
        return "offline mode selected"
    if not (args.working / "assignment.json").is_file():
        return "no authorized board assignment"
    if not os.getenv("FW_RIG_SERVICE"):
        return "rig service unavailable"
    if not (os.getenv("FW_RIG_AUTH") or (Path.home() / ".fw_api_key").is_file()):
        return "rig credentials unavailable"
    if not args.manifest:
        return "verified Composite image unavailable"
    if git("status", "--porcelain"):
        return "uncommitted experiment inputs"
    return None


def campaign(args):
    from firmware.tools.stream131_grade import fixture, save_grade

    work = args.working
    cell = load_json_object(args.cell) if args.cell else None
    offline = cases = plan(args.experiment, args.manifest, cell=cell)
    work.mkdir(mode=0o700, parents=True, exist_ok=True)
    reason = prerequisites(args)
    with (work / "stream131.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not reason:
            service = os.environ["FW_RIG_SERVICE"]
            try:
                previous = retained_jobs(work, service)
                for attempt, summary in previous.values():
                    case = load_json_object(attempt / "case.json")
                    result = save_grade(attempt, case, summary)
                    if not result["recovered"]:
                        raise ValueError("unresolved restoration")
                owner = assignment(work, service)
                cpus, _ = native.cpu_limit(service)
                cases = plan(
                    args.experiment,
                    args.manifest,
                    cell=cell,
                    board=digest(owner["hardware_serial"].encode()),
                    cpus=cpus,
                    serial=owner["original_serial"],
                )
                for case in cases:
                    pair = previous.get(case["case_id"]) or live_case(
                        work, case, service, owner, args.manifest
                    )
                    result = save_grade(pair[0], case, pair[1])
                    if not result["recovered"]:
                        raise ValueError("unresolved restoration")
                    if result["delivery"] != "PASS":
                        return 1
                return 0
            except (
                ValueError,
                KeyError,
                RuntimeError,
                OSError,
                zipfile.BadZipFile,
            ) as error:
                reason = (
                    f"live admission or recovery unresolved ({type(error).__name__})"
                )
                cases = offline
        print("UNVERIFIED", reason)
        for case in cases:
            attempt = attempt_dir(work, case)
            summary = fixture(case, reason)
            if "bank" in case["cell"]:
                from firmware.tools.stream131_static import simulate

                summary["evidence"][0]["raw"]["bank"] = simulate(
                    case["cell"], case["duration"], case["warmup"]
                )
            write_once(attempt / "fixture.json", summary)
            result = save_grade(attempt, case, summary)
            if result["fixture_check"] != "PASS":
                return 1
    return 0
