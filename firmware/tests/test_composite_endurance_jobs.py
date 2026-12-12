"""Offline scheduling and worker failures. No fixture opens a physical interface."""

import os
import runpy
import subprocess
import sys
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from firmware.tools import composite_usb_lifecycle as life
from firmware.tools import composite_usb_owned_job as worker

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
runner = import_module("run_composite_endurance")
q = worker.q
CANDIDATE = q.evidence.load_json_object(q.CANDIDATE)


def test_schedule_separates_every_control_and_shortlisted_rate(monkeypatch):
    plan = q.pinned_input(CANDIDATE["qualification_plan"])
    plan["endurance"]["phase07_admitted_higher_rate_cells"].append(
        {
            "gpio_width_bits": 8,
            "streams": "digital-only",
            "gpio_sample_rate_hz": 2000000,
        }
    )
    monkeypatch.setattr(q, "pinned_input", lambda _: plan)
    rows = runner.schedule(CANDIDATE, q.make_plan())
    measured = [r for r in rows.values() if r["gate"] == "endurance"]
    assert len(measured) == 15
    assert {r["gate"] for r in rows.values()} == {"endurance", *runner.GATES}
    for cell in {r["cell"] for r in measured}:
        assert [r["repetition"] for r in measured if r["cell"] == cell] == [1, 2, 3]
    assert all((r["warmup"], r["duration"]) == (5, 600) for r in measured)


@dataclass
class Info:
    hardware_serial: str = CANDIDATE["hardware_serial"]
    build_id: str = CANDIDATE["firmware"]["rates"]["build_id"]
    simulated: bool = False


def test_failed_capture_still_attempts_owned_cleanup(tmp_path, monkeypatch):
    job = {
        "id": "offline",
        "gate": "repeat-lifecycle",
        "serial": Info.hardware_serial,
        "rates_build_id": Info.build_id,
        "candidate_sha256": q.evidence.sha256_file(q.CANDIDATE),
    }
    calls = []
    monkeypatch.setattr(worker, "inputs", lambda _: q.probe_inputs(CANDIDATE))
    monkeypatch.setattr(
        worker, "wait_for_board", lambda *_: SimpleNamespace(info=Info())
    )

    def fail(*args):
        calls.append("acquisition")
        raise ValueError("injected capture failure")

    def cleanup(_job, _log, flash):
        calls.append("cleanup")
        flash()

    def flash():
        calls.append("flash")
        raise RuntimeError("injected flash failure")

    monkeypatch.setattr(worker, "lifecycle", fail)
    monkeypatch.setattr(worker, "rollback", cleanup)
    assert worker.run_owned(job, tmp_path, flash) == 1
    assert calls == ["acquisition", "cleanup", "flash"]
    cells = q.aggregate(list(tmp_path.iterdir()))["cells"]
    for name in ("repeat-lifecycle", "serial-rollback"):
        assert cells[name]["status"] == "failed"
        assert "injected" in cells[name]["reason"]


def test_unsupported_flash_never_falls_back_to_another_job():
    with pytest.raises(NotImplementedError, match="pre-worker"):
        life.rollback({}, {}, None)


def test_freeze_refuses_swapped_rollback_before_submission(tmp_path, monkeypatch):
    builds = []

    def read_build(_dir, identity):
        builds.append(identity["firmware_sha256"])
        if len(builds) == 2:
            raise ValueError("frozen SHA-256 mismatch")
        return b"{}", b"rates"

    monkeypatch.setattr(runner.collector, "read_frozen_build", read_build)
    output = tmp_path / "job"
    with pytest.raises(ValueError, match="SHA-256"):
        runner.freeze(output, "host-stall", tmp_path, "offline")
    assert builds == [q.hex_digest(CANDIDATE, p) for p in ("rates", "serial")]
    assert not output.exists()


