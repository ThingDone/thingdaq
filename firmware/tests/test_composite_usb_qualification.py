"""Offline qualification receipts; these fixtures never open a transport."""

from itertools import product

import pytest

from firmware.tools import composite_usb_qualification as q
from firmware.tools.collect_composite_benchmark import write_json
from firmware.tools.composite_usb_candidate import PLAN

CANDIDATE = q.evidence.load_json_object(q.CANDIDATE)
CANDIDATE_HASH = q.evidence.sha256_file(q.CANDIDATE)
SERIAL = CANDIDATE["hardware_serial"]
START = CANDIDATE["firmware"]["rates"]["source_date_epoch"] * 10**9
BENCH = q.make_plan()
POLICY = BENCH["policy"]
HASH = q.collector_fingerprint()


def board(profile):
    return {
        "simulated": False,
        "hardware_serial": SERIAL,
        "build_id": CANDIDATE["firmware"][profile]["build_id"],
        "clocks": {"timestamp_hz": 8_000_000},
    }


def request(kind, run):
    return {
        "schema_version": 1,
        "kind": kind,
        "candidate_sha256": CANDIDATE_HASH,
        "request_id": run,
    }


def ref(directory, filename):
    return {"path": filename, "sha256": q.evidence.sha256_file(directory / filename)}


def seal(directory, req, raw):
    raw["request_sha256"] = q.digest(req)
    write_json(directory / "request.json", req)
    write_json(directory / "raw.json", {"observation": raw, "sha256": q.digest(raw)})
    return directory


def receipts(directory, gate, req, kind):
    checks = {}
    for step in q.PROBES[gate].split():
        (directory / (step + ".log")).write_text("command output from test fixture")
        filename = step + ".json"
        write_json(
            directory / filename,
            {
                "step": step,
                "gate": gate,
                "request_sha256": q.digest(req),
                "evidence_kind": kind,
                "log": ref(directory, step + ".log"),
                "argv": ["test-fixture", step],
                "exit_code": 0,
            },
        )
        checks[step] = ref(directory, filename)
    return checks


def probe(tmp_path, gate):
    directory = tmp_path / gate
    directory.mkdir()
    local = gate in q.evidence.load_json_object(PLAN)["required_local"]
    kind = "local" if local else "physical"
    req = {
        **request("composite-usb-qualification-probe", gate),
        "gate": gate,
        "evidence_kind": kind,
    }
    raw = {
        "board": board("rates"),
        "inputs": q.probe_inputs(CANDIDATE),
        "host": {
            "host_id": "fixture",
            "platform": "Windows" if gate == "windows-binding" else "Linux",
        },
        "rollback_board": board("serial"),
        "flash_sha256": q.hex_digest(CANDIDATE, "serial"),
        "started_utc_ns": START,
        "checks": receipts(directory, gate, req, kind),
    }
    return seal(directory, req, raw)


