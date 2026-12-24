"""Plan, resume and regrade private release campaigns.

Use plan --root W, then a generated run or grade command. Live runs read
W/assignment.json and W/bindings.json (stage -> profile -> manifest path).
New admissions and retries require a clean checkout at the plan revision
or a descendant with unchanged measured inputs, including the worker bundle.
Candidate images must still be built at the plan revision.
A stimulus requires assignment.stimuli[name] with an authorized independent
instrument, fixture_id and periodic_words_from_sample_zero. Store measurements
as job/reference.json keyed to request_id (the native request digest).
Use --simulate for isolated offline fixtures, without credentials or rig I/O.
"""

import argparse
import fcntl
import os
import subprocess
import uuid
from pathlib import Path

from firmware.tools import run_native_usb_benchmark as native
from firmware.tools.experiment_evidence import load_json_object as read
from firmware.tools.release140_cases import fingerprint, fsync_directory, write_once
from firmware.tools.release140_grade import fixture
from firmware.tools.release140_plan import plan


def git(*args):
    return subprocess.check_output(["git", *args], cwd=native.ROOT, text=True).strip()


def record(path, data):
    if path.exists():
        if fingerprint(read(path)) != fingerprint(data):
            raise ValueError(f"changed sealed record {path}")
    else:
        write_once(path, data)


def windows(meta):
    spec = meta["spec"]
    for i, cell in enumerate(spec["cells"]):
        if "transition" in cell:
            continue
        case = {
            **meta["binding"],
            **{
                k: spec[k]
                for k in (
                    "repetition",
                    "transport",
                    "duration",
                    "warmup",
                    "in_transfers",
                    "transfer_bytes",
                    "read_size",
                    "experiment",
                    "stimulus",
                    "stage",
                )
            },
            "cell": cell,
            "settings_hex": spec["settings"][i],
            "slot": spec["slot"],
            "window": i,
        }
        if len(spec["cells"]) > 1:
            case["job_cells"] = spec["cells"]
        case["case_id"] = fingerprint(case)
        yield case


def simulate(meta):
    spec = meta["spec"]
    if spec["experiment"] == "transitions":
        from firmware.tests.rig_native_usb_benchmark import measure_transition
        from firmware.tools.transition_peer import TransitionPeer

        peer = TransitionPeer()
        req = dict(spec, hardware_serial="simulation", build_id="simulation")
        return {
            "matrix": [measure_transition(req, c, peer=peer) for c in spec["cells"]]
        }
    if spec["experiment"] == "static":
        from firmware.tools.release140_static import simulate_case

        return {"windows": [simulate_case(case) for case in windows(meta)]}
    return {
        "windows": [fixture(case, "offline counters only") for case in windows(meta)]
    }


def prepare_attempt(root, spec, revision, simulated):
    if simulated:
        binding = {
            "board": "unassigned",
            "build": {
                "build_id": "simulation",
                "git_commit": revision,
                "hex_sha256": None,
                "manifest_sha256": None,
            },
            "build_flags": [],
            "cpus": None,
        }
    else:
        from firmware.tools.release140_admission import bind

        binding = bind(root, spec, revision)
    meta = {
        "attempt": uuid.uuid4().hex,
        "spec": spec,
        "binding": binding,
        "revision": revision,
        "simulated": simulated,
    }
    directory = Path(spec["evidence"])
    directory.parent.mkdir(parents=True, exist_ok=True)
    # Under campaign.lock, keep incomplete attempts outside the jobs/ scan.
    if directory.exists():
        raise FileExistsError(directory)
    staging = root / f".attempt-{meta['attempt']}"
    staging.mkdir(mode=0o700)
    write_once(staging / "attempt.json", meta)
    staging.rename(directory)
    fsync_directory(directory.parent)
    fsync_directory(root)
    return meta


def execute(root, document, selected, action):
    from firmware.tools.release140_report import report

    simulated = document["simulated"]
    revision = document["revision"]
    specs = {r["slot"]: r for r in document["jobs"]}
    attempts = {}
    for path in sorted((root / "jobs").glob("*")):
        meta = read(path / "attempt.json")
        if (
            fingerprint(meta["spec"]) != fingerprint(specs[path.name])
            or meta["revision"] != revision
            or meta["simulated"] is not simulated
        ):
            raise ValueError("changed attempt")
        attempts[path.name] = meta
    if not simulated and action == "run":
        from firmware.tools.release140_admission import resume_all

        resume_all(root, attempts, selected)
    for slot in selected:
        if slot not in attempts and action == "run":
            attempts[slot] = prepare_attempt(root, specs[slot], revision, simulated)
        if slot not in attempts or action == "grade":
            continue
        meta = attempts[slot]
        directory = Path(meta["spec"]["evidence"])
        if simulated:
            if not (directory / "simulation.json").exists():
                if (directory / "grade.json").exists():
                    raise ValueError("graded simulation removed")
                write_once(directory / "simulation.json", simulate(meta))
        else:
            from firmware.tools.release140_admission import follow

            follow(root, meta, True)
    index = report(attempts)
    native.save(root / "index.json", index)
    for slot in selected:
        row = index["jobs"].get(
            slot, {"verdict": "UNVERIFIED", "reasons": ["no attempt"]}
        )
        print(specs[slot]["name"], row["verdict"], *row.get("reasons", []))
    return int(any(index["jobs"].get(s, {}).get("verdict") == "FAIL" for s in selected))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "run", "grade"))
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--stage")
    parser.add_argument("--case")
    parser.add_argument("--repetition", type=int)
    parser.add_argument("--simulate", action="store_true")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    if args.simulate:
        root = root / "simulation"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / "campaign.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = root / "plan.json"
        revision = read(path)["revision"] if path.exists() else git("rev-parse", "HEAD")
        document = plan(root, revision, args.simulate)
        if args.action != "plan" and not path.exists():
            parser.error("create the campaign plan first")
        record(path, document)
        selected = {
            r["slot"]: r
            for r in document["jobs"]
            if (args.stage is None or args.stage == r["stage"])
            and (args.case is None or args.case == r["name"])
            and (args.repetition is None or args.repetition == r["repetition"])
        }
        if not selected:
            parser.error("no matching case")
        if args.action == "plan":
            print(path, len(selected))
            return 0
        if args.action == "run" and not args.simulate and len(selected) != 1:
            parser.error("select one live job with --stage --case --repetition")
        return execute(root, document, selected, args.action)


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(main())