@pytest.fixture
def offline_bundle(offline_candidate, monkeypatch):
    files = runner.frozen_files()
    files["experiments/composite-usb-candidate.json"] = offline_candidate.read_bytes()
    monkeypatch.setattr(runner, "frozen_files", lambda: files.copy())


@pytest.mark.usefixtures("offline_bundle")
def test_worker_imports_and_grades_from_the_frozen_bundle_only(tmp_path):
    for path, data in runner.frozen_files().items():
        target = tmp_path / path
        target.parent.mkdir(exist_ok=True, parents=True)
        target.write_bytes(data)
    script = """
import json, sys
from pathlib import Path
from firmware.tools import composite_usb_owned_job as worker
from unittest.mock import patch

q = worker.q
candidate = q.evidence.load_json_object(q.CANDIDATE)
inputs = q.probe_inputs(candidate)
for profile in ("rates", "serial"):
    path = Path(profile, "firmware.ino.hex")
    path.parent.mkdir()
    path.write_text(profile)
    inputs[profile + "_hex_sha256"] = q.evidence.sha256_file(path)
job = {"id": "bundle-fixture", "gate": "cdc-coexistence", "inputs": inputs,
       "serial": candidate["hardware_serial"], "rates_build_id": candidate["firmware"]["rates"]["build_id"],
       "candidate_sha256": q.evidence.sha256_file(q.CANDIDATE)}
assert worker.inputs(job) == inputs
assert q.collector_fingerprint() == sys.argv[1]
observations = Path("observations"); observations.mkdir()
# Absence must produce usable receipts even when the rig has no USB module or board.
with patch.object(worker, "wait_for_board", side_effect=TimeoutError("no board")):
    assert worker.run_owned(job, observations) == 2
for directory in observations.iterdir():
    req, raw, provenance = q.load_run(directory)
    assert req["evidence_kind"] == "physical" and not raw["errors"]
    assert all(q.evidence.load_json_object(q.artifact(directory, ref))["exit_code"] == 2
               for ref in raw["checks"].values())
"""
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(map(str, (tmp_path, tmp_path / "daq_api/src"))),
    }
    subprocess.run(
        [sys.executable, "-c", script, q.collector_fingerprint()],
        cwd=tmp_path,
        env=env,
        check=True,
    )


def test_resource_evidence_distinguishes_missing_and_measured_failures():
    assert all(status == 2 for status, _ in worker.resource_checks({}, {}).values())
    health = {
        "reset_cause": 0,
        "stack_available": True,
        "stack_min_free_bytes": 400,
        "watchdog_enabled": False,
        "watchdog_timeout_ms": 0,
    }
    req = {"controls": {"native": {"max_buffered_blocks": 64}}}
    raw = {
        "health_samples": [health] * 3,
        "begin": {"rss_bytes": 2000},
        "end": {"rss_bytes": 2000 + worker.soak.MAX_RSS_GROWTH_BYTES + 1},
        "final_reader": {"block_queue_high_water": 65},
        "final_status": {"packet_ready_high_water": 1, "packet_transmit_high_water": 1},
    }
    checks = worker.resource_checks(req, raw)
    assert {s: code for s, (code, _) in checks.items()} == {
        "reset-reason": 2,
        "watchdog": 0,
        "stack-headroom": 0,
        "heap-headroom": 2,
        "memory-stability": 1,
        "queue-bounds": 1,
    }


