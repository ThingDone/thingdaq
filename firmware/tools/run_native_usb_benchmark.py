#!/usr/bin/env python3
"""Freeze/run/resume native Serial versus libusb benchmarks on the shared rig.

Use an explicit composite experiment checkout for its SDK and existing capture
implementation. Firmware is never rebuilt or modified. Every source and image
is hashed, and every HTTP request uses the retained-job runner.
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import zipfile
from pathlib import Path

import run_input_isolation as rig
from rig_usb_dependencies import usb_binding_files

ROOT = Path(__file__).resolve().parents[2]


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
        "webusb/public/*",
        "protocol/fixtures-v3/*.bin",
    ):
        for path in source.glob(pattern):
            if path.is_file():
                files[path.relative_to(source).as_posix()] = path.read_bytes()
    files.update(usb_binding_files())
    worker = "firmware/tests/rig_native_usb_benchmark.py"
    files[worker] = (ROOT / worker).read_bytes()
    return files


def prepare(args):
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
    budget = len(cases) * (args.duration + args.warmup + 8) + 45
    if not 0 < args.duration <= 600 or not 0 <= args.warmup <= 30 or budget > 850:
        raise ValueError("split the matrix into jobs below the rig's 900 s limit")
    request = {
        "kind": "native-usb-benchmark",
        "schema_version": 1,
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
    files = bundle_files(args.experiment)
    request["bundle_sha256"] = {
        name: rig.digest(data) for name, data in sorted(files.items())
    }
    files["request.json"] = (json.dumps(request, sort_keys=True) + "\n").encode()
    bundle = io.BytesIO()
    with zipfile.ZipFile(bundle, "w") as archive:
        for name, data in sorted(files.items()):
            archive.writestr(
                zipfile.ZipInfo(name), data, compress_type=zipfile.ZIP_DEFLATED
            )
    program = (
        "import base64, io, os, pathlib, subprocess, sys, tempfile, zipfile\n"
        f"bundle = base64.b64decode({base64.b64encode(bundle.getvalue()).decode()!r})\n"
        "with tempfile.TemporaryDirectory() as directory:\n"
        "    root = pathlib.Path(directory)\n"
        "    with zipfile.ZipFile(io.BytesIO(bundle)) as archive: archive.extractall(root)\n"
        "    env = dict(os.environ, PYTHONPATH=os.pathsep.join(map(str, (root, root/'daq_api/src'))))\n"
        "    sys.exit(subprocess.run([sys.executable, '-m', 'firmware.tests.rig_native_usb_benchmark'],\n"
        f"                            cwd=root, env=env, timeout={budget}).returncode)\n"
    )
    args.output.mkdir(parents=True, exist_ok=False)
    (args.output / "firmware.ino.hex").write_bytes(firmware)
    (args.output / "build-manifest.json").write_bytes(manifest_bytes)
    (args.output / "rig-program.py").write_text(program)
    save(args.output / "request.json", request)
    save(
        args.output / "provenance.json",
        {
            "service": args.service,
            "program_sha256": rig.digest(program.encode()),
            "firmware_sha256": rig.digest(firmware),
            "request_sha256": rig.digest(files["request.json"]),
            "planned_program_seconds": budget,
        },
    )


def follow(directory, service):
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
        )
        summary = rig.classify_result(result, expected_cells=len(request["cases"]))
        for row in summary["evidence"]:
            if row.get("request_sha256") != saved["request_sha256"]:
                raise ValueError("worker evidence belongs to a different request")
        if (
            summary["evidence"]
            and [r.get("case") for r in summary["evidence"]] != request["cases"]
        ):
            raise ValueError("worker returned missing, duplicate or reordered cells")
        save(directory / "summary.json", summary)
        print(
            json.dumps({k: v for k, v in summary.items() if k != "evidence"}),
            flush=True,
        )
        return 0 if summary["outcome"] == "PASS" else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--experiment", type=Path)
    parser.add_argument("--build-manifest", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--service", default=os.environ.get("FW_RIG_SERVICE"), required=False
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--resume", action="store_true")
    mode.add_argument("--submit-prepared", action="store_true")
    parser.add_argument("--prepare-only", action="store_true")
    workload = parser.add_mutually_exclusive_group()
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
    parser.add_argument("--in-transfers", type=int, default=4)
    parser.add_argument("--transfer-bytes", type=int, default=16384)
    args = parser.parse_args()
    if not args.service:
        parser.error("--service is required")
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
            or args.transport
        ):
            parser.error("follow retained inputs without source/build overrides")
    else:
        if not all((args.experiment, args.build_manifest, args.transport)):
            parser.error(
                "new jobs require --experiment, --build-manifest and --transport"
            )
        prepare(args)
        if args.prepare_only:
            return 0
    return follow(args.output, args.service)


if __name__ == "__main__":
    raise SystemExit(main())
