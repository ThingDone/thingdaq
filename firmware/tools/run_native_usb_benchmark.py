#!/usr/bin/env python3
"""Freeze/run/resume native Serial versus libusb benchmarks on the shared rig.

Use an explicit composite experiment checkout for its SDK and existing capture
implementation. Firmware is never rebuilt or modified. Every source and image
is hashed, and every HTTP request uses the retained-job runner.
"""

from __future__ import annotations

import argparse
import io
import json
import math
import os
import zipfile
from pathlib import Path, PurePosixPath

if __package__:
    from . import run_input_isolation as rig
    from .native_transitions import transition_cases
    from .rig_usb_dependencies import usb_binding_files
else:
    import run_input_isolation as rig
    from native_transitions import transition_cases
    from rig_usb_dependencies import usb_binding_files

ROOT = Path(__file__).resolve().parents[2]
RESERVED = {
    "child.py",
    "program.hex",
    "program.bin",
    "rig_job.py",
    "rig_board.json",
    "rig_request.json",
    "rig_response.json",
    "firmware.ino.hex",
}


def check_payload_name(name):
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or path.parts[0] in RESERVED:
        raise ValueError(f"unsafe or rig-reserved payload path: {name}")


def save(path, value):
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, sort_keys=True, indent=2) + "\n")
    temp.replace(path)


def bundle_files(source):
    files = {}
    for pattern in (
        "daq_api/src/thingdone_daq/**/*.py",
        "firmware/tools/*.py",
        "firmware/tests/rig_*.py",
        "firmware/soak/*.py",
        "webusb/*.py",
        "webusb/benchmark-runner.js",
        "webusb/package.json",
        "experiments/composite-usb.json",
        "webusb/public/*",
        "protocol/fixtures-v3/*.bin",
        "protocol/protocol-v3.json",
    ):
        for path in source.glob(pattern):
            if path.is_file():
                files[path.relative_to(source).as_posix()] = path.read_bytes()
    files.update(usb_binding_files())
    for name in (
        "firmware/tests/rig_native_usb_benchmark.py",
        "firmware/tools/rig_board_adapter.py",
    ):
        files[name] = (ROOT / name).read_bytes()
    return files


def cpu_limit(service):
    version = rig.request_json(service, "version")
    cpus = version["job_limits"]["cpus_max"]
    if (
        isinstance(cpus, bool)
        or not isinstance(cpus, (int, float))
        or not math.isfinite(cpus)
        or cpus < 0.1
    ):
        raise ValueError("invalid rig CPU limit")
    return cpus, version


