#!/usr/bin/env python3
"""Run one shared-rig composite preflight, or flash and identify the matched Serial rollback.

New job: --profile composite|serial --hardware-serial SERIAL --firmware-directory DIR
         --evidence-dir NEW_DIR --service URL
Recovery: --resume --evidence-dir SAME_DIR --service SAME_URL
The rig owns flashing and power. Both jobs use its normal Teensy 4.0 board target.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
from contextlib import contextmanager
from pathlib import Path

import build_firmware as build
import run_input_isolation as rig
from qualify_protocol_v3 import sdk_archive

ROOT = build.REPOSITORY_ROOT
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from firmware.tools.composite_usb_benchmark import make_plan, read_frozen_build

WORKER = ROOT / "firmware/tests/rig_composite_preflight.py"
ENUMERATION_SECONDS = 20
PLANNED_SECONDS = rig.validate_program_budget(ENUMERATION_SECONDS, 1)


@contextmanager
def job_lock(directory):
    # The lock is released by the OS on a client crash. Concurrent resumes must
    # never both observe an absent journal tag and enter /start.
    with (directory / "client.lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def freeze_job(directory, builds, profile, serial, service):
    if not (
        serial.isascii()
        and serial.isdecimal()
        and 0 < int(serial) <= 0xFFFFFFFF
        and str(int(serial)) == serial
    ):
        raise ValueError("expected canonical decimal Teensy hardware serial")
    plan = make_plan()
    identities = plan["matched_builds"]
    # Verify the recovery image before the first composite flash.
    rollback = read_frozen_build(builds / "serial", identities["serial"])
    manifest, firmware = (
        rollback
        if profile == "serial"
        else read_frozen_build(builds / profile, identities[profile])
    )
    state = build.git_source_state(
        [
            WORKER,
            Path(__file__).resolve(),
            Path(rig.__file__),
            ROOT / "firmware/tools/qualify_protocol_v3.py",
            ROOT / "firmware/tools/composite_usb_benchmark.py",
            ROOT / "daq_api/src",
            ROOT / "experiments/composite-usb-benchmark.json",
            ROOT / "doc/results/composite-usb-firmware.json",
        ]
    )
    if not state["firmware_inputs_clean"]:
        raise ValueError("commit the preflight inputs before submitting a job")
    package = sdk_archive()
    worker = WORKER.read_text()
    settings = {
        "USB_PROFILE": profile,
        "EXPECTED_HARDWARE_SERIAL": serial,
        "EXPECTED_BUILD_ID": identities[profile]["build_id"],
        "PREFLIGHT_REVISION": state["git_commit"],
        "ENUMERATION_SECONDS": str(ENUMERATION_SECONDS),
    }
    program = (
        "import base64, pathlib, sys, tempfile\n"
        "sdk_dir = tempfile.TemporaryDirectory(prefix='thingdaq-preflight-')\n"
        "sdk = pathlib.Path(sdk_dir.name) / 'sdk.zip'\n"
        f"sdk.write_bytes(base64.b64decode({base64.b64encode(package).decode()!r}))\n"
        "sys.path.insert(0, str(sdk))\n"
    ) + rig.make_program(worker, settings)
    (directory / "build-manifest.json").write_bytes(manifest)
    (directory / "firmware.ino.hex").write_bytes(firmware)
    if profile == "composite":
        recovery = directory / "serial"
        recovery.mkdir()
        (recovery / "build-manifest.json").write_bytes(rollback[0])
        (recovery / "firmware.ino.hex").write_bytes(rollback[1])
    (directory / "rig-program.py").write_bytes(program.encode())
    rig.save_record(
        directory / "provenance.json",
        {
            "service": service,
            "profile": profile,
            "hardware_serial": serial,
            "runner_revision": state["git_commit"],
            "build": identities[profile],
            "serial_rollback": identities["serial"],
            "sdk_sha256": rig.digest(package),
            "program_sha256": rig.digest(program.encode()),
            "planned_program_seconds": PLANNED_SECONDS,
        },
    )


def preflight_outcome(summary, saved):
    rows = summary["evidence"]
    outcome = summary["outcome"]
    if len(rows) != 1:
        return outcome  # classify_result already rejects missing or duplicate rows.
    row = rows[0]
    expected = {
        "kind": "shared-rig-usb-preflight",
        "profile": saved["profile"],
        "runner_revision": saved["runner_revision"],
        "expected_serial": saved["hardware_serial"],
        "expected_build_id": saved["build"]["build_id"],
    }
    if any(row.get(k) != v for k, v in expected.items()):
        return "INFRASTRUCTURE_FAIL"
    if outcome != "PASS":
        if (outcome, summary["exit_code"], row.get("result")) == (
            "TEST_FAIL",
            2,
            "UNVERIFIED",
        ):
            return "UNVERIFIED"
        return outcome
    if (row.get("hardware_serial"), row.get("build_id")) != (
        saved["hardware_serial"],
        saved["build"]["build_id"],
    ):
        return "INFRASTRUCTURE_FAIL"
    if not row.get("cdc_port") or row.get("os") not in ("Linux", "Windows"):
        return "INFRASTRUCTURE_FAIL"
    if saved["profile"] == "composite" and (
        row.get("vendor_claim_released") is not True
        or (row.get("negotiated_mbps"), row.get("packet_bytes"))
        not in ((12, 64), (480, 512))
    ):
        return "INFRASTRUCTURE_FAIL"
    return outcome


def follow(directory, service, auth):
    saved = json.loads((directory / "provenance.json").read_bytes())
    _, firmware = read_frozen_build(directory, saved["build"])
    program = (directory / "rig-program.py").read_bytes()
    if service != saved["service"] or rig.digest(program) != saved["program_sha256"]:
        raise ValueError("retained service or program differs from the frozen request")
    if saved["profile"] == "composite" and not (directory / "start.json").exists():
        read_frozen_build(directory / "serial", saved["serial_rollback"])
    result = rig.submit_program(
        service,
        auth,
        firmware,
        program.decode(),
        directory,
        saved["planned_program_seconds"] + 90,
    )
    job_id = json.loads((directory / "start.json").read_bytes())["test_id"]
    summary = rig.classify_result(result, expected_cells=1)
    if summary["test_id"] != job_id:
        raise ValueError("service result belongs to a different job")
    summary["outcome"] = preflight_outcome(summary, saved)
    rig.save_record(directory / "summary.json", summary)
    print(json.dumps(summary), flush=True)
    return {"PASS": 0, "UNVERIFIED": 2}.get(summary["outcome"], 1)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--profile", choices=("composite", "serial"))
    parser.add_argument("--hardware-serial")
    parser.add_argument(
        "--firmware-directory", type=Path, help="frozen matched build directories"
    )
    parser.add_argument("--evidence-dir", required=True, type=Path)
    parser.add_argument("--service", default=os.environ.get("FW_RIG_SERVICE"))
    parser.add_argument(
        "--auth-file",
        type=Path,
        help="defaults to FW_RIG_AUTH or private ~/.fw_api_key",
    )
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args(argv)
    directory = args.evidence_dir
    if not args.service:
        parser.error("provide --service or FW_RIG_SERVICE")
    if not args.resume and not all(
        (args.profile, args.hardware_serial, args.firmware_directory)
    ):
        parser.error(
            "new jobs require --profile, --hardware-serial and --firmware-directory"
        )
    auth = os.environ.get("FW_RIG_AUTH")
    if args.auth_file or not auth:
        path = args.auth_file or Path.home() / ".fw_api_key"
        if not path.is_file() or (os.name != "nt" and path.stat().st_mode & 0o077):
            parser.error("a private rig credential file or FW_RIG_AUTH is required")
        auth = path.read_text().strip()
    if not auth:
        parser.error("empty rig credential")
    if args.resume:
        if not any(
            (directory / name).is_file() for name in ("submission.json", "start.json")
        ):
            parser.error(
                "no retained tag or job ID; inspect the evidence before submitting"
            )
    elif directory.exists():
        parser.error("existing evidence directory; use --resume for a retained job")
    else:
        directory.mkdir(parents=True)
    with job_lock(directory):
        if args.resume:
            saved = json.loads((directory / "provenance.json").read_bytes())
            if (args.profile and args.profile != saved["profile"]) or (
                args.hardware_serial
                and args.hardware_serial != saved["hardware_serial"]
            ):
                parser.error("requested profile or board differs from the retained job")
        else:
            freeze_job(
                directory,
                args.firmware_directory,
                args.profile,
                args.hardware_serial,
                args.service,
            )
        return follow(directory, args.service, auth)


if __name__ == "__main__":
    raise SystemExit(main())
