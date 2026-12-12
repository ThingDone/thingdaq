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


@pytest.fixture
def configuration():
    controls = tuning.make_plan()["policy"]["host_controls"]
    policy = tuning.evidence.load_json_object(tuning.POLICY)["buffer_tuning"]

    def build(size=16384, depth=4, profile="control", transport="usb"):
        return tuning.transfer_configuration(
            policy, controls, transport, profile, size, depth
        )

    return build


def test_single_factor_and_memory_bounds(configuration):
    for size in (8192, 16384, 32768, 65536):
        for backend in ("usb", "webusb"):
            cfg = configuration(size=size, transport=backend)
            assert (
                cfg["host_transfer_budget_bytes"]
                == 14 * size
                <= cfg["host_transfer_limit_bytes"]
            )
    for size in (8192, 16384, 32768, 65536):
        for depth in (1, 2, 4, 8):
            if (size, depth) != (65536, 8):
                assert configuration(size, depth)["host"] == {
                    "in_transfers": depth,
                    "transfer_bytes": size,
                }
    for args, message in [
        ({"size": 65536, "depth": 8}, "memory budget"),
        ({"size": 8192, "profile": "one-slot"}, "frozen host control"),
        ({"transport": "serial"}, "vendor bulk"),
        ({"size": 512}, "unsupported"),
        ({"depth": True}, "unsupported"),
    ]:
        with pytest.raises(ValueError, match=message):
            configuration(**args)


def test_collector_applies_and_exports_native_pool(tmp_path, configuration):
    import hashlib

    manifest = tmp_path / "build-manifest.json"
    image = b"fixture HEX"
    manifest.with_name("firmware.ino.hex").write_bytes(image)
    manifest.write_text(
        json.dumps(
            {
                "source": {"git_commit": "fixture", "build_id": "fixture"},
                "usb_profile": {
                    "name": "composite",
                    "platform": {},
                    "buffer_profile": "control",
                    "buffer_settings": configuration()["firmware"],
                },
                "artifacts": [
                    {
                        "path": "firmware.ino.hex",
                        "sha256": hashlib.sha256(image).hexdigest(),
                    }
                ],
            }
        )
    )
    cell = next(k for k in tuning.make_plan()["cells"] if k.endswith("-native-vendor"))
    run = tmp_path / "run"
    args = [
        "collect",
        "--simulate",
        "--build-manifest",
        str(manifest),
        "--hardware-serial",
        "SIM-TEENSY40-V3",
        "--cell",
        cell,
        "--transport",
        "usb",
        "--buffer-profile",
        "control",
        "--transfer-bytes",
        "32768",
        "--run-id",
        "test",
        "--duration",
        "0.15",
        "--warmup",
        "0.1",
        "--repetition",
        "0",
        "--output",
        str(run),
    ]
    assert collector.main(args) == 0
    req, raw, _ = collector.load_run(run)
    for stage in ("begin", "end"):
        assert raw[stage]["transfers"]["transfer_bytes"] == 32768
        assert raw[stage]["transfers"]["in_transfers"] == 4
    assert req["buffer_tuning"] == configuration(size=32768)
    result = json.loads((run / "results.json").read_text())
    assert result["groups"][0]["buffer_tuning"] == req["buffer_tuning"]
    assert result["buffer_selection"] == {"default": "control", "comparisons": []}
    with pytest.raises(ValueError, match="profile differs"):
        collector.main(
            args + ["--buffer-profile", "copy-512", "--transfer-bytes", "16384"]
        )


def arm(cfg, throughputs=(10, 10, 10), queue=512, host_cpu=1, device_cycles=50):
    rows = []
    for rep, throughput in enumerate(throughputs, 1):
        req = {
            "cell": "capacity",
            "context_sha256": "rig",
            "sdk_sha256": "sdk",
            "page_sha256": "page",
            "collector_sha256": "collector",
            "tuning_policy_sha256": "policy",
            "buffer_tuning": cfg,
            "build": {
                "source_revision": "revision",
                "firmware_sha256": cfg["firmware_profile"],
            },
            "controls": {"vendor": cfg["host"]},
        }
        rows.append(
            {
                "cell": "capacity",
                "request_id": f"{cfg['firmware_profile']}-{cfg['host']}-{rep}",
                "request": req,
                "observations": {"host_id": "host"},
                "repetition": rep,
                "phase": "measured",
                "evidence_kind": "physical",
                "workload": "capacity",
                "result": "OBSERVED",
                "scheduled_duration": True,
                "missing_comparison_fields": [],
                "metrics": {
                    "useful_payload_MB_s": throughput,
                    "host_window_seconds": 60,
                    "peak_pending_bytes": queue,
                    "host_cpu_seconds": host_cpu,
                    "usb_irq_cycles": device_cycles,
                    "bulk_io_cycles": 50,
                    "stop_latency_seconds": 0.1,
                    "verified_capacity_frames": 100,
                },
            }
        )
    return rows


