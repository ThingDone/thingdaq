"""Native benchmark contracts without opening a device or contacting the rig."""

import importlib.util
import itertools
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
import requests

from firmware.tests.test_rig_http_retry import journal_reply, reply

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "firmware/tools"))
import run_native_usb_benchmark as runner


@pytest.fixture
def worker(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT))
    native = ModuleType("firmware.tools.composite_usb_native_window")
    native.capture_native = lambda req, raw: raw.update(captured=req)
    native.legacy_observation = lambda daq, kind, raw: None
    monkeypatch.setitem(sys.modules, native.__name__, native)
    spec = importlib.util.spec_from_file_location(
        "native_benchmark_worker", ROOT / "firmware/tests/rig_native_usb_benchmark.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_matrix_uses_real_device_for_both_firmware_sources(worker):
    from thingdone_daq.models_v3 import V3Settings

    request = {
        "hardware_serial": "20428100",
        "build_id": "test",
        "transport": "usb",
        "in_transfers": 4,
        "transfer_bytes": 16384,
        "warmup": 5,
        "duration": 60,
    }
    settings = set()
    for source, width, mode, codecs in itertools.product(
        ("synthetic", "hardware"), (8, 16), ("gpio", "combined"), ("raw", "compressed")
    ):
        raw = worker.measure(
            request,
            {"source": source, "width": width, "streams": mode, "codecs": codecs},
        )
        req = raw["captured"]
        assert req["simulate"] is False
        wire = req["case"]["v3_settings_hex"]
        parsed = V3Settings.from_bytes(bytes.fromhex(wire))
        assert int(parsed.source) == (source == "synthetic")
        assert parsed.gpio_width_bits == width
        settings.add(wire)
    assert len(settings) == 16


@pytest.mark.parametrize("seconds", [10, 60, 600])
def test_only_ten_minute_campaign_requests_endurance(worker, seconds):
    from firmware.tools.native_transitions import transition_cell

    request = {
        "hardware_serial": "20428100",
        "build_id": "test",
        "transport": "usb",
        "in_transfers": 4,
        "transfer_bytes": 16384,
        "warmup": 5,
        "duration": seconds,
    }
    cell = transition_cell("gpio8")
    assert "qualification_role" not in worker.capture_request(request, cell)
    request["campaign"] = {"mode": "rle"}
    req = worker.capture_request(request, cell)
    assert req.get("qualification_role") == ("endurance" if seconds == 600 else None)


@pytest.mark.parametrize("explicit_rate", [False, True])
def test_metric_window_excludes_warmup(worker, monkeypatch, explicit_rate):
    def capture(req, raw):
        raw.update(
            begin={
                "time_ns": 5_000_000_000,
                "cpu_ns": 1_000_000_000,
                "wire_bytes": 1000,
                "decoded_bytes": 500,
                "streams": {"gpio": {"items": 500}},
                "rss_bytes": 100,
            },
            end={
                "time_ns": 15_000_000_000,
                "cpu_ns": 3_000_000_000,
                "wire_bytes": 20_001_000,
                "decoded_bytes": 10_000_500,
                "streams": {"gpio": {"items": 9_000_500}},
                "rss_bytes": 120,
            },
        )

    monkeypatch.setattr(worker, "capture_native", capture)
    request = {
        "hardware_serial": "20428100",
        "build_id": "test",
        "transport": "serial",
        "in_transfers": 4,
        "transfer_bytes": 16384,
        "warmup": 5,
        "duration": 10,
    }
    case = {"source": "hardware", "width": 8, "streams": "gpio", "codecs": "raw"}
    expected = {}
    if explicit_rate:
        case.update(rate_profile=4, gpio_rate_hz=1_000_000)
        expected["gpio_samples_per_second"] = 900_000
    raw = worker.measure(request, case)
    assert ("sweep" in raw["request"]["case"]) == explicit_rate
    assert bool(raw["errors"]) == explicit_rate
    assert raw["metrics"] == {
        **expected,
        "measured_seconds": 10,
        "wire_MB_s": 2,
        "decoded_MB_s": 1,
        "host_cpu_percent_one_core": 20,
        "rss_growth_bytes": 20,
    }


@pytest.mark.parametrize("during_stop", [False, True])
def test_failed_window_retains_reader_cause(worker, monkeypatch, during_stop):
    from thingdone_daq.reader import DeviceDisconnectedError

    def disconnect(req, raw):
        if during_stop:
            # Both snapshots can be valid even though STOP never replied.
            point = {
                "time_ns": 0,
                "wire_bytes": 0,
                "decoded_bytes": 0,
                "cpu_ns": 0,
                "rss_bytes": 0,
            }
            raw.update(
                begin=point,
                end=dict(point, time_ns=60 * 10**9, wire_bytes=64, decoded_bytes=32),
            )
        raise DeviceDisconnectedError(
            "device transport disconnected", OSError("link lost")
        )

    monkeypatch.setattr(worker, "capture_native", disconnect)
    raw = worker.measure(
        {
            "hardware_serial": "20428100",
            "build_id": "test",
            "transport": "usb",
            "in_transfers": 4,
            "transfer_bytes": 16384,
            "warmup": 5,
            "duration": 60,
        },
        {
            "source": "synthetic",
            "width": 16,
            "streams": "gpio",
            "codecs": "raw",
            "capacity": True,
        },
    )
    assert raw["errors"] == ["DeviceDisconnectedError: device transport disconnected"]
    assert raw["reader_cause"] == "OSError: link lost"
    assert ("end" in raw) == during_stop
    assert "metrics" not in raw


def test_resume_rejects_modified_request_before_network(tmp_path, monkeypatch):
    request = {"cases": [{}]}
    runner.save(tmp_path / "request.json", request)
    (tmp_path / "firmware.ino.hex").write_bytes(b"firmware")
    (tmp_path / "rig-program.py").write_bytes(b"worker")
    runner.save(
        tmp_path / "provenance.json",
        {
            "service": "offline",
            "firmware_sha256": runner.rig.digest(b"firmware"),
            "program_sha256": runner.rig.digest(b"worker"),
            "request_sha256": "wrong",
        },
    )
    monkeypatch.setattr(
        runner.rig, "submit_program", lambda *a: pytest.fail("network accessed")
    )
    with pytest.raises(ValueError, match="inputs changed"):
        runner.follow(tmp_path, "offline")


def test_pressure_uses_physical_synthetic_gpio_and_keeps_recovery_checks(worker):
    request = {
        "hardware_serial": "20428100",
        "build_id": "test",
        "transport": "usb",
        "in_transfers": 4,
        "transfer_bytes": 16384,
        "warmup": 1,
        "duration": 10,
    }
    raw = worker.measure(
        request,
        {
            "source": "synthetic",
            "width": 16,
            "streams": "gpio",
            "codecs": "raw",
            "pressure": True,
        },
    )
    req = raw["captured"]
    assert not req["simulate"] and req["owned_recovery"]
    assert req["case"]["workload"] == "read-pause"
    assert req["case"]["required_mbps"] == 480


def test_capacity_uses_existing_prbs_and_generator_cycle_validator(worker):
    request = {
        "hardware_serial": "20428100",
        "build_id": "capacity",
        "transport": "usb",
        "in_transfers": 4,
        "transfer_bytes": 16384,
        "warmup": 5,
        "duration": 60,
    }
    raw = worker.measure(
        request,
        {
            "source": "synthetic",
            "width": 16,
            "streams": "gpio",
            "codecs": "raw",
            "capacity": True,
        },
    )
    assert raw["captured"]["case"]["workload"] == "capacity"
    assert not raw["captured"]["simulate"]


def test_frozen_bundle_is_repeatable_and_contains_binding_and_worker(
    tmp_path, monkeypatch
):
    source = tmp_path / "experiment"
    sdk = source / "daq_api/src/thingdone_daq"
    sdk.mkdir(parents=True)
    (sdk / "__init__.py").write_text("# SDK fixture\n")
    monkeypatch.setattr(
        runner, "usb_binding_files", lambda: {"usb1/__init__.py": b"# binding"}
    )
    first = runner.bundle_files(source)
    assert first == runner.bundle_files(source)
    assert first["usb1/__init__.py"] == b"# binding"
    assert b"capture_native" in first["firmware/tests/rig_native_usb_benchmark.py"]
    assert first["daq_api/src/thingdone_daq/__init__.py"] == b"# SDK fixture\n"


def test_usb_bundle_excludes_bytecode_and_native_host_libraries(monkeypatch):
    import rig_usb_dependencies as deps

    files = [
        "usb1/__init__.py",
        "usb1/__pycache__/x.pyc",
        "usb1/libusb.so",
        "libusb1-3.4.0.dist-info/licenses/COPYING",
    ]
    monkeypatch.setattr(
        deps,
        "distribution",
        lambda _: SimpleNamespace(
            files=files,
            locate_file=lambda p: SimpleNamespace(read_bytes=lambda: p.encode()),
        ),
    )
    assert set(deps.usb_binding_files()) == {files[0], files[3]}


@pytest.fixture
def prepared(tmp_path, monkeypatch):
    import json

    build = tmp_path / "build"
    build.mkdir()
    image = b":00000001FF\n"
    (build / "firmware.ino.hex").write_bytes(image)
    manifest = {
        "artifacts": [
            {
                "path": "firmware.ino.hex",
                "size_bytes": len(image),
                "sha256": runner.rig.digest(image),
            }
        ],
        "source": {"firmware_inputs_clean": True, "build_id": "serial-test"},
        "usb_profile": {"name": "serial"},
    }
    path = build / "build-manifest.json"
    path.write_text(json.dumps(manifest))
    monkeypatch.setattr(runner, "bundle_files", lambda _: {"code.py": b"pass"})
    monkeypatch.setattr(
        requests, "get", lambda *a, **k: reply(body={"job_limits": {"cpus_max": 2.5}})
    )
    args = SimpleNamespace(
        build_manifest=path,
        serial_manifest=path,
        transport="serial",
        gpio_rate_hz=1_000_000,
        capacity=False,
        pressure=False,
        width="both",
        streams="both",
        source="synthetic",
        codecs="both",
        duration=60,
        warmup=5,
        hardware_serial="20428100",
        repetition=1,
        in_transfers=4,
        transfer_bytes=16384,
        experiment=tmp_path,
        output=tmp_path / "prepared",
        service="offline",
    )
    runner.prepare(args)
    return args


def test_prepared_folder_freezes_rollback_resources_and_request(prepared):
    import json
    import zipfile

    directory = prepared.output
    request = json.loads((directory / "request.json").read_text())
    provenance = json.loads((directory / "provenance.json").read_text())
    assert request["cpus"] == 2.5 and request["usb"] is True
    assert provenance["planned_program_seconds"] == 809
    assert provenance["folder_sha256"] == runner.rig.digest(
        (directory / "folder.zip").read_bytes()
    )
    with zipfile.ZipFile(directory / "folder.zip") as archive:
        assert json.loads(archive.read("request.json")) == request
        assert (
            runner.rig.digest(archive.read("request.json"))
            == provenance["request_sha256"]
        )
        for name, expected in request["bundle_sha256"].items():
            assert runner.rig.digest(archive.read(name)) == expected
        assert "serial/firmware.ino.hex" in archive.namelist()
        assert not (runner.RESERVED & set(archive.namelist()))
    program = (directory / "rig-program.py").read_text()
    assert "cwd='/storage'" in program and "TemporaryDirectory" not in program


def test_modified_folder_cannot_reach_network(prepared, monkeypatch):
    (prepared.output / "folder.zip").write_bytes(b"tampered")
    monkeypatch.setattr(
        runner.rig,
        "submit_program",
        lambda *a, **k: pytest.fail("submitted altered folder"),
    )
    with pytest.raises(ValueError, match="inputs changed: folder"):
        runner.follow(prepared.output, "offline")


@pytest.mark.parametrize(
    "name",
    [
        "rig_job.py",
        "rig_board.json",
        "child.py",
        "../escape",
        "/absolute",
        "program.hex/subfile",
    ],
)
def test_payload_rejects_reserved_or_escaping_names(name):
    with pytest.raises(ValueError):
        runner.check_payload_name(name)


@pytest.mark.parametrize("failed", [False, True])
def test_worker_rolls_back_after_failed_or_successful_windows(
    worker, tmp_path, monkeypatch, failed
):
    import json
    from contextlib import nullcontext

    monkeypatch.chdir(tmp_path)
    (tmp_path / "request.json").write_text(
        json.dumps({"bundle_sha256": {}, "hardware_serial": "123"})
    )
    events = []
    monkeypatch.setattr(worker, "discovery_scope", lambda serial: nullcontext())

    def measure(*a):
        events.append("measure-closed")
        return failed

    monkeypatch.setattr(worker, "measure_cases", measure)
    monkeypatch.setattr(
        worker,
        "restore_serial",
        lambda req: events.append("flash") or {"result": "PASS"},
    )
    assert worker.main() == int(failed)
    assert events == ["measure-closed", "flash"]
    monkeypatch.setattr(
        worker,
        "restore_serial",
        lambda req: (_ for _ in ()).throw(RuntimeError("flash failed")),
    )
    assert worker.main() == 1


def reseal(prepared):
    import json

    old = prepared.output
    provenance = json.loads((old / "provenance.json").read_text())
    schedule = old.parent / "schedule.json"
    runner.save(
        schedule,
        {
            "kind": "native-usb-campaign",
            "measured_repetitions": 3,
            "schedule": [
                {"id": "serial-synthetic-r1", "directory": str(old), **provenance}
            ],
        },
    )
    prepared.reseal_schedule = schedule
    prepared.output = old.parent / "resealed"
    runner.reseal_schedule(prepared)
    return json.loads((prepared.output / "schedule.json").read_text())


@pytest.mark.parametrize("transitions", [False, True])
def test_reseal_preserves_cases_images_and_originals(
    prepared, monkeypatch, transitions
):
    import json
    import zipfile

    if transitions:
        prepared.output = prepared.output.with_name("transitions")
        prepared.transitions = True
        prepared.source = "hardware"
        prepared.codecs = "raw"
        runner.prepare(prepared)
    old = prepared.output
    before = {p.name: p.read_bytes() for p in old.iterdir()}
    provenance = json.loads(before["provenance.json"])
    limits = []
    monkeypatch.setattr(
        runner,
        "cpu_limit",
        lambda service: limits.append(service) or (3, {"job_limits": {"cpus_max": 3}}),
    )
    new = reseal(prepared)
    assert limits == ["offline"]
    assert new["submission_status"] == "NOT_SUBMITTED"
    assert new["cpus"] == 3 and new["usb"] is True
    assert {p.name: p.read_bytes() for p in old.iterdir()} == before
    row = new["schedule"][0]
    assert row["firmware_sha256"] == provenance["firmware_sha256"]
    assert row["request_sha256"] != provenance["request_sha256"]
    directory = Path(row["directory"])
    request = json.loads((directory / "request.json").read_text())
    assert request["cases"] == json.loads(before["request.json"])["cases"]
    submission = request["submission"]
    assert runner.rig.submission_identity(submission) == submission
    with zipfile.ZipFile(directory / "folder.zip") as archive:
        encoded = archive.read("request.json")
    assert json.loads(encoded) == request
    assert runner.rig.digest(encoded) == row["request_sha256"]


@pytest.mark.parametrize("scenario", ["changed-tag", "accepted", "empty-journal"])
def test_resealed_resume_after_interrupted_start(prepared, monkeypatch, scenario):
    import json

    directory = Path(reseal(prepared)["schedule"][0]["directory"])
    args = ["--service", prepared.service, "--output", str(directory)]
    accepted = "cafe0000-1111-2222-3333-444444444444"
    starts, events, messages = [], [], []

    def post(url, **kwargs):
        endpoint = url.rsplit("/", 1)[1]
        events.append(endpoint)
        fields = kwargs["json"]
        if endpoint == "start":
            starts.append(fields["agent_name"])
            if len(starts) == 1:
                if scenario != "empty-journal":
                    messages.append(
                        f"Starting new test {accepted} for board teensy (agent {starts[0]})"
                    )
                raise requests.ConnectionError("lost start response")
            assert scenario == "empty-journal", f"duplicate /start: {starts}"
            return reply(body={"test_id": "retry"})
        assert fields["test_id"] == (accepted if scenario == "accepted" else "retry")
        if endpoint == "results":
            return reply(body=benchmark_result(directory))
        return reply(body={"status": "success"})

    def journal(command, **kwargs):
        events.append("journal")
        return journal_reply(messages if starts[0] in command[-1] else [])

    monkeypatch.setenv("FW_RIG_AUTH", "fake")
    monkeypatch.setattr(runner.rig, "service_preflight", lambda _: {})
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(runner.rig.subprocess, "run", journal)
    with pytest.raises(requests.ConnectionError, match="lost start response"):
        runner.main([*args, "--submit-prepared"])
    assert not (directory / "start.json").exists()
    path = directory / "submission.json"
    receipt = json.loads(path.read_text())
    tag = receipt["agent_name"]
    assert starts == [tag]
    if scenario == "changed-tag":
        receipt["agent_name"] = tag[:-1] + ("0" if tag[-1] != "0" else "1")
        runner.save(path, receipt)
        with pytest.raises(runner.rig.InvalidSubmission, match="differs from sealed"):
            runner.main([*args, "--resume"])
        assert events == ["start"]
        return

    assert runner.main([*args, "--resume"]) == 0
    if scenario == "accepted":
        assert events == ["start", "journal", "status", "results"]
    else:
        assert events == ["start", "journal", "start", "status", "results"]
        assert starts == [tag, tag]


def benchmark_result(directory, fault=None):
    import json

    request = json.loads((directory / "request.json").read_text())
    provenance = json.loads((directory / "provenance.json").read_text())
    rows = [
        {"result": "PASS", "case": case, "request_sha256": provenance["request_sha256"]}
        for case in request["cases"]
    ]
    stdout = "\n".join("EVIDENCE " + json.dumps(row) for row in rows)
    if fault != "missing_rollback":
        stdout += "\nROLLBACK " + json.dumps(
            {
                "result": "PASS",
                "hex_sha256": request["serial_hex_sha256"],
                "build_id": request["serial_build_id"],
            }
        )
    resources = {
        "cpus": 1 if fault == "quota" else 2.5,
        "cpus_requested": 2.5,
        "cpu_throttled_periods": int(fault == "throttled"),
        "memory_peak_bytes": 56000000,
    }

    return {
        "results": {
            "completed": True,
            "program_success": True,
            "exit_code": 0,
            "stdout": stdout,
            "resources": resources,
            "usb": {"requested": True},
            "in_job_flashes": [{"ok": True}],
        }
    }


@pytest.mark.parametrize("fault", [None, "quota", "missing_rollback", "throttled"])
def test_result_retains_rig_resources_and_grades_cleanup(prepared, monkeypatch, fault):
    import json

    directory = prepared.output
    result = benchmark_result(directory, fault)

    def submit(*args, **kwargs):
        assert kwargs["folder"] == (directory / "folder.zip").read_bytes()
        assert kwargs["usb"] is True and kwargs["cpus"] == 2.5
        return result

    monkeypatch.setenv("FW_RIG_AUTH", "test")
    monkeypatch.setattr(runner.rig, "submit_program", submit)
    assert runner.follow(directory, "offline") == int(
        fault in ("quota", "missing_rollback")
    )
    summary = json.loads((directory / "summary.json").read_text())
    assert summary["resources"] == result["results"]["resources"]
    assert summary["performance_comparable"] == (fault is None)


def test_rejects_rate_missing_from_build(prepared):
    prepared.gpio_rate_hz = 8_000_000
    with pytest.raises(ValueError, match="rate absent"):
        runner.prepare(prepared)


def test_sealed_transitions(prepared):
    import json

    prepared.output = prepared.output.with_name("transitions")
    prepared.transitions = True
    prepared.source = "hardware"
    prepared.codecs = "raw"
    runner.prepare(prepared)
    request = json.loads((prepared.output / "request.json").read_text())
    assert request["duration"] == 1 and request["warmup"] == 0
    names = ("adc", "gpio8", "gpio16", "adc+gpio8", "adc+gpio16")
    assert request["cases"] == [
        {"transition": list(pair), "pass": n}
        for n in (1, 2)
        for pair in itertools.permutations(names, 2)
    ]
