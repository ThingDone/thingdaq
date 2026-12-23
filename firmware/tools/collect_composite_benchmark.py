"""Collect one benchmark window, or regenerate reports from sealed run directories."""

import argparse
import hashlib
import json
import math
import os
import platform
import subprocess
import sys
import time
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import thingdone_daq
from thingdone_daq import usb_transport
from thingdone_daq.discovery import DeviceNotFoundError
from thingdone_daq.usb_transport import (
    UsbAccessError,
    UsbBindingUnavailable,
    UsbLibraryUnavailable,
)

from firmware.tools import experiment_evidence as evidence
from firmware.tools.build_firmware import source_fingerprint
from firmware.tools.composite_usb_benchmark import (
    ROOT,
    make_plan,
    pinned_input,
    read_frozen_build,
)
from firmware.tools.composite_usb_candidate import CANDIDATE
from firmware.tools.composite_usb_native_window import capture_native, host_load
from firmware.tools.composite_usb_rate_sweep import rate_sweeps, reference_patterns
from firmware.tools.composite_usb_tuning import (
    BUFFER_PROFILES,
    POLICY,
    make_tuning_plan,
    transfer_configuration,
)
from firmware.tools.composite_usb_window_report import publish
from firmware.tools.composite_usb_workloads import (
    CAPACITY,
    RECOVERY,
    capacity_build,
    pin_precondition,
    vendor_speed,
    window_build,
)
from webusb import serve


def digest(value):
    return hashlib.sha256(evidence.canonical_json_text(value).encode()).hexdigest()


def collector_fingerprint():
    return source_fingerprint(
        [
            Path(__file__),
            Path(__file__).with_name("composite_usb_native_window.py"),
            Path(__file__).with_name("protocol_v3_qualification.py"),
            Path(__file__).with_name("release140_replay.py"),
            Path(__file__).with_name("composite_usb_workloads.py"),
            Path(__file__).with_name("composite_usb_recovery.py"),
            Path(__file__).with_name("composite_usb_rate_sweep.py"),
            Path(__file__).with_name("composite_usb_tuning.py"),
            Path(__file__).with_name("composite_usb_window_report.py"),
            ROOT / "webusb/benchmark-runner.js",
        ]
    )


