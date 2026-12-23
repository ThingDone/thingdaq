#!/usr/bin/env python3
"""List, freeze, submit or resume one Phase 08 physical job. Run once per schedule row."""

import argparse
import base64
import io
import json
import os
import zipfile
from pathlib import Path

import run_input_isolation as rig
from rig_usb_dependencies import usb_binding_files
from run_composite_preflight import job_lock

from firmware.tools import collect_composite_benchmark as collector
from firmware.tools import composite_usb_qualification as q
from firmware.tools.composite_usb_rate_sweep import rate_sweeps

GATES = (
    "repeat-lifecycle",
    "cdc-coexistence",
    "ownership",
    "host-stall",
    "lease-expiry",
    "usb-reset",
    "endpoint-recovery",
    "browser-suspension",
)
ROOT = q.ROOT


def schedule(candidate, bench):
    policy = q.pinned_input(candidate["qualification_plan"])["endurance"]
    targets = {
        (w, mode, policy["control_gpio_hz"])
        for w in policy["gpio_width_bits"]
        for mode in policy["streams"]
    }
    targets.update(
        (c["gpio_width_bits"], c["streams"], c["gpio_sample_rate_hz"])
        for c in policy["phase07_admitted_higher_rate_cells"]
    )
    cells = {}
    for sweep in rate_sweeps(bench).values():
        for key, cell in sweep.items():
            if (
                cell["condition"] == "native-vendor"
                and cell["workload"] == "high-transition"
            ):
                cells[
                    cell["gpio_width_bits"],
                    cell["streams"],
                    cell["gpio_sample_rate_hz"],
                ] = key
    rows = {}
    for width, mode, rate in sorted(targets):
        for rep in range(1, policy["separate_runs"] + 1):
            name = f"gpio{width}-{mode}-{rate}-r{rep}"
            rows[name] = {
                "gate": "endurance",
                "cell": cells[width, mode, rate],
                "repetition": rep,
                "duration": policy["measured_seconds_per_run"],
                "warmup": policy["excluded_warmup_seconds"],
            }
    rows.update({g: {"gate": g} for g in GATES})
    return rows


def frozen_files():
    # Use repository-relative names so a spawned child imports the identical worker.
    paths = [
        *ROOT.glob("daq_api/src/thingdone_daq/**/*.py"),
        *ROOT.glob("webusb/public/*"),
        *ROOT.glob("protocol/fixtures-v3/*.bin"),
        *ROOT.glob("firmware/tools/composite_usb_*.py"),
        *(
            ROOT / name
            for name in (
                "webusb/serve.py",
                "webusb/benchmark-runner.js",
                "webusb/lifecycle-runner.cjs",
                "firmware/tools/collect_composite_benchmark.py",
                "firmware/tools/protocol_v3_qualification.py",
                "firmware/tools/release140_replay.py",
                "firmware/tools/build_firmware.py",
                "firmware/tools/build_composite_usb.py",
                "firmware/tools/dump_usb_descriptors.py",
                "firmware/tools/experiment_evidence.py",
                "firmware/tools/freeze_soak_candidate.py",
                "firmware/tests/rig_composite_preflight.py",
                "protocol/protocol-v3.json",
                "experiments/composite-usb.json",
                "experiments/composite-usb-rev1.json",
                "experiments/composite-usb-candidate.json",
                "experiments/composite-usb-qualification-plan.json",
                "experiments/composite-usb-tuning.json",
                "experiments/composite-usb-benchmark.json",
                "doc/results/composite-usb-firmware.json",
                "firmware/soak/protocol-v3-release.json",
            )
        ),
    ]
    files = {
        p.relative_to(ROOT).as_posix(): p.read_bytes() for p in paths if p.is_file()
    }
    # This historical worker hashes the original descriptor at its original path.
    files["experiments/composite-usb.json"] = files[
        "experiments/composite-usb-rev1.json"
    ]
    files.update(usb_binding_files())
    return files


