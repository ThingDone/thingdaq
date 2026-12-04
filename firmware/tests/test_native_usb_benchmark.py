"""Native benchmark contracts without opening a device or contacting the rig."""

import importlib.util
import itertools
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "firmware/tools"))
import run_native_usb_benchmark as runner


@pytest.fixture
def worker(monkeypatch):
    native = ModuleType("firmware.tools.composite_usb_native_window")
    native.capture_native = lambda req, raw: raw.update(captured=req)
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


def test_metric_window_excludes_warmup(worker, monkeypatch):
    def capture(req, raw):
        raw.update(
            begin={
                "time_ns": 5_000_000_000,
                "cpu_ns": 1_000_000_000,
                "wire_bytes": 1000,
                "decoded_bytes": 500,
                "rss_bytes": 100,
            },
            end={
                "time_ns": 15_000_000_000,
                "cpu_ns": 3_000_000_000,
                "wire_bytes": 20_001_000,
                "decoded_bytes": 10_000_500,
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
    raw = worker.measure(
        request, {"source": "hardware", "width": 8, "streams": "gpio", "codecs": "raw"}
    )
    assert raw["metrics"] == {
        "measured_seconds": 10,
        "wire_MB_s": 2,
        "decoded_MB_s": 1,
        "host_cpu_percent_one_core": 20,
        "rss_growth_bytes": 20,
    }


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
