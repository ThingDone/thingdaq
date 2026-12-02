"""Exercise window capture, evidence integrity, units and repetition boundaries."""

from copy import deepcopy
from pathlib import Path

import pytest

from firmware.tools import collect_composite_benchmark as collector
from firmware.tools import composite_usb_window_report as report
from firmware.tools.composite_usb_benchmark import make_plan


@pytest.fixture
def capture(tmp_path, monkeypatch):
    # The freeze reader itself is covered against swapped manifests and images.
    monkeypatch.setattr(
        collector,
        "read_frozen_build",
        lambda *_: (b'{"usb_profile":{"platform":{}}}', b""),
    )

    def run(condition="native-serial", extra=(), *, simulate=True):
        directory = tmp_path / condition
        cell = next(k for k in make_plan()["cells"] if k.endswith("-" + condition))
        args = [
            "collect",
            "--transport",
            "serial" if condition == "native-serial" else "usb",
            "--hardware-serial",
            "SIM-TEENSY40-V3",
            "--build-manifest",
            str(tmp_path / "build-manifest.json"),
            "--cell",
            cell,
            "--repetition",
            "1",
            "--output",
            str(directory),
            "--run-id",
            condition,
            "--warmup",
            "0.07",
            "--duration",
            "0.12",
            *extra,
        ]
        if simulate:
            args.append("--simulate")
        return collector.main(args), directory

    return run


@pytest.mark.parametrize("condition", ["native-serial", "native-vendor"])
def test_window_capture_and_offline_resume(capture, condition, monkeypatch):
    result, path = capture(condition)
    assert result == 0
    req, raw, ref = collector.load_run(path)
    row = report.normalize(req, raw, ref)
    m = row["metrics"]
    assert row["result"] == "OBSERVED" and row["evidence_kind"] == "simulation"
    assert (
        raw["board"]["simulated"]
        and raw["board"]["build_id"] != req["build"]["build_id"]
    )
    assert raw["begin"]["time_ns"] > raw["started_ns"]
    seconds = (raw["end"]["time_ns"] - raw["begin"]["time_ns"]) / 1e9
    assert m["host_window_seconds"] == seconds >= req["duration"]
    assert m["useful_payload_MB_s"] == m["useful_payload_bytes"] / 1e6 / seconds
    assert m["wire_bytes"] > m["useful_payload_bytes"] > 0
    assert m["gpio_device_items_s"] == 1000000 and m["adc_items"] == 0
    if condition == "native-vendor":
        assert sum(m["in_completion_length_bins"]) == m["in_completions"] > 0
    else:
        assert m["in_completion_length_bins"] is None
    assert m["gpio_reference_hz"] is None and row["null_reasons"]["gpio_reference_hz"]
    monkeypatch.setattr(
        collector, "capture_native", lambda *_: pytest.fail("resume opened the device")
    )
    before = (path / "results.json").read_bytes()
    assert collector.main(["resume", "--output", str(path), "--run-id", condition]) == 0
    assert (path / "results.json").read_bytes() == before
    with pytest.raises(ValueError, match="identity"):
        collector.main(["resume", "--output", str(path), "--run-id", "other"])
    with pytest.raises(FileExistsError):
        capture(condition)
    sealed = collector.evidence.load_json_object(path / "raw.json")
    sealed["observation"]["end"]["wire_bytes"] += 1
    collector.write_json(path / "raw.json", sealed)
    with pytest.raises(ValueError, match="hash mismatch"):
        collector.load_run(path)


def test_repetition_summary_keeps_failure_and_missing_coverage(capture):
    _, path = capture()
    run = collector.load_run(path)
    runs = [deepcopy(run) for _ in range(3)]
    for i, (req, raw, _) in enumerate(runs, 1):
        req.update(request_id=str(i), repetition=i)
    assert report.summarize(runs[:1])["groups"][0]["result"] == "UNVERIFIED"
    runs[1][1]["errors"].append("failed transfer")
    (group,) = report.summarize(runs)["groups"]
    assert group["result"] == "FAILED"
    assert group["metrics"]["wire_MB_s"]["min"] == group["metrics"]["wire_MB_s"]["max"]
    with pytest.raises(ValueError, match="duplicate run"):
        report.summarize([run, run])
    runs[2][1]["host"]["host_id"] = "different-worker"
    assert len(report.summarize(runs)["groups"]) == 2


def test_rejects_manifest_and_transport_mismatch_before_admission(capture):
    with pytest.raises(ValueError, match="transport differs"):
        capture(extra=["--transport", "webusb"])
    with pytest.raises(ValueError, match="build-manifest"):
        capture(extra=["--build-manifest", str(Path("other.json"))])


def test_counter_reset_and_mislabeled_simulator_stay_failed(capture):
    _, path = capture()
    req, raw, ref = collector.load_run(path)
    raw["end"]["wire_bytes"] = raw["begin"]["wire_bytes"] - 1
    summary = report.summarize([(req, raw, ref)])
    assert summary["groups"][0]["result"] == "FAILED"
    assert "wire_bytes decreased" in summary["runs"][0]["errors"][0]
    req, raw, ref = collector.load_run(path)
    req["simulate"] = False
    assert report.normalize(req, raw, ref)["result"] == "FAILED"


def test_missing_browser_profile_preserves_unverified_window(capture):
    code, path = capture(
        "browser-vendor-off",
        ["--transport", "webusb", "--hardware-serial", "12345"],
        simulate=False,
    )
    assert code == 2
    req, raw, provenance = collector.load_run(path)
    row = report.normalize(req, raw, provenance)
    assert row["result"] == "UNVERIFIED" and "profile" in row["unavailable"]
    assert row["metrics"]["wire_MB_s"] is None and row["board"] is None