@pytest.mark.usefixtures("offline_bundle")
@pytest.mark.parametrize(
    ("job_key", "worker_limit", "follow_limit"),
    [("repeat-lifecycle", 185, 275), ("gpio8-digital-only-1000000-r1", 725, 815)],
)
def test_prepared_job_deadlines_and_frozen_resume(
    tmp_path, monkeypatch, job_key, worker_limit, follow_limit
):
    directory = tmp_path / "retained"
    firmware = b"frozen"
    monkeypatch.setattr(
        runner.collector,
        "read_frozen_build",
        lambda *_: (b'{"usb_profile":{"platform":{"patches":{}}}}', firmware),
    )
    runner.freeze(directory, job_key, tmp_path, "offline")
    runner.rig.save_record(directory / "start.json", {"test_id": "accepted"})
    program = directory / "rig-program.py"

    def worker_command(argv, *, cwd, env, timeout):
        assert argv[-1] == "firmware.tools.composite_usb_owned_job"
        assert q.evidence.load_json_object(
            cwd / "job.json"
        ) == q.evidence.load_json_object(directory / "job.json")
        assert timeout == worker_limit
        return SimpleNamespace(returncode=0)

    with monkeypatch.context() as wrapper, pytest.raises(SystemExit) as stopped:
        launch = Mock(side_effect=worker_command)
        wrapper.setattr(subprocess, "run", launch)
        runpy.run_path(str(program), run_name="__main__")
    launch.assert_called_once()
    assert stopped.value.code == 0
    monkeypatch.setenv("FW_RIG_AUTH", "fixture")
    calls = []

    def retained(service, auth, binary, source, evidence_dir, timeout):
        calls.append((binary, source, evidence_dir, timeout))
        return {
            "results": {
                "test_id": "accepted",
                "completed": True,
                "program_success": False,
                "message": "worker did not start",
                "exit_code": -1,
            }
        }

    monkeypatch.setattr(runner.rig, "submit_program", retained)
    args = ["--resume", "--service", "offline", "--evidence-dir", str(directory)]
    assert runner.main(args) == 1
    assert calls == [(firmware, program.read_text(), directory, follow_limit)]
    for path, replacement in (
        (program, b"changed"),
        (directory / "firmware.ino.hex", b"changed"),
        (directory / "job.json", b'{"id":"different"}'),
    ):
        original = path.read_bytes()
        path.write_bytes(replacement)
        with pytest.raises(ValueError, match="retained"):
            runner.main(args)
        path.write_bytes(original)
    assert len(calls) == 1


def test_rollback_uses_frozen_hex_and_verifies_same_serial(tmp_path, monkeypatch):
    from contextlib import nullcontext

    monkeypatch.chdir(tmp_path)
    serial = Info.hardware_serial
    image = Path("serial/firmware.ino.hex")
    image.parent.mkdir()
    image.write_bytes(b"fixture hex")
    wire = next(
        c["v3_settings_hex"]
        for c in q.make_plan()["cells"].values()
        if c["streams"] == "digital-only"
    )
    job = {
        "serial": serial,
        "serial_build_id": "rollback",
        "inputs": {"serial_hex_sha256": q.evidence.sha256_file(image)},
        "rollback_settings_hex": wire,
    }
    events = []

    def flash(target, source):
        events.append(("flash", target, source.read_bytes()))

    def reacquire(target, build, composite, _deadline):
        events.append(("enumerate", target, build, composite))
        return SimpleNamespace(candidate="observed-port")

    def open_daq(port, expected_identity):
        events.append(
            (
                "open",
                port,
                expected_identity.hardware_serial,
                expected_identity.build_id,
            )
        )
        return nullcontext(SimpleNamespace(device_info=Info(build_id="rollback")))

    def acquire(_daq, settings, _log):
        events.append(("acquire", settings.to_bytes().hex()))

    monkeypatch.setattr(life, "wait_for_board", reacquire)
    monkeypatch.setattr(life.ThingDAQ, "open", open_daq)
    monkeypatch.setattr(life, "short_cycle", acquire)
    log = {}
    life.rollback(job, log, flash)
    assert events == [
        ("flash", serial, b"fixture hex"),
        ("enumerate", serial, "rollback", False),
        ("open", "observed-port", int(serial), "rollback"),
        ("acquire", wire),
    ]
    assert log["rollback_board"]["build_id"] == "rollback"
    image.write_bytes(b"swapped")
    with pytest.raises(ValueError, match="HEX hash mismatch"):
        life.rollback(job, log, flash)
    assert len(events) == 4
