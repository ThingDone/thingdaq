"""Worker discovery and retained admission through the public preflight command."""

import json
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import asdict
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
import requests
from test_rig_http_retry import Clock, reply

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
runner = import_module("run_composite_preflight")
worker = import_module("rig_composite_preflight")


@pytest.fixture
def clock(monkeypatch):
    fake = Clock()
    # Subprocess wait/poll sleeps must not advance the simulated rig retry budget.
    rig_time = NS(monotonic=lambda: fake.now, sleep=fake.sleep, time=worker.time.time)
    monkeypatch.setattr(worker, "time", rig_time)
    monkeypatch.setattr(runner.rig, "time", rig_time)
    return fake


def port(path, pid=worker.usb.PID, serial="12345"):
    return worker.discovery.SerialPortCandidate(path, worker.usb.VID, pid, serial)


def board(candidate):
    return NS(
        port=candidate.port,
        candidate=candidate,
        hardware_serial=12345,
        info=NS(build_id="build", protocol_version=3, simulated=False),
    )


def test_changed_pid_and_cdc_path_then_delayed_vendor(monkeypatch, clock):
    stale = port("COM2", worker.discovery.TEENSY_USB_SERIAL_PID)
    other, current = port("COM3", serial="54321"), port("COM17")
    scans = iter(
        [
            [NS(device=p.port, **asdict(p)) for p in ports]
            for ports in ([stale], [other], [other, current])
        ]
    )
    monkeypatch.setattr(worker.platform, "system", lambda: "Windows")
    monkeypatch.setattr(
        worker.discovery, "_default_port_enumerator", lambda: next(scans)
    )
    opened = []
    monkeypatch.setattr(
        worker.discovery,
        "probe_candidate",
        lambda p, **_: opened.append(p.port) or board(p),
    )

    @contextmanager
    def vendor(*, hardware_serial):
        assert hardware_serial == "12345"
        if clock.now == 1:
            raise worker.discovery.DeviceNotFoundError("still re-enumerating")
        yield NS(device=NS(locator="1-3", speed="high", packet_bytes=512))
        opened.append("released")

    monkeypatch.setattr(worker, "open_vendor_session", vendor)
    row = worker.preflight("composite", "12345", "build", 5)
    assert (row["result"], row["cdc_port"], row["negotiated_mbps"]) == (
        "PASS",
        "COM17",
        480,
    )
    assert row["vendor_claim_released"] and opened == ["COM17", "released"]
    assert clock.sleeps == [0.5] * 3


@pytest.mark.parametrize(
    "error",
    [
        worker.UsbAccessError,
        worker.UsbBindingUnavailable,
        worker.UsbLibraryUnavailable,
        worker.discovery.DeviceNotFoundError,
    ],
)
def test_missing_vendor_capability_preserves_cdc_evidence(monkeypatch, clock, error):
    monkeypatch.setattr(worker.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        worker, "wait_for_board", lambda *a: board(port("/dev/ttyACM9"))
    )
    usb_node = {"read_write": False, "cdc_driver": "cdc_acm", "descriptors_hex": "1201"}

    def linux_node(candidate, *, binding):
        assert binding and candidate.port == "/dev/ttyACM9"
        return usb_node

    monkeypatch.setattr(worker, "linux_usb_node", linux_node)

    def denied(**_):
        raise error("unavailable")

    monkeypatch.setattr(worker, "open_vendor_session", denied)
    row = worker.preflight("composite", "12345", "build", 2)
    assert row["result"] == "UNVERIFIED" and row["cdc_port"] == "/dev/ttyACM9"
    assert "reason" in row and "vendor_claim_released" not in row
    assert row["linux_usb"] == usb_node
    assert clock.now <= 2


def test_missing_sysfs_descriptors_preserves_basic_usb_observation(monkeypatch):
    candidate = port("/dev/ttyACM9")
    monkeypatch.setattr(worker.platform, "system", lambda: "Linux")
    monkeypatch.setattr(worker, "wait_for_board", lambda *a: board(candidate))

    def linux_node(port, *, binding=False):
        assert port == candidate
        if binding:
            raise FileNotFoundError("descriptors")
        return {"read_write": False, "negotiated_mbps": 480}

    def unavailable(*args):
        raise worker.UsbBindingUnavailable("missing binding")

    monkeypatch.setattr(worker, "linux_usb_node", linux_node)
    monkeypatch.setattr(worker, "wait_for_vendor", unavailable)
    row = worker.preflight("composite", "12345", "build", 1)
    assert row["result"] == "UNVERIFIED"
    assert row["linux_usb"] == {
        "read_write": False,
        "negotiated_mbps": 480,
        "binding_error": "descriptors",
    }