def capture(
    tmp_path,
    platform="Linux",
    transport="usb",
    width=8,
    mode="digital-only",
    workload="static",
    role="acquisition",
    rep=0,
):
    run = "-".join(map(str, [platform, transport, width, mode, workload, role, rep]))
    directory = tmp_path / run
    directory.mkdir()
    condition = {
        "usb": "native-vendor",
        "serial": "native-serial",
        "webusb": "browser-vendor-off",
    }[transport]
    ident, case = next(
        (key, c)
        for key, c in BENCH["workload_cells"].items()
        if (
            c["condition"],
            c["streams"],
            c["gpio_width_bits"],
            c["workload"],
            c["gpio_policy"],
            c["required_mbps"],
        )
        == (
            condition,
            mode,
            width,
            workload,
            "RAW" if workload == "high-transition" else "RLE_AUTO",
            480,
        )
    )
    profile = "serial" if transport == "serial" else "rates"
    fw = CANDIDATE["firmware"][profile]
    combined = mode == "combined"
    streams = ("adc", "gpio") if combined else ("gpio",)
    context = {k: "fixture" for k in POLICY["required_equal_observations"]}
    context.update(
        input_condition=workload,
        hardware_serial=SERIAL,
        input_map={
            p: "connected" for p in ["A0", "A1", *(f"D{i}" for i in range(6, 24))]
        },
    )
    patterns = {s: [0, 1] if workload == "high-transition" else [0] for s in streams}
    rate = q.V3Rate.for_profile(
        q.V3Settings.from_bytes(bytes.fromhex(case["v3_settings_hex"])).rate_profile
    )
    reference = {
        "request_id": run,
        "v3_settings_hex": case["v3_settings_hex"],
        "hardware_serial": SERIAL,
        "instrument": "fixture",
        "stimulus_id": context["stimulus_id"],
        "periodic_words_from_sample_zero": patterns,
        "gpio_measured_hz": 1_000_000,
        "gpio_transition_hz": 1_000_000,
        "adc_measured_hz": 1_000_000,
        "adc1_phase_ticks": rate.adc1_phase_ticks,
    }
    for name, data in [("context", context), ("reference", reference)]:
        write_json(directory / (name + ".json"), data)
    duration = {"endurance": 600, "comparison": 60, "acquisition": 30}[role]
    req = {
        **request("composite-usb-benchmark-request", run),
        "cell": ident,
        "case": case,
        "platform": platform,
        "transport": transport,
        "qualification_role": role,
        "simulate": False,
        "hardware_serial": SERIAL,
        "build": {
            **{k: fw[k] for k in ("source_revision", "build_id", "manifest_sha256")},
            "firmware_sha256": q.hex_digest(CANDIDATE, profile),
        },
        "patch_sha256": fw["patch_sha256"],
        "sdk_sha256": CANDIDATE["sdk"]["source_sha256"],
        "page_sha256": CANDIDATE["browser"]["source_sha256"],
        "collector_sha256": HASH,
        "policy_sha256": BENCH["policy_sha256"],
        "controls": POLICY["host_controls"],
        "controls_sha256": q.digest(POLICY["host_controls"]),
        "required_equal_observations": POLICY["required_equal_observations"],
        "condition": POLICY["conditions"][condition],
        "duration": duration,
        "window_seconds": duration,
        "warmup_seconds": 5,
        "excluded_warmup_seconds": 5,
        "context": context,
        "context_sha256": ref(directory, "context.json")["sha256"],
        "reference": reference,
        "reference_sha256": ref(directory, "reference.json")["sha256"],
        "pair_id": f"pair-{rep}",
        "phase": "measured" if rep else "screen",
        "repetition": rep,
    }
    status = {
        "run_id": 3,
        "state": 3,
        **{s + "_" + u + "_dropped": 0 for s in streams for u in ("items", "frames")},
    }
    raw = {
        "board": board(profile),
        "inputs": q.probe_inputs(CANDIDATE),
        "errors": [],
        "host": {
            "host_id": "fixture",
            "runtime_version": "fixture",
            "os_version": platform,
        },
        "applied_settings_hex": case["v3_settings_hex"],
        "applied_timing": {
            "gpio_sample_rate_hz": 1_000_000,
            "adc_pair_rate_hz": 1_000_000,
        },
        "usb": {"negotiated_mbps": 480},
        "visibility": "foreground",
        "page": {"source_sha256": req["page_sha256"]},
        "started_utc_ns": START,
        "started_ns": 0,
        "stop_latency_seconds": 0.02,
        "stop_tail_items": {s: 0 for s in streams},
        "final_loss": dict.fromkeys(
            ("missing_items", "sequence_errors", "checksum_errors", "parser_errors"), 0
        ),
        "final_parser": {"corruption_events": 0, "checksum_errors": 0},
        "gaps": {},
        "final_reader": dict.fromkeys(
            (
                "host_block_queue_drops",
                "host_event_queue_drops",
                "loss_report_queue_drops",
            ),
            0,
        ),
    }
    for boundary, t in (("begin", 5), ("end", 5 + duration)):
        n = t * 1_000_000
        raw[boundary] = {
            "time_ns": t * 10**9,
            "cpu_ns": t * (2 if transport == "serial" else 1) * 10**8,
            "checked": dict.fromkeys(streams, n),
            "mismatches": dict.fromkeys(streams, 0),
            "status": status,
            "streams": {s: {"index": n, "tick": n * 8, "items": n} for s in streams},
            "wire_bytes": n * 8,
            "decoded_bytes": n * (width // 8 + 4 * combined),
            "transfers": req["controls"]["vendor"],
            "gpio_adjacent_pairs": n - 1,
            "gpio_adjacent_changes": n - 1 if workload == "high-transition" else 0,
            "checksum_errors": 0,
            "sequence_errors": 0,
            "parser_errors": 0,
        }
    raw["final_status"] = {**status, "state": 1, "pending_frames": 0}
    for s in streams:
        for u, n in (
            ("items", (duration + 5) * 1_000_000),
            ("frames", (duration + 5) * 1000),
        ):
            raw["final_reader"][s + "_" + u + "_received"] = n
            raw["final_status"][s + "_" + u + "_produced"] = n
    if role == "endurance":
        raw["runtime_resources"] = receipts(
            directory, "runtime-resources", req, "physical"
        )
    return seal(directory, req, raw)


def test_empty_keeps_all_required_cells():
    report = q.aggregate([])
    assert len(report["cells"]) == 58
    assert {c["status"] for c in report["cells"].values()} == {"unverified"}
    assert not report["promotion_eligible"]
    assert report["transport_throughput_outcome"] == "unverified"


@pytest.fixture
def complete_runs(tmp_path):
    runs = [probe(tmp_path, gate) for gate in q.PROBES]
    runs.extend(
        capture(tmp_path, *cell)
        for cell in product(
            ["Linux", "Windows"],
            ["usb", "webusb"],
            [8, 16],
            ["digital-only", "combined"],
            ["static", "high-transition"],
        )
    )
    runs.extend(
        capture(
            tmp_path,
            width=w,
            mode=m,
            workload="high-transition",
            role="endurance",
            rep=i,
        )
        for w, m, i in product([8, 16], ["digital-only", "combined"], [1, 2, 3])
    )
    runs.extend(
        capture(tmp_path, transport=t, role="comparison", rep=i)
        for t, i in product(["usb", "serial"], [1, 2, 3])
    )
    return runs


def test_complete_matrix_and_negative_transport_with_cpu_benefit(complete_runs):
    report = q.aggregate(complete_runs)
    assert {k: v for k, v in report["cells"].items() if v["status"] != "passed"} == {}
    assert report["promotion_eligible"]
    assert report["transport_throughput_outcome"] == "no reproducible gain observed"
    assert not report["higher_accurate_rate_observed"]
    assert report["comparisons"][0]["metrics"]["host_cpu_fraction"][
        "vendor_minus_serial"
    ] == pytest.approx(-0.1)
    assert report["recommendation"] == "candidate for a later promotion"


@pytest.mark.parametrize("status", ["unverified", "failed"])
def test_single_required_platform_gate_vetoes_promotion(
    complete_runs, tmp_path, status
):
    gate = "windows-binding"
    directory = tmp_path / gate
    if status == "unverified":
        complete_runs.remove(directory)
    else:
        req, raw, _ = q.load_run(directory)
        step = next(iter(raw["checks"]))
        receipt = q.artifact(directory, raw["checks"][step])
        check = q.evidence.load_json_object(receipt)
        write_json(receipt, {**check, "exit_code": 1})
        raw["checks"][step] = ref(directory, receipt.name)
        seal(directory, req, raw)

    report = q.aggregate(complete_runs)
    assert {
        k: v["status"] for k, v in report["cells"].items() if v["status"] != "passed"
    } == {gate: status}
    assert not report["promotion_eligible"]
    assert report["recommendation"] == "keep Serial as default"
    assert "Recommendation: keep Serial as default." in q.comparison_markdown(report)


def test_foreign_candidate_rejected_even_with_resealed_observation(tmp_path):
    path = capture(tmp_path)
    req, raw, _ = q.load_run(path)
    seal(path, {**req, "candidate_sha256": "0" * 64}, raw)
    with pytest.raises(ValueError, match="wrong frozen candidate"):
        q.aggregate([path])


@pytest.mark.parametrize(
    ("boundary", "delta", "reason"),
    [
        ("started_ns", 1, "incomplete warmup"),
        ("end", -5 * 10**9, "incomplete measured duration"),
    ],
)
def test_endurance_requires_full_excluded_and_measured_intervals(
    tmp_path, boundary, delta, reason
):
    path = capture(tmp_path, workload="high-transition", role="endurance", rep=1)
    req, raw, _ = q.load_run(path)
    if boundary == "started_ns":
        raw["started_ns"] += delta
    else:
        # The elapsed run still totals 600 seconds when warmup is included.
        raw["end"]["time_ns"] += delta
    seal(path, req, raw)
    report = q.aggregate([path])
    assert report["cells"]["endurance"]["status"] == "failed"
    assert reason in report["cells"]["endurance"]["reason"]


@pytest.mark.parametrize(
    ("fault", "expected"),
    [
        ("simulation", "failed"),
        ("firmware", "failed"),
        ("stale", "failed"),
        ("sdk", "failed"),
        ("configuration", "failed"),
        ("no-duration", "unverified"),
        ("reference", "unverified"),
        ("tail", "unverified"),
        ("conservation", "failed"),
        ("rounded", "failed"),
    ],
)
def test_window_rejects_bad_evidence(tmp_path, fault, expected):
    path = capture(tmp_path, workload="high-transition")
    req, raw, _ = q.load_run(path)
    if fault == "simulation":
        raw["board"]["simulated"] = True
    elif fault == "firmware":
        req["build"]["firmware_sha256"] = "0" * 64
    elif fault == "stale":
        req["collector_sha256"] = "0" * 64
    elif fault == "sdk":
        req["sdk_sha256"] = "0" * 64
    elif fault == "configuration":
        req["controls"] = {}
    elif fault == "no-duration":
        del raw["end"]["time_ns"]
    elif fault == "reference":
        req["reference"] = None
    elif fault == "tail":
        raw.pop("stop_tail_items")
    elif fault == "conservation":
        raw["final_reader"]["gpio_items_received"] -= 1
    else:
        raw["applied_timing"]["gpio_sample_rate_hz"] = 999_999
    seal(path, req, raw)
    report = q.aggregate([path])
    assert (
        report["cells"][
            "Linux/native-vendor/gpio8/digital-only/high-transition/1000000"
        ]["status"]
        == expected
    )
    assert not report["promotion_eligible"]


@pytest.mark.parametrize(
    ("manifest_lacks_rate", "status", "reason"),
    [
        (True, "unverified", "absent from identified build manifest"),
        (False, "failed", "unsupported or rounded GPIO rate"),
    ],
)
def test_requested_two_mhz_cannot_use_one_mhz_observations(
    tmp_path, manifest_lacks_rate, status, reason
):
    path = capture(tmp_path, workload="high-transition")
    req, raw, _ = q.load_run(path)
    series = "native-vendor-digital-only-gpio8-high-transition"
    key = f"rate/{series}/2000000"
    case = q.rate_sweeps(BENCH)[series][key]
    req.update(cell=key, case=case, manifest_lacks_rate=manifest_lacks_rate)
    req["reference"]["v3_settings_hex"] = case["v3_settings_hex"]
    write_json(path / "reference.json", req["reference"])
    req["reference_sha256"] = ref(path, "reference.json")["sha256"]
    seal(path, req, raw)

    report = q.aggregate([path])
    row = report["additional_cells"][
        "Linux/native-vendor/gpio8/digital-only/high-transition/2000000"
    ]
    assert row["status"] == status and reason in row["reason"]
    assert 2_000_000 not in report["verified_capture_rates_hz"]
    assert not report["higher_accurate_rate_observed"]


def test_corruption_and_reused_ids(tmp_path):
    path = probe(tmp_path, "python")
    with pytest.raises(ValueError, match="duplicate run ID"):
        q.aggregate([path, path])
    (path / "lint.log").write_text("changed")
    assert q.aggregate([path])["cells"]["python"]["status"] == "failed"
    _, raw, _ = q.load_run(path)
    write_json(path / "raw.json", {"observation": raw, "sha256": "bad"})
    with pytest.raises(ValueError, match="retained measurement hash mismatch"):
        q.aggregate([path])


def test_different_hosts_cannot_form_comparison(tmp_path):
    runs = [
        capture(
            tmp_path,
            platform="Linux" if t == "usb" else "Windows",
            transport=t,
            role="comparison",
            rep=i,
        )
        for t, i in product(["usb", "serial"], [1, 2, 3])
    ]
    report = q.aggregate(runs)
    assert report["comparisons"] == []
    assert report["cells"]["matched-benefit"]["status"] == "unverified"


@pytest.mark.usefixtures("offline_candidate")
def test_collector_binds_unavailable_physical_attempt(tmp_path, monkeypatch):
    from firmware.tools import collect_composite_benchmark as collector

    case = next(
        key
        for key, c in BENCH["workload_cells"].items()
        if c["condition"] == "native-serial"
        and c["workload"] == "high-transition"
        and c["gpio_policy"] == "RAW"
    )
    directory = tmp_path / "run"
    monkeypatch.setattr(
        collector,
        "read_frozen_build",
        lambda *_: (b'{"usb_profile":{"platform":{"patches":{}}}}', b""),
    )
    monkeypatch.setattr(
        collector, "capture_native", lambda *_: pytest.fail("opened hardware")
    )
    assert (
        collector.main(
            [
                "collect",
                "--qualification-role",
                "comparison",
                "--transport",
                "serial",
                "--cell",
                case,
                "--hardware-serial",
                SERIAL,
                "--repetition",
                "1",
                "--run-id",
                "unavailable",
                "--build-manifest",
                str(tmp_path / "build-manifest.json"),
                "--output",
                str(directory),
            ]
        )
        == 2
    )
    req, _, _ = q.load_run(directory)
    assert req["build"]["firmware_sha256"] == q.hex_digest(CANDIDATE, "serial")
    report = q.aggregate([directory])
    gate = report["cells"]["matched-benefit"]
    assert gate["status"] == "unverified" and "input condition" in gate["reason"]


def test_no_benefit_and_report_reproduction(complete_runs):
    for path in complete_runs:
        req, raw, _ = q.load_run(path)
        if req.get("qualification_role") != "comparison":
            continue
        for name in ("begin", "end"):
            boundary = raw[name]
            if req["transport"] == "usb":
                boundary["wire_bytes"] *= 2
            boundary["cpu_ns"] = boundary["time_ns"] // 10
            boundary["status"].update(
                packet_ready_high_water=1, gpio_retention_ticks=8000
            )
        seal(path, req, raw)
    report = q.aggregate(complete_runs)
    assert report["cells"]["matched-benefit"]["status"] == "failed"
    assert all(
        cell["status"] == "passed"
        for key, cell in report["cells"].items()
        if key != "matched-benefit"
    )
    assert not report["promotion_eligible"]
    assert report["recommendation"] == "keep Serial as default"
    wire = report["comparisons"][0]["metrics"]["wire_bytes_per_payload_byte"]
    assert wire["outcome"] == "regressed" and wire["vendor_minus_serial"] == 8
    assert all(r["status"] == "passed" for r in report["additional_cells"].values())
    markdown = q.comparison_markdown(report)
    assert "no reproducible gain observed" in markdown
    assert "| wire_bytes_per_payload_byte | +8 | regressed |" in markdown
    assert markdown == q.comparison_markdown(q.aggregate(reversed(complete_runs)))