def freeze(directory, name, working, service, context=None, reference=None):
    candidate = q.evidence.load_json_object(q.CANDIDATE)
    bench = q.make_plan()
    row = schedule(candidate, bench)[name]
    run_id = directory.name
    job = {
        **row,
        "id": run_id,
        "serial": candidate["hardware_serial"],
        "inputs": q.probe_inputs(candidate),
        "candidate_sha256": q.evidence.sha256_file(q.CANDIDATE),
    }
    files = frozen_files()
    for profile in ("rates", "serial"):
        fw = candidate["firmware"][profile]
        manifest = working / fw["manifest_relative_to_working"]
        identity = {
            "manifest_sha256": fw["manifest_sha256"],
            "firmware_sha256": q.hex_digest(candidate, profile),
        }
        _, image = collector.read_frozen_build(manifest.parent, identity)
        files[profile + "/firmware.ino.hex"] = image
        job[profile + "_build_id"] = fw["build_id"]
    cells = bench["workload_cells"].values()
    control = next(
        c
        for c in cells
        if c["condition"] == "native-vendor"
        and c["workload"] == "high-transition"
        and c["gpio_width_bits"] == 8
        and c["streams"] == "digital-only"
        and c["gpio_policy"] == "RAW"
    )
    job["settings_hex"] = job["rollback_settings_hex"] = control["v3_settings_hex"]
    if row["gate"] == "repeat-lifecycle":
        combined = next(
            c
            for c in cells
            if c["condition"] == "native-vendor"
            and c["workload"] == "high-transition"
            and c["gpio_width_bits"] == 16
            and c["streams"] == "combined"
            and c["gpio_policy"] == "RAW"
            and c["adc_policy"] == "RAW"
        )
        job["sequence"] = [
            control["v3_settings_hex"],
            combined["v3_settings_hex"],
            control["v3_settings_hex"],
        ]
    if row["gate"] == "endurance":
        args = [
            "collect",
            "--qualification-role",
            "endurance",
            "--cell",
            row["cell"],
            "--transport",
            "usb",
            "--hardware-serial",
            job["serial"],
            "--build-manifest",
            str(
                working / candidate["firmware"]["rates"]["manifest_relative_to_working"]
            ),
            "--run-id",
            run_id,
            "--repetition",
            str(row["repetition"]),
            "--duration",
            str(row["duration"]),
            "--warmup",
            str(row["warmup"]),
            "--output",
            str(directory),
        ]
        for key, source in (("context", context), ("reference", reference)):
            if source:
                files[key + ".json"] = source.read_bytes()
                args += ["--" + key, str(source)]
        req = job["request"] = collector.request(
            collector.argument_parser().parse_args(args)
        )
        for key in ("context", "reference"):
            if (
                req[key + "_sha256"]
                and rig.digest(files[key + ".json"]) != req[key + "_sha256"]
            ):
                raise ValueError(f"{key} changed while freezing")
        if (
            req["sdk_sha256"] != job["inputs"]["sdk_sha256"]
            or req["page_sha256"] != job["inputs"]["page_sha256"]
        ):
            raise ValueError("installed SDK or browser source differs from candidate")
    elif row["gate"] in ("host-stall", "lease-expiry", "usb-reset"):
        workload = {
            "host-stall": "read-pause",
            "lease-expiry": "lease-expiry",
            "usb-reset": "reset-reconnect",
        }[name]
        case = next(
            c
            for c in cells
            if c["workload"] == workload
            and c["condition"] == "native-vendor"
            and c["required_mbps"] == 480
        )
        job["recovery_request"] = {
            "case": case,
            "controls": bench["policy"]["host_controls"],
            "build": {"build_id": job["rates_build_id"]},
            "transport": "usb",
            "simulate": False,
            "context": {},
            "warmup_seconds": 1,
            "duration": 2,
            "owned_recovery": True,
            "hardware_serial": job["serial"],
        }
    files["job.json"] = q.evidence.canonical_json_text(job).encode()
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w") as archive:
        for path, data in sorted(files.items()):
            archive.writestr(
                zipfile.ZipInfo(path), data, compress_type=zipfile.ZIP_DEFLATED
            )
    seconds = rig.validate_program_budget(row.get("duration", 60), 1) + 90
    program = (
        "import base64, io, os, pathlib, subprocess, sys, tempfile, zipfile\n"
        f"bundle = base64.b64decode({base64.b64encode(payload.getvalue()).decode()!r})\n"
        "with tempfile.TemporaryDirectory() as directory:\n"
        "    root = pathlib.Path(directory)\n"
        "    with zipfile.ZipFile(io.BytesIO(bundle)) as archive: archive.extractall(root)\n"
        "    env = dict(os.environ, PYTHONPATH=os.pathsep.join(map(str, (root, root/'daq_api/src'))))\n"
        "    sys.exit(subprocess.run([sys.executable, '-m', 'firmware.tools.composite_usb_owned_job'],\n"
        f"                            cwd=root, env=env, timeout={seconds}).returncode)\n"
    )
    directory.mkdir(parents=True, exist_ok=False)
    (directory / "firmware.ino.hex").write_bytes(files["rates/firmware.ino.hex"])
    (directory / "rig-program.py").write_text(program)
    rig.save_record(directory / "job.json", job)
    rig.save_record(
        directory / "provenance.json",
        {
            "service": service,
            "job_sha256": collector.digest(job),
            "program_sha256": rig.digest(program.encode()),
            "planned_program_seconds": seconds,
            "firmware_sha256": rig.digest(files["rates/firmware.ino.hex"]),
        },
    )