def test_ranking_uses_variation_pressure_cpu_and_stable_control(configuration):
    control = arm(configuration(), (10, 11, 12))
    for kwargs in ({"queue": 256}, {"host_cpu": 0.5}, {"device_cycles": 25}):
        candidate = arm(configuration(depth=2), (9, 10, 11), **kwargs)
        (choice,) = tuning.select_buffers(list(reversed(candidate + control)))[
            "comparisons"
        ]
        assert choice["selected"] == configuration(depth=2)
    tied = arm(configuration(depth=2), (10, 11, 12))
    faster = arm(configuration(profile="one-slot"), (13, 14, 15))
    assert (
        tuning.select_buffers(control + tied)["comparisons"][0]["selected"]
        == configuration()
    )
    assert tuning.select_buffers(control + faster)["comparisons"][0][
        "selected"
    ] == configuration(profile="one-slot")


@pytest.mark.parametrize(
    "fault",
    [
        "loss",
        "slow-stop",
        "oversize",
        "missing",
        "different-host",
        "simulation",
        "swapped-image",
        "failed-screen",
        "bad-cadence",
        "unverified-values",
        "failed-values",
    ],
)
def test_faster_faulty_arm_cannot_win(configuration, fault):
    import copy

    control = arm(configuration())
    candidate = arm(configuration(size=32768), (20, 20, 20))
    row = candidate[-1]
    if fault == "loss":
        row["result"] = "FAILED"
    elif fault == "slow-stop":
        row["metrics"]["stop_latency_seconds"] = 1.1
    elif fault == "oversize":
        row["metrics"]["peak_pending_bytes"] = 2049
    elif fault == "missing":
        candidate.pop()
    elif fault == "different-host":
        for r in candidate:
            r["observations"]["host_id"] = "other"
    elif fault == "simulation":
        for r in candidate:
            r["evidence_kind"] = "simulation"
    elif fault == "swapped-image":
        for r in candidate:
            r["request"]["build"]["firmware_sha256"] = "other"
    elif fault in ("bad-cadence", "unverified-values", "failed-values"):
        case = next(
            case
            for case in tuning.make_plan()["workload_cells"].values()
            if case["workload"] == "static"
            and case["streams"] == "digital-only"
            and case["condition"] == "native-vendor"
        )
        for run in control + candidate:
            run["workload"] = "static"
            run["cell"] = run["request"]["cell"] = "static-fixture"
            run["request"]["case"] = case
            run["capture_correctness"] = {"result": "VERIFIED"}
            run["metrics"].update(
                gpio_reference_hz=1_000_000, gpio_device_items_s=1_000_000
            )
        assert tuning.select_buffers(control + candidate)["comparisons"][0][
            "selected"
        ] == configuration(size=32768)
        if fault == "bad-cadence":
            row["metrics"]["gpio_reference_hz"] = 900_000
        else:
            row["capture_correctness"]["result"] = (
                "FAILED" if fault == "failed-values" else "UNVERIFIED"
            )
    else:
        screen = copy.deepcopy(row)
        screen.update(
            request_id="screen", phase="screen", repetition=0, result="FAILED"
        )
        candidate.append(screen)
    choices = tuning.select_buffers(control + candidate)["comparisons"]
    assert all(c["selected"] in (None, configuration()) for c in choices)


@pytest.mark.parametrize("backend", ["usb", "webusb"])
def test_transfer_reservation_accepts_exact_budget_and_rejects_one_byte_less(backend):
    policy = tuning.evidence.load_json_object(tuning.POLICY)["buffer_tuning"]
    controls = tuning.make_plan()["policy"]["host_controls"]
    for size in policy["transfer_bytes"]:
        for depth in policy["in_transfers"]:
            budget = (3 * depth + 2) * size
            exact = {**policy, "host_transfer_memory_limit_bytes": budget}
            args = (controls, backend, "control", size, depth)
            assert (
                tuning.transfer_configuration(exact, *args)[
                    "host_transfer_budget_bytes"
                ]
                == budget
            )
            with pytest.raises(ValueError, match="memory budget"):
                tuning.transfer_configuration(
                    {**exact, "host_transfer_memory_limit_bytes": budget - 1}, *args
                )


def test_overlapping_noisy_repeats_do_not_chain_ties(configuration):
    from itertools import permutations

    control = arm(configuration(), (8, 9, 10), queue=32)
    middle = arm(configuration(depth=2), (10, 11, 12), queue=64)
    fastest = arm(configuration(size=32768), (12, 13, 14), queue=128)
    for order in permutations([control, middle, fastest]):
        rows = [row for group in order for row in reversed(group)]
        (choice,) = tuning.select_buffers(rows)["comparisons"]
        assert choice["selected"] == configuration(depth=2)