def request(args):
    plan = make_plan()
    if args.cell.startswith("rate/"):
        _, series, _ = args.cell.split("/")
        cell = rate_sweeps(plan)[series][args.cell]
    else:
        cell = plan["workload_cells"].get(args.cell) or plan["cells"][args.cell]
    base_cell = cell.get("base_cell", args.cell)
    policy = plan["policy"]
    condition = policy["conditions"][cell["condition"]]
    if args.transport != condition["transport"]:
        raise ValueError("transport differs from matrix cell")
    window = next(
        (
            w
            for w in plan["schedule"]
            if w["cell"] == base_cell and w["repetition"] == args.repetition
        ),
        None,
    )
    if window is None:
        raise ValueError("repetition must be 0 (screen) or 1–3 (measured)")
    duration = args.duration if args.duration is not None else window["window_seconds"]
    warmup = (
        args.warmup if args.warmup is not None else window["excluded_warmup_seconds"]
    )
    role = getattr(args, "qualification_role", None)
    qualification = {}
    maximum = 300
    if role:
        candidate = evidence.load_json_object(CANDIDATE)
        if (
            args.simulate
            or args.hardware_serial != candidate["hardware_serial"]
            or cell.get("workload") not in ("static", "high-transition")
            or args.buffer_profile is not None
        ):
            raise ValueError(
                "qualification needs frozen settings and a physical candidate acquisition"
            )
        if role == "comparison" and (args.transport == "webusb" or not args.repetition):
            raise ValueError("qualification comparisons require a measured native arm")
        if role == "endurance":
            if args.transport == "serial" or not args.repetition:
                raise ValueError("endurance requires a measured vendor window")
            endurance = pinned_input(candidate["qualification_plan"])["endurance"]
            maximum = endurance["measured_seconds_per_run"]
            planned_warmup = endurance["excluded_warmup_seconds"]
            window = {
                **window,
                "window_seconds": maximum,
                "excluded_warmup_seconds": planned_warmup,
            }
            warmup = planned_warmup if args.warmup is None else args.warmup
            if warmup != planned_warmup:
                raise ValueError("endurance warmup differs from the qualification plan")
            duration = maximum if args.duration is None else duration
            if duration != maximum:
                raise ValueError(
                    "endurance duration differs from the qualification plan"
                )
        qualification = {
            "qualification_role": role,
            "platform": platform.system(),
            "candidate_sha256": evidence.sha256_file(CANDIDATE),
        }
    if not (
        0 < duration <= maximum
        and 0 <= warmup <= 60
        and math.isfinite(duration + warmup)
    ):
        raise ValueError(
            f"require a positive window up to {maximum} s and a warmup from 0–60 s"
        )
    build = plan["matched_builds"][condition["build"]]
    if args.build_manifest.name != "build-manifest.json":
        raise ValueError("expected build-manifest.json with adjacent firmware.ino.hex")
    tuning = None
    controls = policy["host_controls"]
    if args.buffer_profile is not None:
        if cell.get("workload") in RECOVERY:
            raise ValueError(
                "buffer tuning requires a steady acquisition or capacity cell"
            )
        tuning = transfer_configuration(
            evidence.load_json_object(POLICY)["buffer_tuning"],
            controls,
            args.transport,
            args.buffer_profile,
            controls["vendor"]["transfer_bytes"]
            if args.transfer_bytes is None
            else args.transfer_bytes,
            controls["vendor"]["in_transfers"]
            if args.in_transfers is None
            else args.in_transfers,
        )
        controls = {**controls, "vendor": tuning["host"]}
        build = window_build(
            args.build_manifest,
            condition["build"],
            capacity=cell.get("workload") == "capacity",
            simulate=args.simulate,
            buffer_profile=args.buffer_profile,
        )
    elif args.transfer_bytes is not None or args.in_transfers is not None:
        raise ValueError("transfer overrides require --buffer-profile")
    elif role:
        profile = "serial" if args.transport == "serial" else "rates"
        frozen = candidate["firmware"][profile]
        build = {
            k: frozen[k] for k in ("manifest_sha256", "source_revision", "build_id")
        }
        build["firmware_sha256"] = next(
            a["sha256"] for a in frozen["artifacts"] if a["path"] == "firmware.ino.hex"
        )
    elif "sweep" in cell:
        build = window_build(
            args.build_manifest,
            condition["build"],
            capacity=cell["workload"] == "capacity",
            simulate=args.simulate,
        )
    elif cell.get("workload") == "capacity":
        build = capacity_build(
            args.build_manifest, condition["build"], simulate=args.simulate
        )
    manifest, _ = read_frozen_build(args.build_manifest.parent, build)
    usb = json.loads(manifest)["usb_profile"]
    patches = usb["platform"].get("patches", {})
    manifest_lacks_rate = (
        "sweep" in cell
        and cell["gpio_sample_rate_hz"] > 1_000_000
        and not any(
            rate["rate_profile"] == cell["rate_profile"]
            and rate["gpio_sample_rate_hz"] == cell["gpio_sample_rate_hz"]
            for rate in usb.get("experimental_rate_pages", {}).get("rate_profiles", [])
        )
    )
    if tuning and usb.get("buffer_settings") != tuning["firmware"]:
        raise ValueError(
            "manifest firmware tuning differs from requested configuration"
        )
    context = evidence.load_json_object(args.context) if args.context else {}
    workload = cell.get("workload")
    reference = None
    if args.reference:
        if workload in ("capacity", *RECOVERY):
            raise ValueError(
                "pin timing references apply only to acquisition workloads"
            )
        reference = evidence.load_json_object(args.reference)
        if (
            args.simulate
            or reference.get("hardware_serial") != args.hardware_serial
            or not reference.get("instrument")
            or not reference.get("stimulus_id")
            or reference["stimulus_id"] != context.get("stimulus_id")
        ):
            raise ValueError(
                "reference must identify the physical board, stimulus and independent instrument"
            )
        rates = [
            reference[k]
            for k in ("gpio_measured_hz", "adc_measured_hz")
            if k in reference
        ]
        if (not rates and "sweep" not in cell) or not all(
            type(v) in (int, float) and math.isfinite(v) and v > 0 for v in rates
        ):
            raise ValueError("reference needs positive, finite measured rates in Hz")
    sdk = Path(thingdone_daq.__file__).resolve().parent
    browser = args.transport == "webusb"
    stimulus = context.get("stimulus_configuration")
    if workload == "capacity":
        stimulus = CAPACITY
    elif workload in RECOVERY:
        stimulus = "firmware protocol-v3 synthetic GPIO"
    elif args.simulate:
        stimulus = (
            "browser protocol-v3 golden frames"
            if browser
            else policy["stimulus"]["fixture"]
        )
    pair_id = window["pair_id"]
    if workload:
        pair_id += f"@{workload}@{cell['required_mbps']}"
    if "sweep" in cell:
        pair_id += f"@rate/{cell['gpio_sample_rate_hz']}"
    return {
        "kind": "composite-usb-benchmark-request",
        "schema_version": 1,
        **window,
        **qualification,
        "cell": args.cell,
        "pair_id": pair_id,
        "case": cell,
        "condition": condition,
        "controls": controls,
        "controls_sha256": digest(controls),
        **(
            {
                "buffer_tuning": tuning,
                "tuning_policy_sha256": evidence.sha256_file(POLICY),
            }
            if tuning
            else {}
        ),
        "required_equal_observations": policy["required_equal_observations"],
        **(
            {
                "rate_limits": {
                    key: value
                    for key, value in evidence.load_json_object(POLICY)[
                        "buffer_tuning"
                    ].items()
                    if key in ("max_stop_seconds", "cadence_tolerance_ppm")
                },
                "manifest_lacks_rate": manifest_lacks_rate,
                "reference_patterns": reference_patterns(reference, cell, args.run_id),
            }
            if "sweep" in cell or role
            else {}
        ),
        "reference": reference,
        "reference_sha256": evidence.sha256_file(args.reference)
        if args.reference
        else None,
        "duration": duration,
        "warmup_seconds": warmup,
        "build": build,
        "patch_sha256": patches,
        "build_manifest": str(args.build_manifest.resolve()),
        "policy_sha256": plan["policy_sha256"],
        "request_id": args.run_id,
        "runner_job_id": args.job_id,
        "hardware_serial": args.hardware_serial,
        "transport": args.transport,
        "simulate": args.simulate,
        "stimulus": stimulus,
        "context": context,
        "context_sha256": evidence.sha256_file(args.context) if args.context else None,
        "sdk_sha256": source_fingerprint(list(sdk.rglob("*.py")), root=sdk),
        "page_sha256": serve.provenance()["source_sha256"],
        "collector_sha256": collector_fingerprint(),
        "collector_commit": subprocess.check_output(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True
        ).strip(),
        "diagnostic_request": {
            "code": int(usb_transport._Request.DIAGNOSTICS),
            "bytes": usb_transport._DIAGNOSTICS.size,
        },
        "browser_origin": f"http://localhost:{args.browser_port}" if browser else None,
        "browser_profile": str(args.browser_profile.resolve())
        if args.browser_profile
        else None,
    }