def follow(directory, service, auth):
    with job_lock(directory):
        saved = q.evidence.load_json_object(directory / "provenance.json")
        job = q.evidence.load_json_object(directory / "job.json")
        firmware = (directory / "firmware.ino.hex").read_bytes()
        program = (directory / "rig-program.py").read_bytes()
        if (
            service != saved["service"]
            or rig.digest(firmware) != saved["firmware_sha256"]
            or rig.digest(program) != saved["program_sha256"]
            or collector.digest(job) != saved["job_sha256"]
        ):
            raise ValueError("retained service, job, firmware or program differs")
        result = rig.submit_program(
            service,
            auth,
            firmware,
            program.decode(),
            directory,
            saved["planned_program_seconds"] + 90,
        )
        summary = rig.classify_result(result, expected_cells=1)
        if (
            summary["test_id"]
            != q.evidence.load_json_object(directory / "start.json")["test_id"]
        ):
            raise ValueError("result belongs to a different submission")
        rows = summary.pop("evidence")
        code = summary["exit_code"]
        if (
            summary["outcome"] != "INFRASTRUCTURE_FAIL"
            and len(rows) == 1
            and code in (0, 1, 2)
            and rows[0].get("request_sha256") == saved["job_sha256"]
            and rows[0].get("result") == {0: "PASS", 1: "FAIL", 2: "UNVERIFIED"}[code]
        ):
            observation = directory / "observations"
            for filename, content in rows[0]["files"].items():
                rel = q.evidence.validate_repository_relative_path(filename, "evidence")
                path = (observation / rel).resolve()
                if (
                    not path.is_relative_to(observation.resolve())
                    or path.suffix != ".json"
                ):
                    raise ValueError("invalid worker evidence path")
                path.parent.mkdir(parents=True, exist_ok=True)
                q.evidence.atomic_write_text(path, content)
            expected = (
                {"rollback", "window"}
                if job["gate"] == "endurance"
                else {"rollback", "lifecycle"}
            )
            if not expected.issubset(
                {p.parent.name for p in observation.glob("*/raw.json")}
            ):
                raise ValueError("missing measurement or cleanup evidence")
            for path in observation.glob("*/raw.json"):
                req, _, provenance = collector.load_run(path.parent)
                name = path.parent.name
                if name == "window":
                    expected_request = {**job["request"], "platform": req["platform"]}
                    if req != expected_request:
                        raise ValueError(
                            "returned window differs from the frozen request"
                        )
                else:
                    gates = {
                        "resources": "runtime-resources",
                        "rollback": "serial-rollback",
                        "lifecycle": job["gate"],
                    }
                    gate = gates[name]
                    if (
                        req.get("gate") != gate
                        or req.get("request_id") != job["id"] + "-" + gate
                    ):
                        raise ValueError("returned probe belongs to another job")
                if req.get("candidate_sha256") != job["candidate_sha256"]:
                    raise ValueError("returned evidence belongs to another candidate")
                rig.save_record(
                    path.parent / "rig-job.json",
                    {
                        "test_id": summary["test_id"],
                        "worker_request_id": req["request_id"],
                        "program_sha256": saved["program_sha256"],
                        "request_sha256": provenance["request_sha256"],
                        "raw_sha256": provenance["raw_sha256"],
                    },
                )
            summary["outcome"] = rows[0]["result"]
        else:
            summary["outcome"] = "INFRASTRUCTURE_FAIL"
            code = 1
        rig.save_record(directory / "summary.json", summary)
        print(json.dumps(summary), flush=True)
        return code


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan", action="store_true")
    mode.add_argument(
        "--job",
        help="schedule key; new evidence directory basename is the unique run ID",
    )
    mode.add_argument(
        "--resume", action="store_true", help="follow saved tag or job ID"
    )
    mode.add_argument("--submit-prepared", action="store_true")
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument(
        "--working", type=Path, help="root containing the candidate's retained builds"
    )
    parser.add_argument("--evidence-dir", type=Path)
    parser.add_argument("--context", type=Path)
    parser.add_argument("--reference", type=Path)
    parser.add_argument("--service", default=os.environ.get("FW_RIG_SERVICE"))
    args = parser.parse_args(argv)
    if args.plan:
        print(
            json.dumps(
                schedule(q.evidence.load_json_object(q.CANDIDATE), q.make_plan()),
                indent=2,
            )
        )
        return 0
    directory = args.evidence_dir
    if not directory or not args.service:
        parser.error("--evidence-dir and --service or FW_RIG_SERVICE required")
    if args.job:
        if not args.working:
            parser.error("new jobs require --working")
        freeze(
            directory,
            args.job,
            args.working,
            args.service,
            args.context,
            args.reference,
        )
        if args.prepare_only:
            return 0
    else:
        if any((args.working, args.context, args.reference, args.prepare_only)):
            parser.error("use retained inputs when following a prepared job")
        retained = any(
            (directory / f).exists() for f in ("start.json", "submission.json")
        )
        if retained != args.resume:
            parser.error(
                "use --resume for a saved tag/job ID, --submit-prepared for a frozen job"
            )
    auth = os.environ.get("FW_RIG_AUTH")
    if not auth:
        key = Path.home() / ".fw_api_key"
        if not key.is_file() or (os.name != "nt" and key.stat().st_mode & 0o077):
            parser.error("private rig credential required")
        auth = key.read_text().strip()
    if not auth:
        parser.error("empty credential")
    return follow(directory, args.service, auth)


if __name__ == "__main__":
    raise SystemExit(main())