def prepare(args, *, limits=None, bind_submission=False):
    manifest_bytes = args.build_manifest.read_bytes()
    manifest = json.loads(manifest_bytes)
    firmware = args.build_manifest.with_name("firmware.ino.hex").read_bytes()
    rig.verify_hex(firmware, manifest)
    if not manifest["source"]["firmware_inputs_clean"]:
        raise ValueError("firmware must have committed inputs")
    profile = "serial" if args.transport == "serial" else "composite"
    if manifest["usb_profile"]["name"] != profile:
        raise ValueError("transport differs from the firmware personality")
    capacity_source = manifest["usb_profile"].get("capacity_source")
    if capacity_source != ("unpaced-xorshift32-v1" if args.capacity else None):
        raise ValueError("capacity measurement requires its matching diagnostic image")
    widths = [8, 16] if args.width == "both" else [int(args.width)]
    streams = ["gpio", "combined"] if args.streams == "both" else [args.streams]
    sources = ["synthetic", "hardware"] if args.source == "both" else [args.source]
    codecs = ["raw", "compressed"] if args.codecs == "both" else [args.codecs]
    cases = [
        {"source": s, "width": w, "streams": m, "codecs": c}
        for s in sources
        for w in widths
        for m in streams
        for c in codecs
    ]
    if getattr(args, "transitions", False):
        if (
            args.gpio_rate_hz != 1_000_000
            or args.pressure
            or args.capacity
            or args.codecs != "raw"
            or args.source == "synthetic"
            or args.width != "both"
            or args.streams != "both"
        ):
            raise ValueError("transitions require all hardware input sets at 1 MHz RAW")
        cases = transition_cases()
        args.duration, args.warmup = 1, 0
    campaign = getattr(args, "campaign", None)
    disable_vcc = getattr(args, "no_vcc_logging", False)
    if campaign:
        spec, options = campaign
        if disable_vcc:
            raise ValueError(
                "campaign vcc_logging must be bound in the job specification"
            )
        disable_vcc = rig.vcc_logging_disabled(spec)
        args.duration, args.warmup = spec["duration"], spec["warmup"]
        cases = spec["cells"]
        if not args.transitions:
            args.gpio_rate_hz = cases[0]["gpio_rate_hz"]
    if campaign and not args.transitions and cases[0]["width"] == 4:
        if spec["experiment"] == "flexio4" and not any(
            p["page"] == cases[0]["rate_profile"] and p["hz"] == args.gpio_rate_hz
            for p in manifest["usb_profile"].get("flexio4_pages", [])
        ):
            raise ValueError("packed rate not advertised")
    elif args.gpio_rate_hz != 1_000_000:
        if args.pressure or args.capacity:
            raise ValueError("experimental rates require a paced acquisition")
        pages = manifest["usb_profile"].get("experimental_rate_pages", {})
        rate = next(
            (
                r
                for r in pages.get("rate_profiles", [])
                if r["gpio_sample_rate_hz"] == args.gpio_rate_hz
            ),
            None,
        )
        if rate is None:
            raise ValueError("requested GPIO rate absent from build manifest")
        required = pages.get("configuration_filters", {}).get(
            str(rate["rate_profile"]), {}
        )
        for case in cases:
            fields = {
                "stream_mask": 3 if case["streams"] == "combined" else 2,
                "gpio_width_bits": case["width"],
                "gpio_policy": int(case["codecs"] == "compressed"),
                "adc_policy": case.get(
                    "adc_policy", int(case["codecs"] == "compressed")
                ),
                "source": int(case["source"] == "synthetic"),
            }
            if any(fields.get(key) != value for key, value in required.items()):
                raise ValueError(f"case outside advertised rate page: {case}")
            case.update(
                gpio_rate_hz=args.gpio_rate_hz, rate_profile=rate["rate_profile"]
            )
    if args.pressure or args.capacity:
        cases = [
            {
                "source": "synthetic",
                "width": 16,
                "streams": "gpio",
                "codecs": "raw",
                "pressure": args.pressure,
                "capacity": args.capacity,
            }
        ]
    # Leave 150 s at the rig deadline for rollback; bound flash + CDC verification.
    budget = len(cases) * (args.duration + args.warmup + 8) + 45 + 180
    if getattr(args, "transitions", False):
        budget += len(cases) * args.duration
    if not 0 < args.duration <= 600 or not 0 <= args.warmup <= 30 or budget > 850:
        raise ValueError("split the matrix into jobs below the rig's 900 s limit")
    cpus, version = limits if limits is not None else cpu_limit(args.service)
    serial_manifest_bytes = args.serial_manifest.read_bytes()
    serial_manifest = json.loads(serial_manifest_bytes)
    serial_image = args.serial_manifest.with_name("firmware.ino.hex").read_bytes()
    rig.verify_hex(serial_image, serial_manifest)
    if (
        serial_manifest["usb_profile"]["name"] != "serial"
        or not serial_manifest["source"]["firmware_inputs_clean"]
        or serial_manifest["usb_profile"].get("capacity_source")
    ):
        raise ValueError("rollback requires the frozen normal Serial image")
    request = {
        "kind": "native-usb-benchmark",
        "schema_version": 2,
        "cpus": cpus,
        "usb": True,
        "serial_build_id": serial_manifest["source"]["build_id"],
        "serial_hex_sha256": rig.digest(serial_image),
        "hardware_serial": args.hardware_serial,
        "build_id": manifest["source"]["build_id"],
        "firmware_sha256": rig.digest(firmware),
        "manifest_sha256": rig.digest(manifest_bytes),
        "transport": args.transport,
        "duration": args.duration,
        "warmup": args.warmup,
        "repetition": args.repetition,
        "in_transfers": args.in_transfers,
        "transfer_bytes": args.transfer_bytes,
        "cases": cases,
        "physical_input": "unstimulated rig inputs; no pin-value or independent cadence claim",
    }
    if disable_vcc:
        rig.require_vcc_option(version)
        request["vcc_logging"] = False
    if campaign:
        request["campaign"] = options
        request["physical_input"] = options["stimulus"]
    if bind_submission:
        # The request is hashed in provenance and retained inside folder.zip.
        request["submission"] = rig.new_submission_identity()
    files = bundle_files(args.experiment)
    files["serial/firmware.ino.hex"] = serial_image
    files["serial/build-manifest.json"] = serial_manifest_bytes
    request["bundle_sha256"] = {
        name: rig.digest(data) for name, data in sorted(files.items())
    }
    files["request.json"] = (json.dumps(request, sort_keys=True) + "\n").encode()
    bundle = io.BytesIO()
    with zipfile.ZipFile(bundle, "w") as archive:
        for name, data in sorted(files.items()):
            check_payload_name(name)
            archive.writestr(
                zipfile.ZipInfo(name), data, compress_type=zipfile.ZIP_DEFLATED
            )
    program = (
        "import os, subprocess, sys\n"
        "env = dict(os.environ, PYTHONPATH='/storage:/storage/daq_api/src')\n"
        "sys.exit(subprocess.run([sys.executable, '-m', 'firmware.tests.rig_native_usb_benchmark'],\n"
        f"                        cwd='/storage', env=env, timeout={budget}).returncode)\n"
    )
    args.output.mkdir(parents=True, exist_ok=False)
    (args.output / "folder.zip").write_bytes(bundle.getvalue())
    (args.output / "firmware.ino.hex").write_bytes(firmware)
    (args.output / "build-manifest.json").write_bytes(manifest_bytes)
    (args.output / "rig-program.py").write_text(program)
    save(args.output / "request.json", request)
    save(
        args.output / "provenance.json",
        {
            "service": args.service,
            "version": version,
            "folder_sha256": rig.digest(bundle.getvalue()),
            "program_sha256": rig.digest(program.encode()),
            "firmware_sha256": rig.digest(firmware),
            "request_sha256": rig.digest(files["request.json"]),
            "planned_program_seconds": budget,
        },
    )