@pytest.mark.parametrize(
    ("speed", "packet", "linux_usb", "outcome"),
    [
        (None, 512, {}, "UNVERIFIED"),
        (None, 64, {"negotiated_mbps": 12, "read_write": True}, "PASS"),
        ("high", 512, {"negotiated_mbps": 12}, "FAIL"),
        ("high", 512, {"negotiated_mbps": 480, "read_write": False}, "UNVERIFIED"),
    ],
)
def test_linux_speed_and_raw_access(monkeypatch, speed, packet, linux_usb, outcome):
    monkeypatch.setattr(worker.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        worker, "wait_for_board", lambda *a: board(port("/dev/ttyACM9"))
    )
    monkeypatch.setattr(worker, "linux_usb_node", lambda *a, **kw: linux_usb)
    monkeypatch.setattr(
        worker,
        "wait_for_vendor",
        lambda *a: NS(speed=speed, packet_bytes=packet, locator="1-2.3"),
    )
    row = worker.preflight("composite", "12345", "build", 1)
    assert row["result"] == outcome and row["vendor_claim_released"]


def test_build_mismatch_never_claims_the_vendor_interface(monkeypatch):
    candidate = port("COM7")
    monkeypatch.setattr(
        worker.discovery, "enumerate_candidates", lambda **_: [candidate]
    )
    monkeypatch.setattr(worker.discovery, "probe_candidate", lambda p, **_: board(p))
    monkeypatch.setattr(
        worker, "open_vendor_session", lambda **_: pytest.fail("claimed wrong build")
    )
    assert worker.preflight("composite", "12345", "wrong-build", 1)["result"] == "FAIL"


def test_rollback_uses_only_serial_pair_and_info(monkeypatch):
    serial_port = port("COM5", worker.discovery.TEENSY_USB_SERIAL_PID)
    # Even if Composite moves to another vendor, rollback stays on stock Serial.
    monkeypatch.setattr(worker.usb, "VID", 0x1234)

    def scan(*, composite_cdc):
        assert not composite_cdc
        return [serial_port]

    monkeypatch.setattr(worker.platform, "system", lambda: "Windows")
    monkeypatch.setattr(worker.discovery, "enumerate_candidates", scan)
    monkeypatch.setattr(worker.discovery, "probe_candidate", lambda p, **_: board(p))
    monkeypatch.setattr(
        worker, "open_vendor_session", lambda **_: pytest.fail("opened vendor")
    )
    row = worker.preflight("serial", "12345", "build", 2)
    assert row["result"] == "PASS" and (row["vid"], row["pid"]) == (0x16C0, 0x0483)


def test_linux_node_uses_current_board_and_worker_namespace(tmp_path):
    controller = tmp_path / "0000:00:14.0"
    parent = controller / "usb1" / "1-2" / "1-2.3"
    interface = parent / "1-2.3:1.0"
    interface.mkdir(parents=True)
    for key, value in {
        "idVendor": "16c0",
        "idProduct": "04f2",
        "serial": "12345",
        "busnum": "1",
        "devnum": "37",
        "speed": "480",
    }.items():
        (parent / key).write_text(value)
    tty = tmp_path / "tty" / "ttyACM8"
    tty.mkdir(parents=True)
    (tty / "device").symlink_to(interface)
    candidate = port("/dev/ttyACM8")
    bus = tmp_path / "dev/bus/usb"
    info = worker.linux_usb_node(candidate, tty.parent, bus)
    assert info["controller"] == controller.name and info["port_path"] == parent.name
    assert (info["read_write"], info["negotiated_mbps"]) == (False, 480)
    assert info["node"] == str(bus / "001/037") and "error" in info
    (parent / "serial").write_text("54321")
    with pytest.raises(ValueError, match="identity changed"):
        worker.linux_usb_node(candidate, tty.parent, bus)


