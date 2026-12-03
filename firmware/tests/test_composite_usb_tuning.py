"""Phase 07 plans must preserve baseline provenance and the scope of timing evidence."""

import json

import pytest

from firmware.tools import collect_composite_benchmark as collector
from firmware.tools import composite_usb_tuning as tuning


def test_portable_plan_uses_frozen_controls(tmp_path):
    output = tmp_path / "plan.json"
    assert collector.main(["tuning-plan", "--output", str(output)]) == 0
    plan = json.loads(output.read_text())
    assert plan["physical_windows"] == plan["physical_pairs"] == 0
    assert plan["physical_verdict"] == "INSUFFICIENT_COVERAGE"
    assert set(plan["builds"]) == {"serial", "composite", "release_reference"}
    assert plan["composite_allocation_margin_bytes"] == {"ram1": 96, "ram2": 192}
    assert plan["cpu_clock_hz"] == 600_000_000
    assert plan["adc_pair_rate_hz"] == plan["default_gpio_rate_hz"] == 1_000_000
    assert [r["cpu_cycles_per_gpio_sample"] for r in plan["rate_targets"]] == [
        600,
        300,
        150,
    ]
    assert all(r["physical_feasibility"] == "unverified" for r in plan["rate_targets"])
    assert plan["transfer_control"] == {"in_transfers": 4, "transfer_bytes": 16384}
    assert len(plan["encoder_reference"]["historical_block_cycles"]) == 8
    assert all(not ref["loaded"] for ref in plan["normalized_sources"].values())
    assert set(plan["probes"]) == {
        "capture_irq",
        "packing_compression",
        "firmware_usb",
        "host_parsing",
        "display",
    }
    arms = [a for probe in plan["probes"].values() for a in probe["arms"]]
    assert all(a["phase06_measured_groups"] == [] for a in arms)
    serial, vendor = plan["matched_acquisition_controls"]
    assert serial.replace("native-serial", "native-vendor") == vendor
    assert plan["initial_screens"][:2] == [serial, vendor]
    assert set(plan["initial_screens"]) == {serial, vendor, *(a["cell"] for a in arms)}
    assert len(plan["initial_screens"]) == 9
    assert plan["screen_seconds_total"] == 270


def test_retained_groups_preserve_evidence_kind_and_missing_metrics(
    tmp_path, monkeypatch
):
    plan = tuning.make_tuning_plan()
    cell = plan["probes"]["firmware_usb"]["arms"][1]["cell"]
    key = "Working/archive/workload-summary/results.json"
    path = tmp_path / "archive/workload-summary/results.json"
    path.parent.mkdir(parents=True)
    dist = {"mean": 3, "min": 2, "max": 4, "n": 3, "stddev_population": 0.82}
    group = {
        "cell": cell,
        "phase": "measured",
        "evidence_kind": "simulation",
        "request_ids": ["r1", "r2", "r3"],
        "result": "OBSERVED",
        "metrics": {"useful_payload_MB_s": dist},
    }
    path.write_text(json.dumps({"groups": [group, {**group, "phase": "screen"}]}))
    load = tuning.pinned_input

    def fixture_input(ref):
        obj = load(ref)
        if ref["path"] == "doc/results/composite-usb-baseline.json":
            obj["sources_sha256"] = {
                "experiments/composite-usb-benchmark.json": obj["sources_sha256"][
                    "experiments/composite-usb-benchmark.json"
                ],
                key: tuning.evidence.sha256_file(path),
            }
        return obj

    monkeypatch.setattr(tuning, "pinned_input", fixture_input)
    probe = tuning.make_tuning_plan(tmp_path)["probes"]["firmware_usb"]
    (observation,) = probe["arms"][1]["phase06_measured_groups"]
    assert observation["evidence_kind"] == "simulation"
    assert observation["distributions"]["useful_payload_MB_s"] == dist
    assert observation["distributions"]["bulk_io_cycles"] is None
    assert probe["proposed_change"] == "unmeasured"


def test_modified_retained_report_rejected(tmp_path):
    path = tmp_path / "archive/baseline-summary/results.json"
    path.parent.mkdir(parents=True)
    path.write_text("{}")
    with pytest.raises(ValueError, match="differs from frozen"):
        tuning.normalized_groups(
            {
                "sources_sha256": {
                    "Working/archive/baseline-summary/results.json": "0" * 64
                }
            },
            tmp_path,
        )