def reseal_schedule(args):
    """Create a new immutable schedule; never modify or admit historical jobs."""
    old = json.loads(args.reseal_schedule.read_bytes())
    limits = cpu_limit(args.service)
    args.output.mkdir(parents=True, exist_ok=False)
    rows = []
    for row in old["schedule"]:
        original = Path(row["directory"])
        request = json.loads((original / "request.json").read_bytes())
        encoded = (json.dumps(request, sort_keys=True) + "\n").encode()
        if (
            rig.digest(encoded) != row["request_sha256"]
            or rig.digest((original / "firmware.ino.hex").read_bytes())
            != row["firmware_sha256"]
        ):
            raise ValueError("original schedule inputs changed")
        if row["id"] != Path(row["id"]).name:
            raise ValueError("invalid schedule job id")
        cases = request["cases"]
        transitions = "transition" in cases[0]

        def selection(key, cases=cases):
            values = {str(case[key]) for case in cases}
            return values.pop() if len(values) == 1 else "both"

        job_args = argparse.Namespace(
            **{
                key: request[key]
                for key in (
                    "transport",
                    "hardware_serial",
                    "duration",
                    "warmup",
                    "repetition",
                    "in_transfers",
                    "transfer_bytes",
                )
            },
            gpio_rate_hz=cases[0].get("gpio_rate_hz", 1_000_000),
            no_vcc_logging=rig.vcc_logging_disabled(request),
            transitions=transitions,
            width="both" if transitions else selection("width"),
            streams="both" if transitions else selection("streams"),
            source="hardware" if transitions else selection("source"),
            codecs="raw" if transitions else selection("codecs"),
            pressure=bool(cases[0].get("pressure")),
            capacity=bool(cases[0].get("capacity")),
            build_manifest=original / "build-manifest.json",
            serial_manifest=args.serial_manifest,
            experiment=args.experiment,
            output=args.output / row["id"],
            service=args.service,
        )
        prepare(job_args, limits=limits, bind_submission=True)
        prepared = json.loads((job_args.output / "request.json").read_bytes())
        if prepared["cases"] != cases:
            raise ValueError("resealing changed case order or contents")
        provenance = json.loads((job_args.output / "provenance.json").read_bytes())
        rows.append(
            {
                "id": row["id"],
                "directory": str(job_args.output.resolve()),
                "cells": len(cases),
                "supersedes_request_sha256": row["request_sha256"],
                **provenance,
            }
        )
    save(
        args.output / "schedule.json",
        {
            "kind": old["kind"],
            "measured_repetitions": old["measured_repetitions"],
            "supersedes_schedule_sha256": rig.digest(args.reseal_schedule.read_bytes()),
            "cpus": limits[0],
            "usb": True,
            "schedule": rows,
            "submission_status": "NOT_SUBMITTED",
        },
    )