def test_cli_reconciles_then_resumes_frozen_inputs(monkeypatch, tmp_path, clock):
    plan = runner.make_plan()
    builds = tmp_path / "builds"
    for profile, identity in plan["matched_builds"].items():
        d = builds / profile
        d.mkdir(parents=True)
        (d / "firmware.ino.hex").write_text(profile)
        (d / "build-manifest.json").write_text("{}")
        identity.update(
            firmware_sha256=runner.rig.digest(profile.encode()),
            manifest_sha256=runner.rig.digest(b"{}"),
        )
    monkeypatch.setattr(runner, "make_plan", lambda: plan)
    monkeypatch.setattr(
        runner.build,
        "git_source_state",
        lambda _: {"git_commit": "a" * 40, "firmware_inputs_clean": True},
    )
    monkeypatch.setenv("FW_RIG_AUTH", "dummy-secret")
    directory = tmp_path / "evidence"
    common = ["--service", "http://rig", "--evidence-dir", str(directory)]
    job = "ab110000-1111-2222-3333-444444444444"
    health = {
        "status": "healthy",
        "checks": {
            "coordinator_mode": "normal",
            "worker_thread_alive": True,
            "docker_reachable": True,
            "hub_reachable": True,
        },
    }
    monkeypatch.setattr(requests, "get", lambda *a, **k: reply(body=health))
    calls = []
    worker_outputs = []

    def post(url, **kwargs):
        fields = kwargs["json"]
        endpoint = url.rsplit("/", 1)[1]
        calls.append(endpoint)
        if endpoint == "start":
            retained = directory / "rig-program.py"
            assert fields["python"] == retained.read_text()
            # Run the fresh worker bundle in isolation on an unsupported OS stub.
            # This exercises its real imports, evidence schema and exit code.
            worker_outputs.append(
                subprocess.run(
                    [
                        sys.executable,
                        "-I",
                        "-c",
                        "import platform, runpy, sys; platform.system=lambda: 'test-host'; runpy.run_path(sys.argv[1])",
                        str(retained),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
            )
            assert worker_outputs[0].returncode == 2, worker_outputs[0].stderr
            assert (directory / "serial/firmware.ino.hex").read_text() == "serial"
            assert fields["agent_name"] in (directory / "submission.json").read_text()
            assert all(
                "dummy-secret" not in (directory / name).read_text()
                for name in ("submission.json", "provenance.json", "rig-program.py")
            )
            return reply(599)
        assert fields["test_id"] == job
        if endpoint == "status":
            return reply(body={"status": "queued" if clock.now < 200 else "success"})
        return reply(
            body={
                "results": {
                    "completed": True,
                    "program_success": True,
                    "test_id": job,
                    "exit_code": 2,
                    "stdout": worker_outputs[0].stdout,
                }
            }
        )

    monkeypatch.setattr(requests, "post", post)
    reads = []

    def reconcile(*_):
        reads.append(clock.now)
        if len(reads) == 1:
            raise OSError("journal unreadable")
        return {"test_id": job}

    monkeypatch.setattr(runner.rig, "recover_submission", reconcile)
    assert (
        runner.main(
            common
            + [
                "--hardware-serial",
                "12345",
                "--profile",
                "composite",
                "--firmware-directory",
                str(builds),
            ]
        )
        == 2
    )
    assert calls.count("start") == 1 and reads == [30, 60]
    assert clock.now > runner.PLANNED_SECONDS + 90
    # The original build tree can disappear without triggering a new admission.
    builds.rename(tmp_path / "moved")
    calls.clear()
    assert runner.main(common + ["--resume"]) == 2
    assert calls == ["status", "results"]
    summary = json.loads((directory / "summary.json").read_bytes())
    assert (summary["outcome"], summary["test_id"]) == ("UNVERIFIED", job)
    (directory / "firmware.ino.hex").write_text("changed")
    calls.clear()
    with pytest.raises(ValueError, match="frozen SHA-256 mismatch"):
        runner.main(common + ["--resume"])
    assert not calls


def test_concurrent_resume_cannot_enter_admission(tmp_path):
    with runner.job_lock(tmp_path), pytest.raises(OSError), runner.job_lock(tmp_path):
        pytest.fail("second client entered admission")
    with runner.job_lock(tmp_path):
        pass