def decode_browser_counters(raw):
    """Recover exact BigInt values from the page without coercing IDs or hex."""

    def counters(record, keys=None):
        for key in record if keys is None else keys:
            value = record.get(key)
            if isinstance(value, str) and value.isascii() and value.isdecimal():
                record[key] = int(value)

    for name in ("begin", "end"):
        snap = raw.get(name, {})
        counters(
            snap, ("wire_bytes", "decoded_bytes", "sequence_errors", "missing_items")
        )
        for section in ("reader", "status", "checked", "mismatches"):
            counters(snap.get(section, {}))
        for stream in snap.get("streams", {}).values():
            counters(stream)
    for section in ("final_status", "final_reader", "final_loss"):
        counters(raw.get(section, {}))
    for stream in raw.get("final_decoded", {}).values():
        counters(stream)


def collect_browser(req, args):
    if not req["simulate"] and not (
        args.browser_profile and args.browser_profile.is_dir()
    ):
        return {
            "unavailable": "Physical WebUSB needs an existing dedicated browser profile with a grant"
        }
    speed = None
    if not req["simulate"] and req["case"].get("required_mbps"):
        speed = vendor_speed(req["hardware_serial"])
        if speed != req["case"]["required_mbps"]:
            return {
                "unavailable": f"required WebUSB path unavailable (observed {speed} Mb/s)"
            }
    with ThreadingHTTPServer(("127.0.0.1", args.browser_port), serve.Handler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            command = [
                "node",
                str(ROOT / "webusb/benchmark-runner.js"),
                req["browser_origin"],
            ]
            if args.browser_profile:
                command.append(str(args.browser_profile.resolve()))
            result = subprocess.run(
                command,
                env=dict(os.environ, THINGDAQ_PYTHON=sys.executable),
                check=False,
                input=json.dumps(req),
                text=True,
                capture_output=True,
                timeout=req["duration"] + req["warmup_seconds"] + 90,
            )
            if result.returncode:
                raise RuntimeError(result.stderr.strip())
            raw = json.loads(result.stdout)
            if req.get("webusb_release"):
                decode_browser_counters(raw)
            if speed is not None:
                raw["usb"] = {"negotiated_mbps": speed}
            for name in ("begin", "end"):
                snap = raw.get(name, {})
                if "diagnostic_hex" in snap:
                    try:
                        diag = usb_transport.decode_vendor_diagnostics(
                            bytes.fromhex(snap["diagnostic_hex"]), raw["generation"]
                        )
                        if (
                            not diag["run_valid"]
                            or diag["run_id"] != snap["status"]["run_id"]
                        ):
                            raise ValueError("vendor diagnostic run ID mismatch")
                        snap["diagnostics"] = diag
                    except (
                        usb_transport.UsbSessionError,
                        usb_transport.UsbLeaseLostError,
                        ValueError,
                    ) as exc:
                        raw["errors"].append(str(exc))
            return raw
        finally:
            server.shutdown()
            thread.join()


def retain(args):
    req = request(args)
    directory = args.output
    # Exclusive admission prevents concurrent/retried callers from opening the board twice.
    directory.mkdir(parents=True, exist_ok=False)
    write_json(directory / "request.json", req)
    if "qualification_role" in req:
        for name in ("context", "reference"):
            source = getattr(args, name)
            if source:
                destination = directory / (name + ".json")
                destination.write_bytes(source.read_bytes())
                if (
                    evidence.sha256_file(destination) != req[name + "_sha256"]
                    or evidence.load_json_object(destination) != req[name]
                ):
                    raise ValueError(f"{name} changed during qualification admission")
    raw = observe(req, args)
    raw["request_sha256"] = digest(req)
    write_json(directory / "raw.json", {"sha256": digest(raw), "observation": raw})


def observe(req, args):
    """Measure on this worker. The submitter may have frozen the request elsewhere."""
    cpu_model = platform.processor()
    if platform.system() == "Linux":
        try:
            cpu_model = next(
                (
                    line.partition(":")[2].strip()
                    for line in Path("/proc/cpuinfo").read_text().splitlines()
                    if line.startswith("model name")
                ),
                cpu_model,
            )
        except OSError:
            pass
    raw = {
        "created": datetime.now().astimezone().date().isoformat(),
        "errors": [],
        "started_utc_ns": time.time_ns(),
        "host": {
            "host_id": platform.node(),
            "os_version": platform.platform(),
            "kernel_version": platform.release(),
            "cpu_model": cpu_model or None,
            "runtime_version": platform.python_version(),
            "cpu_affinity": sorted(os.sched_getaffinity(0))
            if hasattr(os, "sched_getaffinity")
            else None,
        },
        "load_before": host_load(),
    }
    try:
        missing = pin_precondition(req)
        if (
            req["transport"] == "webusb"
            and not req["simulate"]
            and not args.browser_profile
        ):
            raw.update(collect_browser(req, args))
        elif missing:
            raw["unavailable"] = missing
        elif req["transport"] == "webusb":
            raw.update(collect_browser(req, args))
        else:
            capture_native(req, raw)
    except (
        DeviceNotFoundError,
        UsbAccessError,
        UsbBindingUnavailable,
        UsbLibraryUnavailable,
    ) as exc:
        raw["unavailable"] = str(exc)
    except Exception as exc:  # noqa: BLE001 - retain a failed measurement and its partial evidence
        raw["errors"].append(f"{type(exc).__name__}: {exc}")
    raw["load_after"] = host_load()
    return raw


def write_json(path, value):
    evidence.atomic_write_text(path, evidence.canonical_json_text(value))


def load_run(directory):
    req = evidence.load_json_object(directory / "request.json")
    sealed = evidence.load_json_object(directory / "raw.json")
    raw = sealed["observation"]
    if sealed["sha256"] != digest(raw) or raw["request_sha256"] != digest(req):
        raise ValueError(f"retained measurement hash mismatch in {directory}")
    return (
        req,
        raw,
        {
            "directory": str(directory.resolve()),
            "request_sha256": digest(req),
            "raw_sha256": evidence.sha256_file(directory / "raw.json"),
        },
    )


def argument_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)
    collect = subs.add_parser("collect")
    collect.add_argument("--cell", required=True)
    collect.add_argument(
        "--qualification-role",
        choices=("acquisition", "comparison", "endurance"),
        help="bind this physical collection to the frozen Phase 08 candidate",
    )
    collect.add_argument(
        "--transport", choices=("serial", "usb", "webusb"), required=True
    )
    collect.add_argument("--hardware-serial", required=True)
    collect.add_argument("--build-manifest", required=True, type=Path)
    collect.add_argument("--duration", type=float)
    collect.add_argument("--warmup", type=float)
    collect.add_argument("--repetition", required=True, type=int)
    collect.add_argument(
        "--output", required=True, type=Path, help="new retained run directory"
    )
    collect.add_argument(
        "--run-id", required=True, help="unique caller-supplied resume identity"
    )
    collect.add_argument("--job-id", help="retained rig job ID when scheduled")
    collect.add_argument(
        "--context",
        type=Path,
        help="rig stimulus, independent reference and host/USB observations JSON",
    )
    collect.add_argument(
        "--reference", type=Path, help="independent instrument measurement JSON"
    )
    collect.add_argument(
        "--buffer-profile",
        choices=BUFFER_PROFILES,
        help="measure a Phase 07 build carrying this buffer profile",
    )
    collect.add_argument("--transfer-bytes", type=int)
    collect.add_argument("--in-transfers", type=int)
    collect.add_argument("--simulate", action="store_true")
    collect.add_argument("--browser-port", default=8000, type=int)
    collect.add_argument(
        "--browser-profile",
        type=Path,
        help="dedicated, closed Chromium profile with a prior localhost grant",
    )
    resume = subs.add_parser(
        "resume", help="verify identity and regenerate reports without opening a device"
    )
    resume.add_argument("--run-id", required=True)
    resume.add_argument("--output", required=True, type=Path)
    report = subs.add_parser("report")
    report.add_argument("runs", nargs="+", type=Path)
    report.add_argument("--output", required=True, type=Path)
    tuning = subs.add_parser(
        "tuning-plan", help="generate the Phase 07 diagnostic plan offline"
    )
    tuning.add_argument("--output", type=Path, required=True, help="plan JSON file")
    tuning.add_argument(
        "--phase06-working",
        type=Path,
        help="dated playbook Working directory containing the pinned normalized distributions",
    )
    return parser


def main(argv=None):
    args = argument_parser().parse_args(argv)
    if args.command == "tuning-plan":
        write_json(args.output, make_tuning_plan(args.phase06_working))
        return 0
    if args.command == "collect":
        retain(args)
    runs = [
        load_run(p) for p in (args.runs if args.command == "report" else [args.output])
    ]
    if args.command == "resume" and runs[0][0]["request_id"] != args.run_id:
        raise ValueError("resume identity differs from retained request")
    result = publish(runs, args.output)
    if any(row["result"] == "FAILED" for row in result["runs"]):
        return 1
    return 2 if any(row["result"] == "UNVERIFIED" for row in result["runs"]) else 0


if __name__ == "__main__":
    sys.exit(main())