def verify_vcc_receipt(directory, request, submission):
    rig.check_vcc_receipt(request, submission)
    if rig.vcc_logging_disabled(request):
        rig.require_vcc_option(
            rig.load_submission(directory / "admission-version.json")
        )
        if rig.submission_identity(submission) != request["submission"]:
            raise rig.InvalidSubmission(
                "vcc_logging receipt has a different submission"
            )


def follow(directory, service, *, authorize_start=None, bind_submission=False):
    import fcntl

    with (directory / "client.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        saved = json.loads((directory / "provenance.json").read_text())
        firmware = (directory / "firmware.ino.hex").read_bytes()
        program = (directory / "rig-program.py").read_bytes()
        request = json.loads((directory / "request.json").read_text())
        request_bytes = (json.dumps(request, sort_keys=True) + "\n").encode()
        if (
            saved["service"] != service
            or rig.digest(firmware) != saved["firmware_sha256"]
            or rig.digest(program) != saved["program_sha256"]
            or rig.digest(request_bytes) != saved["request_sha256"]
        ):
            raise ValueError("retained job inputs changed")
        folder = None
        options = {}
        disabled = rig.vcc_logging_disabled(request)
        if disabled:
            rig.require_vcc_option(saved["version"])
            if "submission" not in request or request["schema_version"] < 2:
                raise ValueError("vcc_logging requires a sealed submission")
        if request.get("schema_version", 1) >= 2:
            folder = (directory / "folder.zip").read_bytes()
            if rig.digest(folder) != saved["folder_sha256"]:
                raise ValueError("retained job inputs changed: folder")
            with zipfile.ZipFile(io.BytesIO(folder)) as archive:
                if archive.read("request.json") != request_bytes:
                    raise ValueError("folder request differs from sealed request")
            options = {"folder": folder, "cpus": request["cpus"], "usb": request["usb"]}
        elif not any(
            (directory / n).exists() for n in ("submission.json", "start.json")
        ):
            raise ValueError("legacy prepared job must be re-sealed before admission")
        # Direct --resume of a legacy campaign job has only its enclosing
        # attempt seal to distinguish it from a standalone native request.
        retained_attempt = (directory.parent / "seal.json").is_file() and any(
            (directory / name).exists()
            for name in ("submission.json", "preflight.json")
        )
        if bind_submission or "submission" in request or retained_attempt:
            options["sealed_request"] = request
        if "campaign" in request and authorize_start is None:

            def authorize_start():
                raise ValueError("campaign admission requires release140_bench")

        auth = (
            os.environ.get("FW_RIG_AUTH")
            or (Path.home() / ".fw_api_key").read_text().strip()
        )
        result = rig.submit_program(
            service,
            auth,
            firmware,
            program.decode(),
            directory,
            saved["planned_program_seconds"] + 90,
            authorize_start=authorize_start,
            **options,
        )
        # Always track an accepted ID first, even with a torn receipt.
        if disabled:
            verify_vcc_receipt(
                directory, request, rig.load_submission(directory / "submission.json")
            )
        summary = summarize(request, saved, result)
        save(directory / "summary.json", summary)
        print(
            json.dumps({k: v for k, v in summary.items() if k != "evidence"}),
            flush=True,
        )
        return 0 if summary["outcome"] == "PASS" else 1


def valid_vcc_pause(block, container_seconds, request, outcome):
    if not isinstance(block, dict):
        return False
    paused = block.get("paused_seconds")
    return (
        block.get("enabled") is False
        and block.get("requested") is False
        and block.get("reason")
        == "disabled for this job by vcc_logging=false on /start"
        and rig.valid_timestamp(paused)
        and rig.valid_timestamp(container_seconds)
        and paused >= container_seconds
        and (
            outcome != "PASS"
            or container_seconds
            >= len(request["cases"]) * (request["warmup"] + request["duration"])
        )
    )


def summarize(request, saved, result):
    summary = rig.classify_result(result, expected_cells=len(request["cases"]))
    for row in summary["evidence"]:
        if row.get("request_sha256") != saved["request_sha256"]:
            raise ValueError("worker evidence belongs to a different request")
    if (
        summary["evidence"]
        and [r.get("case") for r in summary["evidence"]] != request["cases"]
    ):
        raise ValueError("worker returned missing, duplicate or reordered cells")
    details = result.get("results", {})
    summary["resources"] = details.get("resources", result.get("resources"))
    summary["usb"] = details.get("usb", result.get("usb"))
    summary["in_job_flashes"] = details.get(
        "in_job_flashes", result.get("in_job_flashes")
    )
    if request.get("schema_version", 1) >= 2:
        summary["rollback"] = [
            json.loads(line[9:])
            for line in details.get("stdout", "").splitlines()
            if line.startswith("ROLLBACK ")
        ]
        resources = summary["resources"] or {}
        summary["resources_match"] = (
            resources.get("cpus") == request["cpus"]
            and resources.get("cpus_requested") == request["cpus"]
            and (summary["usb"] or {}).get("requested") is True
        )
        summary["unthrottled"] = resources.get("cpu_throttled_periods") == 0
        disabled = rig.vcc_logging_disabled(request)
        if disabled:
            rig.require_vcc_option(saved["version"])
        if disabled or "vcc_logging" in details or "vcc_logging" in result:
            block = details.get("vcc_logging")
            summary["vcc_logging"] = block
            if (
                not disabled
                or "vcc_logging" in result
                or not valid_vcc_pause(
                    block,
                    resources.get("container_seconds"),
                    request,
                    summary["outcome"],
                )
            ):
                summary["outcome"] = "INFRASTRUCTURE_FAIL"
        rollback = summary["rollback"]
        cleanup_ok = (
            len(rollback) == 1
            and rollback[0].get("result") == "PASS"
            and rollback[0].get("hex_sha256") == request["serial_hex_sha256"]
            and rollback[0].get("build_id") == request["serial_build_id"]
        )
        if summary["outcome"] == "PASS" and not (
            summary["resources_match"] and cleanup_ok
        ):
            summary["outcome"] = "INFRASTRUCTURE_FAIL"
        summary["performance_comparable"] = (
            summary["outcome"] == "PASS"
            and summary["resources_match"]
            and summary["unthrottled"]
        )
    return summary


def main(argv=None, *, authorize_start=None, bind_submission=False, campaign=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--experiment", type=Path)
    parser.add_argument("--build-manifest", type=Path)
    parser.add_argument(
        "--serial-manifest", type=Path, help="frozen normal Serial rollback build"
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--service", default=os.environ.get("FW_RIG_SERVICE"), required=False
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--reseal-schedule", type=Path)
    mode.add_argument("--resume", action="store_true")
    mode.add_argument("--submit-prepared", action="store_true")
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument(
        "--no-vcc-logging",
        action="store_true",
        help="pause rig voltage sampling for this high-bandwidth job only",
    )
    workload = parser.add_mutually_exclusive_group()
    workload.add_argument(
        "--transitions",
        action="store_true",
        help="two passes over all stock input changes, one second per leg",
    )
    workload.add_argument(
        "--pressure",
        action="store_true",
        help="exercise a 650 ms reader stall and recovery with synthetic GPIO16",
    )
    workload.add_argument(
        "--capacity",
        action="store_true",
        help="measure unpaced PRBS capacity with the identified diagnostic firmware",
    )
    parser.add_argument("--transport", choices=("usb", "serial"))
    parser.add_argument("--hardware-serial", default="20428100")
    parser.add_argument("--duration", type=float, default=60)
    parser.add_argument("--warmup", type=float, default=5)
    parser.add_argument("--repetition", type=int, default=1)
    parser.add_argument(
        "--source", choices=("synthetic", "hardware", "both"), default="both"
    )
    parser.add_argument("--width", choices=("8", "16", "both"), default="both")
    parser.add_argument(
        "--streams", choices=("gpio", "combined", "both"), default="both"
    )
    parser.add_argument(
        "--codecs", choices=("raw", "compressed", "both"), default="raw"
    )
    parser.add_argument(
        "--gpio-rate-hz",
        type=int,
        default=1_000_000,
        help="paced GPIO sample rate, must be advertised by the build",
    )
    parser.add_argument("--in-transfers", type=int, default=4)
    parser.add_argument("--transfer-bytes", type=int, default=16384)
    args = parser.parse_args(argv)
    if not args.service:
        parser.error("--service is required")
    if args.no_vcc_logging and (
        args.resume or args.submit_prepared or args.reseal_schedule
    ):
        parser.error("vcc_logging is fixed when preparing a new job")
    if args.reseal_schedule:
        if (
            not args.experiment
            or not args.serial_manifest
            or args.transport
            or args.build_manifest
        ):
            parser.error(
                "resealing requires --experiment and --serial-manifest, without build/transport overrides"
            )
        reseal_schedule(args)
        return 0
    if args.resume or args.submit_prepared:
        retained = any(
            (args.output / n).exists() for n in ("start.json", "submission.json")
        )
        if retained != args.resume:
            parser.error(
                "use --resume for saved submissions, --submit-prepared before admission"
            )
        if (
            args.prepare_only
            or args.experiment
            or args.build_manifest
            or args.serial_manifest
            or args.transport
        ):
            parser.error("follow retained inputs without source/build overrides")
    else:
        if not all(
            (args.experiment, args.build_manifest, args.transport, args.serial_manifest)
        ):
            parser.error(
                "new jobs require --experiment, --build-manifest, --serial-manifest and --transport"
            )
        args.campaign = campaign
        prepare(args, bind_submission=True)
        if args.prepare_only:
            return 0
    return follow(
        args.output,
        args.service,
        authorize_start=authorize_start,
        bind_submission=bind_submission,
    )


if __name__ == "__main__":
    raise SystemExit(main())
