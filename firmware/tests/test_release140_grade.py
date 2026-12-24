"""Offline native worker records. No hardware or external campaign inputs."""

import itertools
import json
from copy import deepcopy

import pytest
from thingdone_daq._generated import protocol_v2_constants as v2
from thingdone_daq._generated import protocol_v3_constants as v3

from firmware.tests.rig_native_usb_benchmark import case_settings
from firmware.tools import release140_cases as cases
from firmware.tools import release140_series as ranking
from firmware.tools.protocol_v3_qualification import THERMAL_LIMIT_C
from firmware.tools.release140_cases import fingerprint
from firmware.tools.release140_gpio8 import signals
from firmware.tools.release140_grade import check_transmissions, fixture, grade
from firmware.tools.release140_plan import cell as plan_cell
from firmware.tools.release140_replay import FULL, PATTERNS
from firmware.tools.release140_report import observations

SERIAL = "123456"
OVERHEAD = v3.MIN_FRAME_BYTES + v3.DATA_PREFIX_BYTES
STATUS_BYTES = v3.MIN_FRAME_BYTES + v3.STATUS_RESPONSE_PAYLOAD_SIZE
STOP_BYTES = v3.MIN_FRAME_BYTES + v3.STOP_RESPONSE_PAYLOAD_SIZE
DIAGNOSTIC_BYTES = (
    2 * v2.MIN_FRAME_BYTES
    + v2.RUNTIME_HEALTH_RESPONSE_PAYLOAD_SIZE
    + v2.TEMPERATURE_RESPONSE_PAYLOAD_SIZE
)


def reader_snapshots(case, raw, *, combined_items=None):
    """Build worker-shaped observations independently of the legacy fixture."""
    cell = case["cell"]
    if cell["streams"] == "combined":
        if combined_items is None:
            pairs = raw["final_decoded"]["adc"]["items"]
            combined_items = pairs, pairs * (cell["gpio_rate_hz"] // 1_000_000)
        pairs, samples = combined_items
        raw["final_decoded"]["adc"]["items"] = pairs
        raw["final_decoded"]["gpio"]["items"] = samples
        raw["stop_counters"].update(
            adc_pairs_captured=pairs, gpio_samples_captured=samples
        )
    capture_bytes = 0
    if case["experiment"] == "gpio4":
        raw.update(gpio_capture_id=4, gpio_encoding=int(v3.Encoding.GPIO4_PACKED))
        capture_bytes = v3.MIN_FRAME_BYTES + v3.GPIO_CAPTURE_RESPONSE_PAYLOAD_SIZE
        for status in raw["begin"]["status"], raw["end"]["status"], raw["final_status"]:
            status.update(
                gpio_capture_id=4,
                gpio_capture_root_hz=24000000,
                gpio_capture_compare=8 - cell["rate_profile"],
                active_page=cell["rate_profile"],
                gpio_descriptor_errors=0,
            )
    poll = STATUS_BYTES + capture_bytes
    for point, queued, controls, polls in (
        (raw["begin"], 0, poll, 1),
        (raw["end"], 1, 2 * poll, 2),
        (None, 0, 3 * poll + STOP_BYTES, 3),
    ):
        reader = dict(raw["final_reader"], bytes_read=controls, queued_blocks=queued)
        if raw["request"].get("qualification_role") == "endurance":
            pairs = 1 if point else 2
            reader["bytes_read"] += pairs * DIAGNOSTIC_BYTES
            replies = polls * (2 if capture_bytes else 1) + int(point is None)
            reader["responses_matched"] = replies + 2 * pairs
        decoded = 0
        for stream, totals in raw["final_decoded"].items():
            gpio = stream == "gpio"
            packed = gpio and cell["width"] == 4
            compressed = cell["codecs"] == "compressed"
            if not gpio and "adc_policy" in cell:
                compressed = bool(cell["adc_policy"])
            size = (2 if cell["width"] == 16 else 1) if gpio else 4
            capacity = FULL // size
            items = totals["items"]
            if point:
                data = point["streams"][stream]
                items = data["items"] // capacity * capacity
                index = items - (queued * capacity if gpio else 0)
                hz = cell["gpio_rate_hz"] if gpio else 1_000_000
                tick = None if hz > 8_000_000 else index * (8_000_000 // hz)
                data.update(items=items, index=index, tick=tick)
                if case["experiment"] in ("gpio8", "gpio4", "rle"):
                    data["consumed"] = index
            full, tail = divmod(items, capacity)
            frames = full + bool(tail)
            logical = items * size
            decoded += logical
            encoded = logical
            if packed:
                encoded = (items + 1) // 2
            elif compressed and gpio:
                # Alternate constant frames and RAW fallbacks. The tail is RAW.
                encoded -= (full // 2) * (FULL - 2 - size)
            elif compressed:
                encoded = items * 3
            wire = frames * OVERHEAD + encoded
            reader["bytes_read"] += wire
            reader[stream + "_items_received"] = items
            reader[stream + "_frames_received"] = frames
            reader[stream + "_decoded_bytes_received"] = logical
            reader[stream + "_wire_bytes_received"] = wire
            if point is None:
                final = raw["final_status"]
                totals["frames"] = frames
                final[stream + "_frames_produced"] = frames
                final[stream + "_items_produced"] = items
                final[stream + "_items_per_frame"] = capacity
                final[stream + "_max_frame_bytes"] = OVERHEAD + (
                    FULL // 2 if packed else FULL
                )
                final[stream + "_logical_bytes_transmitted"] = logical
                final[stream + "_encoded_bytes_transmitted"] = encoded
                final[stream + "_wire_bytes_transmitted"] = wire
                if compressed:
                    final[stream + "_codec_completed"] = frames
                    final[stream + "_codec_raw"] = frames - full // 2 if gpio else 0
        if point:
            point.update(
                reader=reader, wire_bytes=reader["bytes_read"], decoded_bytes=decoded
            )
        else:
            raw["final_reader"] = reader


@pytest.fixture
def capture():
    serial = {"build_id": "original", "hex_sha256": "a" * 64}
    cell = cases.DEFAULT_CELL.copy()
    case = {
        "cell": cell,
        "board": cases.digest(SERIAL.encode()),
        "cpus": 2,
        "recovery": serial,
        "settings_hex": cases.settings_for(cell).to_bytes().hex(),
        "experiment": "control",
        "build": {
            "build_id": "fixture",
            "git_commit": "a" * 40,
            "hex_sha256": "b" * 64,
            "manifest_sha256": "c" * 64,
        },
        "build_flags": [],
        "stimulus": "unstimulated",
        "transport": "usb",
        "in_transfers": 8,
        "transfer_bytes": 16384,
        "read_size": 65536,
        "warmup": 5,
        "duration": 10,
        "repetition": 1,
    }
    case["case_id"] = fingerprint(case)
    summary = fixture(case, "fake service")
    del summary["fixture_reason"]
    row = summary["evidence"][0]
    row.update(evidence_kind="physical", result="PASS", request_sha256="f" * 64)
    raw = row["raw"]
    raw["board"].update(simulated=False, hardware_serial=SERIAL)
    summary.update(
        test_id="native",
        outcome="PASS",
        resources_match=True,
        resources={"cpus": 2, "cpu_throttled_periods": 0},
        unthrottled=True,
        rollback=[
            dict(
                serial,
                result="PASS",
                board={"usb_serial": SERIAL, "present": True, "flashing": False},
                cdc_port="cdc",
            )
        ],
    )
    reader_snapshots(case, raw)
    return case, summary, raw


def complete_worker_totals(raw):
    begin, end = raw["begin"], raw["end"]
    for point in (begin, end):
        reader = point["reader"]
        point["status"].update(
            gpio_frames_produced=reader["gpio_frames_received"],
            gpio_items_produced=reader["gpio_items_received"],
        )
        # Completions can include bytes the reader has yet to consume.
        point["transfers"].update(generation=1, in_bytes=reader["bytes_read"] + 32)
    readers = begin["reader"], end["reader"], raw["final_reader"]
    for reader, replies in zip(readers, (1, 2, 4)):
        matched = reader.setdefault("responses_matched", replies)
        reader["frames_received"] = reader["gpio_frames_received"] + matched


def gpio8_worker_totals(raw):
    """Add the native counters absent from the original GPIO-only fixture."""
    complete_worker_totals(raw)
    final = raw["final_reader"]
    raw["final_parser"].update(
        frames_decoded=final["frames_received"], bytes_received=final["bytes_read"]
    )
    final.update(adc_frames_received=0, adc_items_received=0)
    raw["final_decoded"]["adc"] = {"frames": 0, "items": 0}
    raw["final_status"].update(
        adc_frames_produced=0,
        adc_items_produced=0,
        adc_frames_dropped=0,
        adc_items_dropped=0,
    )
    for point in (raw["begin"], raw["end"]):
        reader = point["reader"]
        point["status"].update(
            gpio_logical_bytes_transmitted=reader["gpio_items_received"],
            gpio_encoded_bytes_transmitted=reader["gpio_items_received"],
            gpio_wire_bytes_transmitted=reader["gpio_wire_bytes_received"],
        )
        point["diagnostics"] = {
            "run_id": raw["run_id"],
            "run_valid": 1,
            "pressure_evictions": 0,
            "pool_exhaustions": 0,
            "short_writes": 0,
        }
        # Only full completions, with less than one transfer of read-ahead.
        transfers = point["transfers"]
        size = transfers["transfer_bytes"]
        count = (reader["bytes_read"] + size - 1) // size
        transfers.update(
            in_bytes=count * size,
            in_completions=count,
            in_length_bins=[0] * size.bit_length() + [count],
            in_short_completions=0,
            in_timeouts=0,
        )


def record_short_completion(transfers, actual, *, replace_full=False):
    size = transfers["transfer_bytes"]
    assert 0 <= actual < size
    bins = transfers["in_length_bins"]
    if replace_full:
        bins[size.bit_length()] -= 1
        transfers["in_bytes"] -= size
    else:
        transfers["in_completions"] += 1
    bins[actual.bit_length()] += 1
    transfers["in_short_completions"] += 1
    transfers["in_bytes"] += actual


def set_release(status, stream, frames, logical, encoded):
    status[stream + "_logical_bytes_transmitted"] = logical
    status[stream + "_encoded_bytes_transmitted"] = encoded
    status[stream + "_wire_bytes_transmitted"] = frames * OVERHEAD + encoded


def bind_request(case, summary):
    tag = "teensy_daq-" + case["case_id"][:32]
    request = summary["native_request"] = {
        k: case[k]
        for k in (
            "cpus",
            "duration",
            "warmup",
            "transport",
            "repetition",
            "in_transfers",
            "transfer_bytes",
        )
    }
    request.update(
        submission={"agent_name": tag, "created_at": 1234.5},
        hardware_serial=SERIAL,
        cases=[case["cell"]],
        build_id="fixture",
        firmware_sha256="b" * 64,
        manifest_sha256="c" * 64,
        serial_build_id="original",
        serial_hex_sha256="a" * 64,
    )
    summary["submission"] = request["submission"].copy()
    summary["evidence"][0]["request_sha256"] = cases.digest(
        (json.dumps(request, sort_keys=True) + "\n").encode()
    )


def physical_row(case, summary):
    return dict(
        case=case,
        case_id=case["case_id"],
        kind="physical",
        job_id=summary["test_id"],
        submission_tag=summary["submission"]["agent_name"],
        request_sha256=summary["evidence"][0]["request_sha256"],
        attempt="attempt-" + summary["test_id"],
        **grade(case, summary, summary.get("reference")),
    )


def campaign(seed, fault=None, *, experiment="control"):
    base, template, _ = seed
    rows = []
    summaries = {}
    for seconds, rep in ((10, 1), (60, 1), (60, 2), (600, 1)):
        case = dict(base, duration=seconds, repetition=rep, experiment=experiment)
        case.pop("case_id")
        case["case_id"] = fingerprint(case)
        summary = deepcopy(template)
        summary.pop("case_id")  # Only offline fixtures carry this field.
        summary["test_id"] = f"{experiment}-{seconds}-{rep}"
        bind_request(case, summary)
        raw = summary["evidence"][0]["raw"]
        fresh = fixture(case, "test")["evidence"][0]["raw"]
        for key in (
            "begin",
            "end",
            "final_status",
            "final_reader",
            "final_decoded",
            "request",
        ):
            raw[key] = fresh[key]
        if seconds == 600:
            raw["request"]["qualification_role"] = "endurance"
            raw["health_samples"] = [{"reset_cause": 1} for _ in range(3)]
            raw["temperatures"] = [
                {"phase": phase, "status": "VALID", "celsius": value}
                for phase, value in zip(
                    ("before", "running", "after"), (-40, 79.999, 42)
                )
            ]
        reader_snapshots(case, raw)
        if fault:
            fault(case, summary, raw)
        row = physical_row(case, summary)
        rows.append(row)
        summaries[case["case_id"], row["attempt"]] = summary
    return rows, summaries


@pytest.mark.parametrize("field", ["health_samples", "temperatures"])
@pytest.mark.parametrize("samples", [None, [None]])
def test_soak_without_temperature_cannot_confirm(capture, field, samples):
    rows, summaries = campaign(capture)
    soak = rows[-1]
    assert soak["rankable"]
    summary = summaries[soak["case_id"], soak["attempt"]]
    raw = summary["evidence"][0]["raw"]
    del raw[field]
    if samples is not None:
        raw[field] = samples
    result = grade(soak["case"], summary)
    assert result["delivery"] == "UNVERIFIED" and not result["rankable"]
    assert any("temperature" in reason for reason in result["missing"])
    (group,), _ = ranking.series(rows, summaries)
    assert group["bounds_hz"]["repeated"] == 8_000_000
    assert group["bounds_hz"]["confirmed_600s"] is None


@pytest.mark.parametrize("health", [None, [None]])
def test_legacy_soak_without_diagnostic_traffic(capture, health):
    case, _summary, raw = capture
    case["duration"] = 600
    if health is not None:
        raw["health_samples"] = health
    result = worker_case(capture, case["cell"], case["settings_hex"])
    assert result["delivery"] == "UNVERIFIED" and not result["rankable"]
    assert any("temperature" in reason for reason in result["missing"])


@pytest.fixture
def soak_capture(capture):
    rows, summaries = campaign(capture, lambda c, s, r: complete_worker_totals(r))
    soak = rows[-1]
    summary = summaries[soak["case_id"], soak["attempt"]]
    return soak["case"], summary, summary["evidence"][0]["raw"]


def test_soak_temperature_and_diagnostic_accounting(soak_capture):
    case, summary, raw = soak_capture
    result = grade(case, summary)
    assert result["rankable"] and result["delivery"] == "PASS"
    assert observations(raw)["temperatures"] == raw["temperatures"]
    for key, reason in (
        ("responses_matched", "responses_matched"),
        ("bytes_read", "control and data bytes"),
    ):
        raw["final_reader"][key] -= 1
        assert reason in grade(case, summary)["failures"]
        raw["final_reader"][key] += 1


def apply_temperature_probes(raw, window):
    # Keep the accelerated peer's real control traffic and timing. Substitute
    # only the fixture's full-rate stream counts at the three boundaries.
    for key in (
        "start_requested_ns",
        "started_ns",
        "stop_requested_ns",
        "drained_ns",
        "health_samples",
        "temperatures",
        "temperature_probes",
        "status_latency",
    ):
        raw[key] = deepcopy(window[key])
    for key, probe in zip(
        ("begin", "end", "final_reader"), raw["temperature_probes"], strict=True
    ):
        if key == "final_reader":
            reader, peer = raw[key], window[key]
        else:
            reader, peer = raw[key]["reader"], window[key]["reader"]
            raw[key]["time_ns"] = window[key]["time_ns"]
        added = reader["gpio_wire_bytes_received"] - peer["gpio_wire_bytes_received"]
        reader["bytes_read"] = peer["bytes_read"] + added
        reader["responses_matched"] = peer["responses_matched"]
        reader["frames_received"] = (
            reader["gpio_frames_received"] + reader["responses_matched"]
        )
        if key != "final_reader":
            raw[key]["wire_bytes"] = reader["bytes_read"]
            raw[key]["transfers"]["in_bytes"] = reader["bytes_read"] + 32
        if key != "begin":
            for point in ("begin", "end"):
                probe[point]["bytes_read"] += added
    # A delayed running sample consumes a burst between end and STOP.
    running = raw["temperature_probes"][1]
    if len(running["attempts"]) > 1:
        running["end"]["bytes_read"] = (
            window["temperature_probes"][1]["end"]["bytes_read"] + added
        )


@pytest.mark.parametrize("delayed", [None, "before", "running", "after"])
def test_soak_native_temperature_probes(soak_capture, monkeypatch, delayed):
    from firmware.tests.test_composite_usb_window import campaign_window

    case, summary, raw = soak_capture
    window = campaign_window(monkeypatch, 600, delayed=delayed)
    apply_temperature_probes(raw, window)
    result = grade(case, summary)
    assert result["rankable"] and result["delivery"] == "PASS", result
    assert observations(raw)["temperature_probes"] == raw["temperature_probes"]
    if delayed == "before":
        before, running, after = raw["temperature_probes"]
        first, last = before["attempts"]
        for row, key, bad in (
            (first, "status", "UNAVAILABLE"),
            (first, "celsius", 10),
            (last, "request_id", first["request_id"]),
            (last, "issue_ns", first["ack_ns"]),
            (last, "celsius", raw["temperatures"][1]["celsius"]),
            (before, "attempts", [last]),
            (before["end"], "bytes_read", before["end"]["bytes_read"] - 60),
            (running["begin"], "responses_matched", 0),
            (after["end"], "bytes_read", after["end"]["bytes_read"] + 60),
            (raw, "temperature_probes", [before, after, running]),
        ):
            original = row[key]
            row[key] = bad
            assert "temperature probe evidence" in grade(case, summary)["failures"], key
            row[key] = original
    del raw["temperature_probes"]
    assert "temperature probe evidence" in grade(case, summary)["failures"]


@pytest.mark.parametrize(
    "fault",
    ["strip", "drop-retry", "shift-bytes", "early-stop", "precision", "health-error"],
)
def test_soak_rejects_inconsistent_probe_history(soak_capture, monkeypatch, fault):
    from firmware.tests.test_composite_usb_window import campaign_window

    case, summary, raw = soak_capture
    case["temperature_probes_required"] = True
    apply_temperature_probes(raw, campaign_window(monkeypatch, 600, delayed="before"))
    assert grade(case, summary)["delivery"] == "PASS"
    before, running, _ = raw["temperature_probes"]
    if fault == "strip":
        for key in (
            "temperature_probes",
            "start_requested_ns",
            "stop_requested_ns",
            "drained_ns",
        ):
            del raw[key]
    elif fault == "drop-retry":
        # Keep the local reply count, bytes and request IDs self-consistent.
        before["attempts"].pop(0)
        before["health"]["request_id"] += 1
        before["begin"]["responses_matched"] += 1
        before["end"]["bytes_read"] -= 60
    elif fault == "shift-bytes":
        for point in ("begin", "end"):
            before[point]["bytes_read"] += 60
    elif fault == "early-stop":
        running["end"]["bytes_read"] = raw["final_reader"]["bytes_read"]
    elif fault == "precision":
        before["attempts"][-1]["celsius"] = raw["temperatures"][0]["celsius"] = 53.1251
    else:
        raw["diagnostics_unavailable"] = ["GET_RUNTIME_HEALTH_REQUEST: BUSY"]
    result = grade(case, summary)
    assert result["delivery"] == "FAIL" and not result["rankable"], result
    assert "temperature probe evidence" in result["failures"]


def test_soak_keeps_packed_readbacks_separate_from_health(capture):
    cell = dict(cases.DEFAULT_CELL, width=4)
    settings = cases.settings_for(cell).to_bytes().hex()
    assert worker_case(capture, cell, settings, experiment="gpio4")["rankable"]
    rows, _ = campaign(capture, experiment="gpio4")
    assert all(row["rankable"] for row in rows)


def test_soak_refused_while_bank_reserved(soak_capture):
    case, summary, raw = soak_capture
    # A reserved static bank refuses both v2 probes with a typed BUSY reply.
    raw["health_samples"][1] = raw["temperatures"][1] = None
    raw["diagnostics_unavailable"] = [
        f"{kind.name}: {v2.ErrorCode.BUSY}"
        for kind in (
            v2.FrameKind.GET_RUNTIME_HEALTH_REQUEST,
            v2.FrameKind.GET_TEMPERATURE_REQUEST,
        )
    ]
    prefix = v2.MIN_FRAME_BYTES + v2.RESPONSE_PREFIX_PAYLOAD_SIZE
    raw["final_reader"]["bytes_read"] += 2 * prefix - DIAGNOSTIC_BYTES
    result = grade(case, summary)
    assert result["delivery"] == "UNVERIFIED" and not result["rankable"]
    assert "running temperature" in result["missing"]


def test_soak_missing_role_does_not_turn_diagnostics_into_status_polls(soak_capture):
    case, summary, raw = soak_capture
    del raw["request"]["qualification_role"]
    result = grade(case, summary)
    assert result["delivery"] == "UNVERIFIED" and not result["rankable"]
    assert "qualification_role" in result["missing"]


@pytest.mark.parametrize("index", range(3))
@pytest.mark.parametrize("field", ["health_samples", "temperatures"])
def test_missing_soak_sample(soak_capture, field, index):
    case, summary, raw = soak_capture
    raw[field][index] = None
    result = grade(case, summary)
    assert result["delivery"] == "UNVERIFIED" and not result["rankable"]
    assert any("temperature" in reason for reason in result["missing"])


@pytest.mark.parametrize(
    "change,verdict",
    [
        ({"celsius": THERMAL_LIMIT_C}, "FAIL"),
        ({"celsius": THERMAL_LIMIT_C + 1}, "FAIL"),
        ({"celsius": -40.001}, "FAIL"),
        ({"celsius": True}, "FAIL"),
        ({"celsius": float("nan")}, "FAIL"),
        ({"status": "UNAVAILABLE", "celsius": None}, "FAIL"),
        ({"status": "NOT_READY", "celsius": None}, "UNVERIFIED"),
        ({"celsius": None}, "UNVERIFIED"),
        ({"phase": "before"}, "UNVERIFIED"),
    ],
)
def test_soak_temperature_policy(soak_capture, change, verdict):
    case, summary, raw = soak_capture
    raw["temperatures"][1].update(change)
    result = grade(case, summary)
    assert result["delivery"] == verdict and not result["rankable"]
    reasons = result["failures" if verdict == "FAIL" else "missing"]
    assert any("temperature" in reason for reason in reasons)


def log(name, **details):
    print("OBS", json.dumps(dict(name=name, **details), sort_keys=True))


def histogram(raw, claimed):
    # One warmup short of 10 B. A zero and two nonempty reads during the
    # window, with one timeout carrying data. Enumerate by actual.bit_length().
    a, b = [raw[k]["transfers"] for k in ("begin", "end")]
    for u in (a, b):
        record_short_completion(u, 10)
    for n in (0, 8, 16):
        record_short_completion(b, n)
    b["in_timeouts"] = 1
    b["in_bytes"] += claimed - 24

    def residual(u):
        return (
            u["in_bytes"]
            - (u["in_completions"] - u["in_short_completions"]) * u["transfer_bytes"]
        )

    assert residual(a) == 10 and residual(b) == 10 + claimed
    lengths = {i: [v for v in range(32) if v.bit_length() == i] for i in (0, 4, 5)}
    possible = {sum(p) for p in itertools.product(*(lengths[i] for i in (0, 4, 5)))}
    assert 10 in lengths[4] and any(10 + claimed - w in possible for w in lengths[4])
    assert all(
        u["in_bytes"] >= raw[k]["reader"]["bytes_read"]
        for u, k in zip((a, b), ("begin", "end"))
    )
    return claimed in possible


def outcome(name, capture, expected, **details):
    case, summary, raw = capture
    before = deepcopy(raw)
    log(name + "-raw", raw=raw)
    g = grade(case, summary)
    assert raw == before
    log(
        name,
        expected=expected,
        actual=g["delivery"],
        rankable=g["rankable"],
        recovered=g["recovered"],
        failures=g["failures"],
        missing=g["missing"],
        **details,
    )
    assert g["recovered"]
    assert (g["delivery"], g["rankable"]) == (expected, expected == "PASS")
    return g


@pytest.mark.parametrize("claimed", range(22, 52))
def test_interval(capture, claimed):
    raw = capture[2]
    gpio8_worker_totals(raw)
    assert grade(*capture[:2])["rankable"]
    possible = histogram(raw, claimed)
    result = outcome(
        f"mixed-{claimed}",
        capture,
        "PASS" if possible else "FAIL",
        begin=raw["begin"]["transfers"],
        end=raw["end"]["transfers"],
    )
    assert result["failures"] == ([] if possible else ["USB completion interval"])


@pytest.mark.parametrize("claimed", [8191, 8192, 12287, 12288])
def test_top_bin(capture, claimed):
    case, summary, raw = capture
    case["transfer_bytes"] = 12288
    a, b = [raw[k]["transfers"] for k in ("begin", "end")]
    a["transfer_bytes"] = b["transfer_bytes"] = case["transfer_bytes"]
    gpio8_worker_totals(raw)
    assert grade(case, summary)["rankable"]
    for u in (a, b):
        record_short_completion(u, 10)
    record_short_completion(b, 8192)
    b["in_bytes"] += claimed - 8192
    # Changing the warmup by a byte always leaves a possible end snapshot.
    allowed = range(8192, 12288)
    assert any(10 + claimed - w in allowed for w in range(8, 16))
    result = outcome(
        f"top-{claimed}",
        capture,
        "PASS" if claimed in allowed else "FAIL",
        begin=a,
        end=b,
    )
    assert result["failures"] == (
        [] if claimed in allowed else ["USB completion interval"]
    )


STATUS = {
    "clean": "PASS",
    "lag": "PASS",
    "lead": "PASS",
    "queued": "PASS",
    "queued-sparse": "PASS",
    "queued-over": "FAIL",
    "queued-over-sparse": "FAIL",
    "prefix": "FAIL",
    "production-only": "FAIL",
    "raw-framing": "FAIL",
    "wire-only": "FAIL",
    "adc-layout": "PASS",
    "adc-begin": "FAIL",
    "adc-end": "FAIL",
    "adc-stop": "FAIL",
    "missing-stop": "UNVERIFIED",
}


def status_change(raw, name):
    end = raw["end"]
    s = end["status"]
    r = end["reader"]
    n = s["gpio_frames_produced"]
    assert n == r["gpio_frames_received"]
    assert n * FULL == r["gpio_items_received"] == s["gpio_items_produced"]
    assert (
        n * (FULL + OVERHEAD)
        == r["gpio_wire_bytes_received"]
        == s["gpio_wire_bytes_transmitted"]
    )
    if name == "lead":
        s.update(raw["final_status"])
        s["state"] = v3.DeviceState.RUNNING
    elif name == "lag":
        s["gpio_frames_produced"] -= 1
        s["gpio_items_produced"] -= FULL
        set_release(s, "gpio", n - 1, (n - 1) * FULL, (n - 1) * FULL)
    elif name.startswith("queued"):
        # RAW8 gives one transmitted item per encoded byte, even when the
        # optional running logical field is absent. One pending frame.
        encoded = (n - 1) * FULL - int("over" in name)
        set_release(s, "gpio", n - 1, encoded, encoded)
        if name.endswith("sparse"):
            del s["gpio_logical_bytes_transmitted"]
        frames, rem = divmod(s["gpio_wire_bytes_transmitted"] - encoded, OVERHEAD)
        assert not rem and n - frames == 1
        assert (s["gpio_items_produced"] - encoded > FULL) == ("over" in name)
    elif name == "prefix":
        # Equal counts of released and dispatched frames identify the same
        # lossless prefix, independent of the times of the two observations.
        s["gpio_items_produced"] -= 1
        set_release(s, "gpio", n, n * FULL - 1, n * FULL - 1)
        assert s["gpio_wire_bytes_transmitted"] == r["gpio_wire_bytes_received"] - 1
        assert s["gpio_items_produced"] == r["gpio_items_received"] - 1
    elif name == "production-only":
        for status in raw["begin"]["status"], s:
            for field in ("logical", "encoded", "wire"):
                del status[f"gpio_{field}_bytes_transmitted"]
        s["gpio_items_produced"] -= 1
    elif name == "raw-framing":
        s["gpio_encoded_bytes_transmitted"] -= 1
        s["gpio_wire_bytes_transmitted"] -= 1
    elif name == "wire-only":
        s["gpio_wire_bytes_transmitted"] += 1
    elif name.startswith("adc-"):
        for status in (raw["begin"]["status"], s, raw["final_status"]):
            status.update(
                adc_items_per_frame=1008,
                adc_max_frame_bytes=4092,
                adc_retention_ticks=1008,
            )
        if name == "adc-begin":
            raw["begin"]["status"]["adc_codec_completed"] = 1
        elif name == "adc-end":
            set_release(s, "adc", 1, 4, 4)
        elif name == "adc-stop":
            raw["final_status"]["adc_wire_bytes_transmitted"] = 60
    elif name == "missing-stop":
        del raw["final_status"]["gpio_encoded_bytes_transmitted"]
    else:
        assert name == "clean"


@pytest.mark.parametrize("name", STATUS)
def test_status(capture, name):
    raw = capture[2]
    gpio8_worker_totals(raw)
    assert grade(*capture[:2])["rankable"]
    r = raw["end"]["reader"]
    assert (
        r["gpio_frames_received"],
        r["gpio_items_received"],
        r["gpio_wire_bytes_received"],
    ) == (29761, 119996352, 121782012)
    status_change(raw, name)
    outcome(
        name,
        capture,
        STATUS[name],
        begin=raw["begin"]["status"],
        end=raw["end"]["status"],
        reader=raw["end"]["reader"],
        final=raw["final_status"],
    )


@pytest.mark.parametrize(
    "name", [*STATUS, "usb-23", "usb-24", "usb-46", "usb-47", "repeat"]
)
def test_regrade(capture, name):
    # Grade first. Only mutate the independent summaries, so the stored
    # candidate rows presented to series() still claim PASS.
    control, base = campaign(capture)
    rows, summaries = campaign(
        capture, lambda c, s, r: gpio8_worker_totals(r), experiment="gpio8"
    )
    before = deepcopy(rows)
    assert all(r["delivery"] == "PASS" and r["rankable"] for r in rows)
    expected = []
    seen = []
    for row in rows:
        case = row["case"]
        summary = summaries[row["case_id"], row["attempt"]]
        raw = summary["evidence"][0]["raw"]
        if name.startswith("usb-"):
            ok = histogram(raw, int(name.split("-")[1]))
            expected.append("PASS" if ok else "FAIL")
        elif name == "repeat":
            bad = (case["duration"], case["repetition"]) == (60, 2)
            assert histogram(raw, 47 if bad else 46) is (not bad)
            expected.append("FAIL" if bad else "PASS")
        else:
            status_change(raw, name)
            expected.append(STATUS[name])
        seen.append(ranking.assess(row, summary))
        log(
            name + "-input",
            duration=case["duration"],
            rep=case["repetition"],
            end=raw["end"]["status"],
            transfers=raw["end"]["transfers"],
            reader=raw["end"]["reader"],
            exclusions=seen[-1]["exclusions"],
        )
    groups, pairs = ranking.series(control + rows, base | summaries)
    assert before == rows and len(pairs) == 4
    arms = {g["profile"]["experiment"]: g for g in groups}
    assert arms["control"]["bounds_hz"]["confirmed_600s"] == 8000000
    group = arms["gpio8"]
    bounds = [group["bounds_hz"][k] for k in ("screened", "repeated", "confirmed_600s")]
    deltas = sum(p["last_minus_first"] is not None for p in pairs)
    actual = [a["delivery"] for a in seen]
    log(
        "regrade-" + name,
        stored=["PASS"] * 4,
        expected=expected,
        actual=actual,
        bounds=bounds,
        deltas=deltas,
    )
    assert actual == expected
    assert all(bool(a["metrics"]) == (v == "PASS") for a, v in zip(seen, expected))
    if name == "repeat":
        assert bounds == [8000000, None, None] and deltas == 3
        [bad_pair] = [p for p in pairs if p["last_minus_first"] is None]
        assert {"arm": "gpio8", "attempt": rows[2]["attempt"]} in bad_pair["arms"]
    elif expected[0] == "PASS":
        assert bounds == [8000000] * 3 and deltas == 4
    else:
        assert bounds == [None] * 3 and deltas == 0
        for window in group["rates"][8000000]["windows"].values():
            assert window["excluded"] == len(window["attempts"])
            assert not window["statistics"] and window["verdict"] == expected[0]


@pytest.mark.parametrize(
    "path,bad",
    [
        ("end.reader.gpio_frames_received", 1),
        ("begin.reader.gpio_wire_bytes_received", -1),
        ("end.reader.gpio_items_received", 1),
        ("end.reader.gpio_decoded_bytes_received", 0),
        ("end.reader.queued_blocks", 0),
        ("end.streams.gpio.index", 200_000_000),
        ("end.streams.gpio.tick", 1),
        ("end.streams.gpio.consumed", 1),
        ("begin.reader.adc_items_received", 1),
        ("begin.status.gpio_frames_produced", 1_000_000),
        ("begin.reader.boundary_blocks_discarded", 1),
        ("end.cpu_ns", "7500000000"),
        ("begin.throttled_periods", False),
        ("end.throttled_periods", 0.5),
        ("final_status.state", True),
        ("final_status.gpio_max_frame_bytes", 1),
        ("final_status.gpio_items_per_frame", 0),
        ("final_status.gpio_logical_bytes_transmitted", 42),
        ("final_status.gpio_encoded_bytes_transmitted", 42),
        ("final_status.gpio_wire_bytes_transmitted", 42),
        ("final_reader.gpio_wire_bytes_received", 1),
        ("final_reader.stale_blocks_discarded", 1),
    ],
)
def test_impossible_worker_counters(capture, path, bad):
    case, summary, raw = capture
    *parents, key = path.split(".")
    for name in parents:
        raw = raw[name]
    raw[key] = bad
    assert grade(case, summary)["delivery"] == "FAIL"


WORKER_FAULTS = (
    "flat-reader",
    "flat-production",
    "over-completion",
    "parser-frames",
    "parser-bytes",
    "wire-under-encoded",
    "adc-loss",
    "wrong-diagnostic",
    "invalid-diagnostic",
)
READER_CONTRADICTIONS = (
    "production",
    "aggregate",
    "discard",
    "queue",
    "frame-regression",
    "status-capacity",
    "usb-total",
    *WORKER_FAULTS,
)


def test_consistent_worker_totals(capture):
    case, summary, raw = capture
    complete_worker_totals(raw)
    raw["end"]["transfers"]["in_bytes"] -= 16  # Read-ahead need not stay constant.
    assert grade(case, summary)["rankable"]


@pytest.mark.parametrize("fault", ["begin-capacity", "generation", "usb-regression"])
def test_running_worker_totals(capture, fault):
    case, summary, raw = capture
    complete_worker_totals(raw)
    begin, end = raw["begin"], raw["end"]
    if fault == "begin-capacity":
        begin["status"]["gpio_items_produced"] += 1
    elif fault == "generation":
        end["transfers"]["generation"] += 1
    else:
        begin["transfers"]["in_bytes"] = end["transfers"]["in_bytes"] + 1
    assert grade(case, summary)["delivery"] == "FAIL"


def test_gpio8_worker_totals(capture):
    case, summary, raw = capture
    gpio8_worker_totals(raw)
    assert grade(case, summary)["rankable"]


def test_single_dispatch_in_flight(capture):
    case, summary, raw = capture
    gpio8_worker_totals(raw)
    end = raw["end"]["reader"]
    end["frames_received"] += 1
    assert grade(case, summary)["rankable"]
    end["frames_received"] += 1
    assert grade(case, summary)["delivery"] == "FAIL"


@pytest.mark.parametrize("queued", [False, True])
def test_partial_production_span(capture, queued):
    case, summary, raw = capture
    complete_worker_totals(raw)
    if queued:
        for status in raw["begin"]["status"], raw["end"]["status"]:
            frames = status["gpio_frames_produced"] - 1
            set_release(status, "gpio", frames, frames * FULL, frames * FULL)
    for reader in raw["begin"]["reader"], raw["end"]["reader"], raw["final_reader"]:
        reader["frames_received"] += 2  # Unrelated events remain in the total.
    assert grade(case, summary)["rankable"]
    # A short warmup frame cannot add room to the next interval.
    raw["begin"]["status"]["gpio_items_produced"] -= 1
    result = grade(case, summary)
    assert result["delivery"] == "FAIL"
    assert "gpio production capacity" in result["failures"]
    # Both production spans fit, but the reader saw the very same frames.
    raw["end"]["status"]["gpio_items_produced"] -= 1
    result = grade(case, summary)
    assert result["delivery"] == "FAIL" and not result["rankable"]
    assert "gpio prefix items" in result["failures"]


def test_production_before_reader(capture):
    case, summary, raw = capture
    frames = raw["begin"]["reader"]["gpio_frames_received"] - 1
    status = raw["begin"]["status"]
    status.update(gpio_frames_produced=frames, gpio_items_produced=frames * FULL)
    assert grade(case, summary)["rankable"]
    # The single intervening frame would have to hold FULL + 1 items.
    status["gpio_items_produced"] -= 1
    assert grade(case, summary)["delivery"] == "FAIL"


def test_usb_completion_span(capture):
    case, summary, raw = capture
    gpio8_worker_totals(raw)
    begin = raw["begin"]["transfers"]
    # A short warmup transfer leaves the same cumulative capacity at end.
    # The missing byte cannot arrive in an already full later transfer.
    record_short_completion(begin, case["transfer_bytes"] - 1, replace_full=True)
    assert begin["in_bytes"] >= raw["begin"]["wire_bytes"]
    result = grade(case, summary)
    assert result["delivery"] == "FAIL" and not result["rankable"]
    end = raw["end"]["transfers"]
    record_short_completion(end, case["transfer_bytes"] - 1, replace_full=True)
    assert grade(case, summary)["rankable"]


@pytest.mark.parametrize("actual,timeout", [(0, False), (1024, False), (37, True)])
def test_usb_short_read(capture, actual, timeout):
    case, summary, raw = capture
    gpio8_worker_totals(raw)
    end = raw["end"]["transfers"]
    record_short_completion(end, actual)
    end["in_timeouts"] = int(timeout)
    result = grade(case, summary)
    assert result["delivery"] == "PASS" and result["rankable"]


def test_usb_short_at_full_capacity(capture):
    case, summary, raw = capture
    gpio8_worker_totals(raw)
    assert grade(case, summary)["rankable"]
    end = raw["end"]["transfers"]
    size = end["transfer_bytes"]
    record_short_completion(end, size - 1, replace_full=True)
    end["in_bytes"] += 1
    assert end["in_bytes"] == end["in_completions"] * size
    result = grade(case, summary)
    assert result["delivery"] == "FAIL" and not result["rankable"]


@pytest.mark.parametrize("warmup,window,change", [(2, 7, 1), (3, 4, -1)])
def test_usb_length_bin_interval(capture, warmup, window, change):
    case, summary, raw = capture
    gpio8_worker_totals(raw)
    begin, end = raw["begin"]["transfers"], raw["end"]["transfers"]
    record_short_completion(begin, warmup)
    record_short_completion(end, warmup)
    record_short_completion(end, window)
    assert grade(case, summary)["rankable"]
    # The end total still fits bins 2 and 3 by changing the warmup length
    # between 2 and 3. With warmup fixed, the new 4–7 byte read cannot fit.
    end["in_bytes"] += change
    result = grade(case, summary)
    assert result["delivery"] == "FAIL" and not result["rankable"]


@pytest.mark.parametrize("actual,change", [(8192, -1), (12287, 1)])
def test_usb_short_in_full_length_bin(capture, actual, change):
    case, summary, raw = capture
    case["transfer_bytes"] = 12288
    for point in raw["begin"], raw["end"]:
        point["transfers"]["transfer_bytes"] = case["transfer_bytes"]
    gpio8_worker_totals(raw)
    end = raw["end"]["transfers"]
    record_short_completion(end, actual)
    end["in_length_bins"] = tuple(end["in_length_bins"])  # Before JSON serialization.
    assert end["in_length_bins"][-1] == end["in_completions"]
    assert grade(case, summary)["rankable"]
    end["in_bytes"] += change
    assert grade(case, summary)["delivery"] == "FAIL"


@pytest.mark.parametrize("fault", ["bin", "short", "timeout", "excess-timeouts"])
def test_usb_completion_classes_by_interval(capture, fault):
    case, summary, raw = capture
    gpio8_worker_totals(raw)
    begin, end = raw["begin"]["transfers"], raw["end"]["transfers"]
    begin["in_timeouts"] = end["in_timeouts"] = 1
    if fault == "bin":
        # One more short and one more byte are feasible, but bin 3 regresses.
        record_short_completion(begin, 4)
        record_short_completion(end, 2)
        record_short_completion(end, 3)
    elif fault == "short":
        # Even older counters without a histogram constrain the byte range.
        for t in (begin, end):
            del t["in_length_bins"]
        end["in_short_completions"] = 1
        end["in_bytes"] -= 1
        assert grade(case, summary)["rankable"]
        end["in_bytes"] += 1
    elif fault == "timeout":
        end["in_timeouts"] = 0
    else:
        added = end["in_completions"] - begin["in_completions"]
        end["in_timeouts"] += added + 1
        assert end["in_timeouts"] <= end["in_completions"]
    result = grade(case, summary)
    assert result["delivery"] == "FAIL" and not result["rankable"]


@pytest.mark.parametrize(
    "key,bad",
    [
        ("in_length_bins", {}),
        ("in_length_bins", []),
        ("in_length_bins", "invalid"),
        ("in_short_completions", True),
        ("in_timeouts", -1),
        ("in_completions", 1 << 64),
        ("transfer_bytes", 16384.0),
        ("generation", 0),
        ("generation", 65536),
    ],
)
def test_malformed_usb_counters(capture, key, bad):
    case, summary, raw = capture
    gpio8_worker_totals(raw)
    for point in raw["begin"], raw["end"]:
        point["transfers"][key] = bad
    assert grade(case, summary)["delivery"] == "FAIL"


def test_usb_histogram_shape_and_counts(capture):
    case, summary, raw = capture
    gpio8_worker_totals(raw)
    end = raw["end"]["transfers"]
    bins = end["in_length_bins"]
    for bad in (bins + [0], [False, *bins[1:]], [1, *bins[1:]]):
        end["in_length_bins"] = bad
        assert grade(case, summary)["delivery"] == "FAIL"
    raw["end"]["transfers"] = [end]
    assert grade(case, summary)["delivery"] == "FAIL"


@pytest.mark.parametrize("key", ["generation", "previous_generation"])
def test_usb_vendor_generation(capture, key):
    case, summary, raw = capture
    gpio8_worker_totals(raw)
    for point in raw["begin"], raw["end"]:
        point["transfers"]["generation"] = 65535
        point["diagnostics"].update(generation=65535, previous_generation=65534)
    assert grade(case, summary)["rankable"]
    raw["end"]["diagnostics"][key] -= 1
    assert grade(case, summary)["delivery"] == "FAIL"


def test_usb_requested_geometry(capture):
    case, summary, raw = capture
    vendor = raw["request"]["controls"]["vendor"] = raw["begin"]["transfers"].copy()
    gpio8_worker_totals(raw)
    assert grade(case, summary)["rankable"]
    vendor["transfer_bytes"] //= 2
    assert grade(case, summary)["delivery"] == "FAIL"


def test_usb_out_request_lengths(capture):
    case, summary, raw = capture
    gpio8_worker_totals(raw)
    begin, end = raw["begin"]["transfers"], raw["end"]["transfers"]
    begin.update(
        out_completions=1, out_short_completions=0, out_timeouts=0, out_bytes=9
    )
    # A full nine-byte write, then a partial write with data on timeout.
    end.update(out_completions=2, out_short_completions=1, out_timeouts=1, out_bytes=14)
    assert grade(case, summary)["rankable"]
    end["out_bytes"] = 9 + case["transfer_bytes"]
    assert grade(case, summary)["delivery"] == "FAIL"


@pytest.mark.parametrize(
    "key",
    [
        "transfer_bytes",
        "generation",
        "in_bytes",
        "in_completions",
        "in_length_bins",
        "in_short_completions",
        "in_timeouts",
    ],
)
def test_incomplete_usb_window(capture, key):
    case, summary, raw = capture
    gpio8_worker_totals(raw)
    del raw["begin"]["transfers"][key]
    result = grade(case, summary)
    assert result["delivery"] == "UNVERIFIED" and not result["rankable"]
    assert key in result["missing"]
    # Missing proof at begin cannot hide a known capacity violation at end.
    raw["end"]["transfers"]["in_bytes"] += 1
    assert grade(case, summary)["delivery"] == "FAIL"


def test_usb_missing_timeout_cannot_hide_overflow(capture):
    case, summary, raw = capture
    gpio8_worker_totals(raw)
    end = raw["end"]["transfers"]
    del end["in_timeouts"]
    end["in_bytes"] += 1
    assert grade(case, summary)["delivery"] == "FAIL"


@pytest.mark.parametrize("boundary", ["begin", "end", "final_status"])
@pytest.mark.parametrize("fault", ["raw", "inactive"])
def test_status_transmission_contradiction(capture, boundary, fault):
    case, summary, raw = capture
    gpio8_worker_totals(raw)
    assert grade(case, summary)["rankable"]
    status = (
        raw["final_status"] if boundary == "final_status" else raw[boundary]["status"]
    )
    if fault == "raw":
        assert (
            status["gpio_logical_bytes_transmitted"]
            == status["gpio_encoded_bytes_transmitted"]
        )
        status["gpio_logical_bytes_transmitted"] -= 1
    else:
        assert (
            raw["final_status"]["adc_items_produced"]
            == raw["final_reader"]["adc_items_received"]
            == 0
        )
        status.update(
            adc_logical_bytes_transmitted=4,
            adc_encoded_bytes_transmitted=4,
            adc_wire_bytes_transmitted=4 + OVERHEAD,
        )
    result = grade(case, summary)
    assert result["delivery"] == "FAIL" and not result["rankable"]


@pytest.mark.parametrize("evidence", ["legacy", "consistent", "before-production"])
def test_status_transmission_lag(capture, evidence):
    case, summary, raw = capture
    if evidence == "legacy":
        # No completion histogram, running transmission counters or diagnostics.
        complete_worker_totals(raw)
    else:
        gpio8_worker_totals(raw)
        # Inactive layout metadata is not ADC activity.
        raw["final_status"].update(
            adc_items_per_frame=FULL // 4, adc_max_frame_bytes=FULL + OVERHEAD
        )
    # STATUS predates its reader snapshot by a full frame. STOP accounts
    # for that frame and the partial tail.
    status = raw["end"]["status"]
    status["gpio_frames_produced"] -= 1
    status["gpio_items_produced"] -= FULL
    if evidence == "consistent":
        status["gpio_logical_bytes_transmitted"] -= FULL
        status["gpio_encoded_bytes_transmitted"] -= FULL
        status["gpio_wire_bytes_transmitted"] -= FULL + OVERHEAD
    result = grade(case, summary)
    if evidence == "before-production":
        # The RAW totals agree but include a frame not yet produced.
        assert result["delivery"] == "FAIL" and not result["rankable"]
    else:
        assert result["delivery"] == "PASS" and result["rankable"]


def contradict_worker(raw, fault):
    gpio8_worker_totals(raw)
    end = raw["end"]
    status = end["status"]
    if fault == "flat-reader":
        # One data frame and two replies arrive through STOP.
        end["reader"]["frames_received"] = raw["final_reader"]["frames_received"]
    elif fault == "flat-production":
        # A partial frame of new items, but no new frames.
        status["gpio_frames_produced"] = raw["final_status"]["gpio_frames_produced"]
    elif fault == "over-completion":
        end["transfers"]["in_bytes"] += 1
    elif fault == "parser-frames":
        raw["final_parser"]["frames_decoded"] = 0
    elif fault == "parser-bytes":
        raw["final_parser"]["bytes_received"] = 1
    elif fault == "wire-under-encoded":
        status["gpio_wire_bytes_transmitted"] = (
            status["gpio_encoded_bytes_transmitted"] - 1
        )
    elif fault == "adc-loss":
        raw["final_status"].update(
            adc_frames_produced=1,
            adc_items_produced=FULL // 4,
            adc_frames_dropped=1,
            adc_items_dropped=FULL // 4,
        )
    elif fault == "wrong-diagnostic":
        end["diagnostics"]["run_id"] += 1
    else:
        assert fault == "invalid-diagnostic"
        end["diagnostics"]["run_valid"] = 0


def contradict_reader(raw, fault):
    if fault in WORKER_FAULTS:
        return contradict_worker(raw, fault)
    if fault == "production":
        # STATUS can lag its own snapshot, but the end cannot predate
        # frames already dispatched by the reader at the beginning.
        for key in ("begin", "end"):
            raw[key]["status"].update(gpio_frames_produced=1, gpio_items_produced=FULL)
        assert raw["begin"]["reader"]["gpio_frames_received"] > 1
    elif fault == "aggregate":
        raw["final_reader"]["frames_received"] = 1
    elif fault == "discard":
        raw["final_reader"]["gpio_boundary_blocks_discarded"] = 1
    elif fault == "queue":
        raw["request"]["controls"]["native"]["max_buffered_blocks"] = 64
        end = raw["end"]
        end["reader"].update(queued_blocks=65, block_queue_high_water=64)
        gpio = end["streams"]["gpio"]
        index = gpio["items"] - 65 * FULL
        gpio.update(index=index, tick=index, consumed=index)
    else:
        complete_worker_totals(raw)
        begin, end = raw["begin"], raw["end"]
        if fault == "frame-regression":
            end["reader"]["frames_received"] = (
                raw["final_reader"]["frames_received"] + 1
            )
        elif fault == "status-capacity":
            end["status"]["gpio_frames_produced"] = begin["status"][
                "gpio_frames_produced"
            ]
        else:
            assert fault == "usb-total"
            end["transfers"]["in_bytes"] = begin["transfers"]["in_bytes"] + 1


@pytest.mark.parametrize("fault", READER_CONTRADICTIONS)
def test_reader_contradictions(capture, fault):
    case, summary, raw = capture
    assert grade(case, summary)["rankable"]
    contradict_reader(raw, fault)
    result = grade(case, summary)
    assert result["delivery"] == "FAIL" and not result["rankable"]


def test_status_can_lag_current_reader_but_not_previous_reader(capture):
    case, summary, raw = capture
    before = raw["begin"]["reader"]
    raw["begin"]["status"].update(gpio_frames_produced=1, gpio_items_produced=FULL)
    end = raw["end"]["status"]
    end.update(
        gpio_frames_produced=before["gpio_frames_received"],
        gpio_items_produced=before["gpio_items_received"],
    )
    assert grade(case, summary)["rankable"]
    end["gpio_items_produced"] -= 1
    assert grade(case, summary)["delivery"] == "FAIL"


def test_queue_and_aggregate_bounds(capture):
    case, summary, raw = capture
    raw["request"]["controls"]["native"]["max_buffered_blocks"] = 1
    end = raw["end"]["reader"]
    end["block_queue_high_water"] = 1
    final = raw["final_reader"]
    final["frames_received"] = final["gpio_frames_received"] + 1
    assert grade(case, summary)["rankable"]
    for high in (0, 2):
        end["block_queue_high_water"] = high
        assert grade(case, summary)["delivery"] == "FAIL"


def test_usb_read_can_span_a_snapshot(capture):
    case, summary, raw = capture
    # A read can already include data that has not been dispatched. Its
    # completion shrinks the difference between total and data-only bytes.
    raw["status_latency"] = {"count": 1}
    begin, end = raw["begin"], raw["end"]
    begin["reader"]["bytes_read"] = begin["wire_bytes"] = begin["wire_bytes"] + 2000
    end["reader"]["bytes_read"] = end["wire_bytes"] = end["wire_bytes"] + 123
    assert grade(case, summary)["delivery"] == "PASS"
    end["reader"]["bytes_read"] = end["wire_bytes"] = begin["wire_bytes"] + 1
    assert grade(case, summary)["delivery"] == "FAIL"


def test_stop_can_poll_until_drained(capture):
    case, summary, raw = capture
    raw["begin"]["reader"]["responses_matched"] = 7
    raw["end"]["reader"]["responses_matched"] = 8
    raw["final_reader"]["responses_matched"] = 12
    raw["final_reader"]["bytes_read"] += 2 * STATUS_BYTES
    assert grade(case, summary)["delivery"] == "PASS"
    raw["final_reader"]["responses_matched"] = 9
    assert grade(case, summary)["delivery"] == "FAIL"


def test_read_count_cannot_regress_through_stop(capture):
    case, summary, raw = capture
    raw["end"]["wire_bytes"] = raw["final_reader"]["bytes_read"] + 1
    raw["end"]["reader"]["bytes_read"] = raw["end"]["wire_bytes"]
    assert grade(case, summary)["delivery"] == "FAIL"


def worker_case(capture, cell, settings_hex, *, experiment="control", tail=None):
    case, summary, raw = capture
    case.update(cell=cell, settings_hex=settings_hex, experiment=experiment)
    row = summary["evidence"][0]
    row["case"] = cell
    sample = fixture(case, "worker")["evidence"][0]["raw"]
    sample["board"] = raw["board"]
    raw.update(sample)
    if tail is not None:
        gpio = raw["final_decoded"]["gpio"]
        gpio["items"] = (gpio["frames"] - 1) * FULL + tail
    reader_snapshots(case, raw)
    return grade(case, summary)


def change_final_payload(raw, stream, adjustment):
    # Keep both ends and the aggregate consistent, isolating the codec rule.
    raw["final_reader"]["bytes_read"] += adjustment
    raw["final_reader"][stream + "_wire_bytes_received"] += adjustment
    raw["final_status"][stream + "_wire_bytes_transmitted"] += adjustment
    raw["final_status"][stream + "_encoded_bytes_transmitted"] += adjustment


@pytest.mark.parametrize("width", [8, 16])
@pytest.mark.parametrize("codecs", ["raw", "compressed"])
def test_combined_reader_and_adc_pairs(capture, width, codecs):
    case, summary, raw = capture
    cell = dict(
        cases.DEFAULT_CELL,
        streams="combined",
        rate_profile=0,
        gpio_rate_hz=4_000_000,
        codecs=codecs,
        width=width,
    )
    settings = case_settings(cell)
    g = worker_case(capture, cell, settings.to_bytes().hex())
    assert g["rankable"] and g["delivery"] == "PASS"
    assert g["metrics"]["logical_MB_s"] == pytest.approx(
        (g["metrics"]["gpio_items"] * (width // 8) + 4 * g["metrics"]["adc_items"])
        / 1e7
    )
    a = raw["begin"]["streams"]["adc"]
    assert a["tick"] == a["index"] * 8
    a["index"] -= FULL // 4
    a["tick"] -= 8 * (FULL // 4)
    raw["begin"]["reader"]["queued_blocks"] += 1
    assert grade(case, summary)["delivery"] == "PASS"
    wire = raw["end"]["reader"].pop("adc_wire_bytes_received")
    assert grade(case, summary)["delivery"] == "UNVERIFIED"
    raw["end"]["reader"]["adc_wire_bytes_received"] = wire
    change_final_payload(raw, "adc", -1)
    assert grade(case, summary)["delivery"] == "FAIL"


def test_status_queued_frame_capacity(capture):
    case, summary, raw = capture
    gpio8_worker_totals(raw)
    status = raw["end"]["status"]
    frames = status["gpio_frames_produced"] - 1
    # One queued frame and the newly produced short tail can leave in drain.
    logical = frames * FULL
    set_release(status, "gpio", frames, logical, logical)
    assert grade(case, summary)["rankable"]
    # Both release intervals still fit, but the queued frame would need
    # FULL + 1 items at the end of the window.
    set_release(status, "gpio", frames, logical - 1, logical - 1)
    assert grade(case, summary)["delivery"] == "FAIL"


def test_status_release_after_prior_reader(capture):
    case, summary, raw = capture
    gpio8_worker_totals(raw)
    before = raw["begin"]["status"]
    end = raw["end"]["status"]
    for status in (before, end):
        frames = before["gpio_frames_produced"] - 1
        set_release(status, "gpio", frames, frames * FULL, frames * FULL)
    # Both releases agree. The end STATUS still predates a frame the
    # reader had already dispatched at begin.
    assert grade(case, summary)["delivery"] == "FAIL"


@pytest.mark.parametrize("bad", [False, -1, 1.0, "1", 1 << 64])
def test_status_release_counter(capture, bad):
    case, summary, raw = capture
    gpio8_worker_totals(raw)
    raw["begin"]["status"]["gpio_logical_bytes_transmitted"] = bad
    assert grade(case, summary)["delivery"] == "FAIL"


@pytest.mark.parametrize("omit", ["wire", "encoded", "logical"])
def test_status_partial_release(capture, omit):
    case, summary, raw = capture
    gpio8_worker_totals(raw)
    status = raw["end"]["status"]
    del status[f"gpio_{omit}_bytes_transmitted"]
    before = status.copy()
    assert grade(case, summary)["rankable"] and status == before
    # Missing running diagnostics must not hide a provable contradiction.
    if omit == "logical":
        # Every produced frame has been released. RAW must carry every item.
        status["gpio_encoded_bytes_transmitted"] -= 1
        status["gpio_wire_bytes_transmitted"] -= 1
    else:
        status["gpio_logical_bytes_transmitted"] -= 1
    assert grade(case, summary)["delivery"] == "FAIL"


def combined_capture(capture, codecs, *, width=8, rate=4, adc=None):
    if adc is None:
        adc = int(codecs == "compressed")
    cell = plan_cell(rate, width, "combined", codecs, adc)
    assert worker_case(capture, cell, cases.settings_for(cell).to_bytes().hex())[
        "rankable"
    ]
    return capture


@pytest.mark.parametrize(
    "rate,codecs,adc,pairs,samples,verdict",
    [
        # Frozen 53a3126 finals remain gradable independently of new admissions.
        (4, "raw", 0, 65_012_714, 260_050_131, "FAIL"),
        (4, "raw", 1, 65_013_823, 260_048_031, "FAIL"),
        (4, "compressed", 0, 65_010_781, 260_042_459, "FAIL"),
        (4, "compressed", 1, 65_009_929, 260_039_012, "FAIL"),
        (2, "raw", 0, 65_011_766, 130_023_531, "PASS"),
        (2, "raw", 1, 65_013_058, 130_026_116, "PASS"),
        (2, "compressed", 0, 65_011_421, 130_022_842, "PASS"),
        (2, "compressed", 1, 65_009_541, 130_019_081, "PASS"),
        (1, "raw", 0, 65_016_551, 65_016_551, "PASS"),
        (4, "raw", 0, 65_000_000, 260_000_001, "FAIL"),
        (4, "raw", 0, 65_000_000, 260_000_000, "PASS"),
        (4, "raw", 0, 65_000_000, 259_999_997, "PASS"),
        (4, "raw", 0, 65_000_000, 259_999_996, "FAIL"),
    ],
)
def test_shared_clock_stop_counts(capture, rate, codecs, adc, pairs, samples, verdict):
    case, summary, raw = combined_capture(capture, codecs, rate=rate, adc=adc)
    reader_snapshots(case, raw, combined_items=(pairs, samples))
    assert raw["stop_tail_items"] == {"adc": 0, "gpio": 0}
    assert raw["final_status"]["adc_items_produced"] == pairs
    assert raw["final_status"]["gpio_items_produced"] == samples
    result = grade(case, summary)
    assert result["delivery"] == verdict
    assert result["rankable"] == (verdict == "PASS")
    if verdict == "FAIL":
        (reason,) = result["failures"]
        assert "shared-clock" in reason and f"r={rate * pairs - samples}" in reason


@pytest.mark.parametrize(
    "rate,produced_gpio,pairs,samples,mismatch",
    [
        (4, 60_000_032, 15_000_032, 60_000_128, "gpio_samples_captured"),
        (4, 60_000_032, 65_000_000, 260_000_000, "adc_pairs_captured"),
        (1, 15_000_032, 15_000_033, 15_000_033, "adc_pairs_captured"),
    ],
)
def test_shared_clock_zero_tail_production(
    capture, rate, produced_gpio, pairs, samples, mismatch
):
    case, summary, raw = combined_capture(capture, "raw", rate=rate)
    reader_snapshots(case, raw, combined_items=(15_000_032, produced_gpio))
    raw["stop_counters"].update(adc_pairs_captured=pairs, gpio_samples_captured=samples)
    assert 0 <= rate * pairs - samples < rate
    result = grade(case, summary)
    assert result["delivery"] == "FAIL" and not result["rankable"]
    (reason,) = result["failures"]
    assert mismatch in reason


@pytest.mark.parametrize(
    "adc_tail,gpio_tail,mismatch",
    [
        (847, 3387, None),
        (0, 3387, "adc_pairs_captured"),
        (847, 0, "gpio_samples_captured"),
    ],
)
def test_shared_clock_partial_stop(capture, adc_tail, gpio_tail, mismatch):
    case, summary, raw = combined_capture(capture, "compressed")
    pairs, samples = 64_497 * 1008, 64_497 * 4032
    reader_snapshots(case, raw, combined_items=(pairs, samples))
    # Keep r=1 even when one stream no longer accounts for its tail.
    raw["stop_tail_items"].update(adc=adc_tail, gpio=gpio_tail)
    raw["stop_counters"].update(
        adc_pairs_captured=65_013_823,
        adc_items_generated=pairs,
        adc_pairs_delivered=pairs,
        adc_pairs_transmitted=pairs,
        adc_raw_pairs_lost=adc_tail,
        adc_items_dropped=adc_tail,
        adc_incomplete_buffers=int(bool(adc_tail)),
        adc_incomplete_conversions=0,
        adc_completion_mismatches=0,
        adc_overwritten_conversions=0,
        adc_raw_drop_pairs_projected=0,
        adc_stop_errors=0,
        gpio_samples_captured=260_055_291,
        gpio_items_generated=samples,
        gpio_samples_delivered=samples,
        gpio_samples_transmitted=samples,
        gpio_raw_samples_lost=gpio_tail,
        gpio_items_dropped=gpio_tail,
        gpio_raw_drop_samples_projected=0,
        gpio_packer_drop_samples_projected=0,
        gpio_stop_errors=0,
    )
    result = grade(case, summary)
    if mismatch is None:
        assert result["delivery"] == "PASS" and result["rankable"]
    else:
        assert result["delivery"] == "FAIL" and not result["rankable"]
        (reason,) = result["failures"]
        assert mismatch in reason


@pytest.mark.parametrize(
    "record,key",
    [
        ("final_status", "adc_items_produced"),
        ("final_status", "gpio_items_produced"),
        ("stop_tail_items", "adc"),
        ("stop_tail_items", "gpio"),
        ("stop_counters", "gpio_packer_samples_dropped"),
    ],
)
@pytest.mark.parametrize("bad", [None, False, -1, 0.0, "0", 1 << 64])
def test_shared_clock_requires_production_terms(capture, record, key, bad):
    case, summary, raw = combined_capture(capture, "raw", width=16)
    if bad is None:
        del raw[record][key]
    else:
        raw[record][key] = bad
    result = grade(case, summary)
    assert result["delivery"] == "FAIL" and not result["rankable"]
    assert any(
        "shared-clock" in reason and key in reason for reason in result["failures"]
    )


@pytest.mark.parametrize("key", ["adc_pairs_captured", "gpio_samples_captured"])
@pytest.mark.parametrize("bad", [None, False, -1, 0, 1.0, "1", 1 << 64])
def test_shared_clock_requires_hardware_counters(capture, key, bad):
    case, summary, raw = combined_capture(capture, "raw", width=16)
    counters = raw["stop_counters"]
    if bad is None:
        del counters[key]
    else:
        counters[key] = bad
    result = grade(case, summary)
    assert result["delivery"] == "FAIL" and not result["rankable"]
    assert key in result["failures"][0]


def test_shared_clock_zero_counters_only_in_simulation(capture):
    case, summary, raw = combined_capture(capture, "raw")
    zeros = {"adc_pairs_captured": 0, "gpio_samples_captured": 0}
    raw["stop_counters"].update(zeros)
    assert grade(case, summary)["delivery"] == "FAIL"
    simulated = fixture(case, "no hardware counts")
    simulated["evidence"][0]["raw"]["stop_counters"].update(zeros)
    result = grade(case, simulated)
    assert result["fixture_check"] == "PASS" and result["delivery"] == "UNVERIFIED"


@pytest.mark.parametrize(
    "codecs,stream", [("raw", "gpio"), ("compressed", "gpio"), ("compressed", "adc")]
)
@pytest.mark.parametrize("omit_frames", [False, True])
def test_nonfinal_production(capture, codecs, stream, omit_frames):
    case, summary, raw = capture
    if codecs == "compressed":
        combined_capture(capture, codecs)
    # At 4 MS/s one GPIO8 frame spans the same time as one ADC frame.
    # Insert a full frame per stream before the short drained tail.
    final = raw["final_status"]
    capacity = final[stream + "_items_per_frame"]
    totals = raw["final_decoded"][stream]
    for name, data in raw["final_decoded"].items():
        data["items"] += final[name + "_items_per_frame"]
    reader_snapshots(case, raw)
    if codecs == "raw":
        gpio8_worker_totals(raw)
        assert totals == {"frames": 29763, "items": 120004064}
    assert grade(case, summary)["rankable"]

    end = raw["end"]["status"]
    frames = totals["frames"] - 1
    assert frames * capacity < totals["items"] < (frames + 1) * capacity
    for n, items in ((frames + 1, totals["items"]), (frames, frames * capacity)):
        end[stream + "_frames_produced"] = n
        end[stream + "_items_produced"] = items
        assert grade(case, summary)["rankable"]

    # Both increments fit, but the second frame proves the first was full.
    if omit_frames:
        del end[stream + "_frames_produced"]
        assert grade(case, summary)["rankable"]
    end[stream + "_items_produced"] -= 1
    result = grade(case, summary)
    assert (result["delivery"], result["rankable"]) == ("FAIL", False)
    assert stream + " prefix items" in result["failures"]


@pytest.mark.parametrize(
    "width,feasible,impossible",
    [(8, (63, 123, 126, 129), 127), (16, (64, 124, 128, 132), 130)],
)
def test_sparse_wire_alignment(capture, width, feasible, impossible):
    case, summary, raw = combined_capture(capture, "compressed", width=width)
    status = raw["begin"]["status"]
    for wire in feasible:
        status["gpio_wire_bytes_transmitted"] = wire
        before = status.copy()
        assert grade(case, summary)["rankable"] and status == before

    # One or two full frames could fit by size, but neither payload aligns.
    status["gpio_wire_bytes_transmitted"] = impossible
    result = grade(case, summary)
    assert (result["delivery"], result["rankable"]) == ("FAIL", False)
    assert "gpio transmitted framing" in result["failures"]


def test_sparse_wire_observed_prefix(capture):
    case, summary, raw = combined_capture(capture, "compressed")
    begin = raw["begin"]
    wire = begin["reader"]["gpio_wire_bytes_received"]
    # All three totals align, but no whole frame can bridge a three-byte gap.
    for delta in (63, 0):
        begin["status"]["gpio_wire_bytes_transmitted"] = wire - delta
        assert grade(case, summary)["rankable"]
    begin["status"]["gpio_wire_bytes_transmitted"] = wire - 3
    result = grade(case, summary)
    assert (result["delivery"], result["rankable"]) == ("FAIL", False)
    assert "gpio transmitted framing" in result["failures"]


def test_two_sparse_wire_prefixes(capture):
    case, summary, raw = combined_capture(capture, "compressed")
    key = "gpio_wire_bytes_transmitted"
    wire = raw["begin"]["reader"]["gpio_wire_bytes_received"]
    # Each STATUS could be one or two frames ahead of the begin reader.
    # The releases must also agree with each other.
    raw["begin"]["status"][key] = wire + 126
    end = raw["end"]["status"]
    for delta in (126, 189):
        end[key] = wire + delta
        assert grade(case, summary)["rankable"]
    end[key] = wire + 129
    result = grade(case, summary)
    assert (result["delivery"], result["rankable"]) == ("FAIL", False)
    assert "gpio transmitted framing" in result["failures"]


def test_sparse_wire_codec_limits(capture):
    case, summary, raw = combined_capture(capture, "compressed")
    status = raw["begin"]["status"]
    status.update(gpio_wire_bytes_transmitted=126, gpio_codec_completed=2)
    # One RLE release and one queued RAW frame fit. Two RAW frames do not.
    status["gpio_codec_raw"] = 1
    assert grade(case, summary)["rankable"]
    status["gpio_codec_raw"] = 2
    result = grade(case, summary)
    assert (result["delivery"], result["rankable"]) == ("FAIL", False)
    assert "gpio transmitted framing" in result["failures"]


@pytest.mark.parametrize("width", [8, 4])
def test_sparse_wire_status(capture, width):
    case, summary, raw = capture
    if width == 8:
        combined_capture(capture, "compressed")
    else:
        cell = dict(cases.DEFAULT_CELL, width=4)
        settings = cases.settings_for(cell).to_bytes().hex()
        result = worker_case(capture, cell, settings, experiment="gpio4", tail=1)
        assert result["rankable"]
    status = raw["begin"]["status"]
    key = "gpio_wire_bytes_transmitted"
    # Later frames prove that the first was full. A constant RLE page
    # uses one three-byte record and a packed page has a fixed length.
    first = OVERHEAD + (3 if width == 8 else FULL // 2)
    for wire in (0, first, raw["begin"]["reader"]["gpio_wire_bytes_received"]):
        status[key] = wire
        before = status.copy()
        assert grade(case, summary)["rankable"] and status == before
    for wire in (1, first - 1, first + 1):
        status[key] = wire
        result = grade(case, summary)
        assert result["delivery"] == "FAIL" and not result["rankable"]
    # The last release can include the actual short STOP tail.
    del status[key]
    raw["end"]["status"][key] = raw["final_status"][key]
    assert grade(case, summary)["rankable"]


@pytest.mark.parametrize(
    "width,wire,produced,valid",
    [
        # Without a later frame, one item can be a RAW fallback or a packed nibble.
        (8, 0, 0, True),
        (8, OVERHEAD, None, False),
        (8, OVERHEAD + 1, None, True),
        (8, OVERHEAD + 2, None, True),
        (4, 0, 0, True),
        (4, OVERHEAD, None, False),
        (4, OVERHEAD + 1, None, True),
        (4, OVERHEAD + 2, None, True),
        (16, OVERHEAD + 1, None, False),
        (16, OVERHEAD + 2, None, True),
        # A RAW tail need only align to the sample width.
        (8, 127, None, True),
        (16, 129, None, False),
        (16, 130, None, True),
        # Two full packed frames, then the gap before the smallest third.
        (4, 2 * (OVERHEAD + FULL // 2), None, True),
        (4, 2 * (OVERHEAD + FULL // 2) + OVERHEAD, None, False),
        (4, 2 * (OVERHEAD + FULL // 2) + OVERHEAD + 1, None, True),
        (4, 2 * (OVERHEAD + FULL // 2) + OVERHEAD + 1, 2, False),
        (8, OVERHEAD + FULL + 3, None, True),
        (8, OVERHEAD + FULL + 3, 1, False),
    ],
)
def test_sparse_wire_frame_bounds(width, wire, produced, valid):
    cell = dict(
        cases.DEFAULT_CELL, width=width, codecs="raw" if width == 4 else "compressed"
    )
    status = {"gpio_wire_bytes_transmitted": wire}
    if produced is not None:
        status["gpio_frames_produced"] = produced
    failures = []
    capacity = FULL // (2 if width == 16 else 1)
    check_transmissions(
        {"cell": cell}, "gpio", capacity, [status], [], dict.get, failures
    )
    assert failures == ([] if valid else ["gpio transmitted framing"])


@pytest.mark.parametrize("codecs", ["raw", "compressed"])
@pytest.mark.parametrize("fault", ["half-pair", "length"])
def test_status_adc_release(capture, codecs, fault):
    case, summary, raw = combined_capture(capture, codecs)
    status = raw["begin"]["status"]
    pairs = FULL // 4
    status.update(adc_frames_produced=1, adc_items_produced=pairs)
    encoded = pairs * (3 if codecs == "compressed" else 4)
    set_release(status, "adc", 1, FULL, encoded)
    assert grade(case, summary)["rankable"]
    if fault == "half-pair":
        status["adc_logical_bytes_transmitted"] -= 2
    else:
        set_release(status, "adc", 1, FULL, encoded - 1)
    assert grade(case, summary)["delivery"] == "FAIL"


@pytest.mark.parametrize("encoded", [3, FULL])
def test_status_rle_release(capture, encoded):
    case, summary, raw = combined_capture(capture, "compressed")
    status = raw["begin"]["status"]
    # One RLE frame and one RAW fallback are ready. Either can be first.
    status.update(
        gpio_frames_produced=2,
        gpio_items_produced=2 * FULL,
        gpio_codec_completed=2,
        gpio_codec_raw=1,
    )
    set_release(status, "gpio", 1, FULL, encoded)
    assert grade(case, summary)["rankable"]
    # An all-RAW or all-RLE pair cannot hide a conflicting first frame.
    status["gpio_codec_raw"] = 2 if encoded == 3 else 0
    assert grade(case, summary)["delivery"] == "FAIL"
    # With no completed frame waiting, the fallback must match this release.
    status["gpio_codec_completed"] = 1
    status["gpio_codec_raw"] = int(encoded != FULL)
    assert grade(case, summary)["delivery"] == "FAIL"
    status["gpio_codec_raw"] = int(encoded == FULL)
    assert grade(case, summary)["rankable"]
    set_release(status, "gpio", 1, FULL, encoded - 1)
    assert grade(case, summary)["delivery"] == "FAIL"


def test_status_rle_drain(capture):
    case, summary, raw = combined_capture(capture, "compressed")
    final = raw["final_status"]
    end = raw["end"]["status"]
    frames, tail = divmod(final["gpio_items_produced"], FULL)
    encoded = final["gpio_encoded_bytes_transmitted"] - tail
    end.update(gpio_frames_produced=frames, gpio_items_produced=frames * FULL)
    set_release(end, "gpio", frames, frames * FULL, encoded)
    assert grade(case, summary)["rankable"]
    # Both cumulative payloads remain possible, but the drain would now
    # spend one extra RLE record on a tail already at RAW size.
    set_release(end, "gpio", frames, frames * FULL, encoded - 3)
    assert grade(case, summary)["delivery"] == "FAIL"


@pytest.mark.parametrize(
    "key",
    [
        "adc_logical_bytes_transmitted",
        "adc_encoded_bytes_transmitted",
        "adc_wire_bytes_transmitted",
        "adc_codec_completed",
        "adc_codec_raw",
        "adc_codec_work_ticks",
        "adc_codec_deadline_drops",
        "adc_codec_resource_drops",
        "adc_dma_error_events",
        "adc_etc_error_events",
        "adc_raw_invariant_errors",
    ],
)
def test_inactive_adc_status(capture, key):
    case, summary, raw = capture
    status = raw["final_status"]
    status.update(
        adc_items_per_frame=FULL // 4,
        adc_max_frame_bytes=FULL + OVERHEAD,
        adc_retention_ticks=80_640,
    )
    status[key] = None  # Unavailable optional v3 diagnostic.
    assert grade(case, summary)["rankable"]
    status[key] = 1
    result = grade(case, summary)
    assert key in result["failures"] and not result["rankable"]


def test_inactive_adc_stream(capture):
    case, summary, raw = capture
    adc = raw["end"]["streams"]["adc"] = {"items": 0, "index": None, "tick": None}
    assert grade(case, summary)["rankable"]
    adc["items"] = 1
    assert grade(case, summary)["delivery"] == "FAIL"


def test_window_and_full_run_are_separate(capture):
    case, summary, raw = capture
    g = grade(case, summary)
    assert g["delivery"] == "PASS" and g["rankable"] and g["recovered"]
    assert g["metrics"]["gpio_items"] == 19_841 * FULL
    assert g["metrics"]["cpu_percent"] == 50
    assert g["metrics"]["logical_MB_s"] == pytest.approx(19_841 * FULL / 1e7)
    assert g["metrics"]["wire_MB_s"] == pytest.approx(
        (19_841 * (FULL + OVERHEAD) + STATUS_BYTES) / 1e7
    )
    assert g["totals"]["gpio"]["items"]["decoded"] == 120000032
    assert g["pin_values"] == g["cadence"] == "UNVERIFIED"
    raw["end"]["throttled_periods"] = 1
    assert not grade(case, summary)["rankable"]
    raw["board"]["simulated"] = True
    assert grade(case, summary)["delivery"] == "UNVERIFIED"


@pytest.mark.parametrize(
    "section,key,bad",
    [
        ("begin", "sequence_errors", 1),
        ("begin", "time_ns", 4999999999),
        ("end", "time_ns", 14999999999),
        ("end", "decoded_bytes", 120000001),
        ("usb", "negotiated_mbps", 12),
        ("stop_tail_items", "gpio", 1),
        ("stop_counters", "gpio_raw_ring_overruns", 1),
        ("final_status", "gpio_items_dropped", 1),
        ("final_status", "gpio_hardware_errors", 1),
        ("final_status", "gpio_frames_produced", 42),
        ("final_status", "transport_errors", 1),
        ("final_parser", "checksum_errors", 1),
        ("final_reader", "queued_blocks", 1),
        ("final_reader", "boundary_blocks_discarded", 1),
        ("board", "build_id", "other"),
    ],
)
def test_known_failures(capture, section, key, bad):
    case, summary, raw = capture
    raw[section][key] = bad
    assert grade(case, summary)["delivery"] == "FAIL"


@pytest.mark.parametrize(
    "section,key",
    [
        ("final_reader", "gpio_items_received"),
        ("final_parser", "checksum_errors"),
        ("final_status", "transport_errors"),
        ("stop_counters", "gpio_raw_ring_overruns"),
        ("end", "throttled_periods"),
        ("end", "reader"),
        ("end", "streams"),
    ],
)
def test_missing_counters(capture, section, key):
    case, summary, raw = capture
    del raw[section][key]
    assert grade(case, summary)["delivery"] == "UNVERIFIED"
    raw["final_decoded"]["gpio"]["frames"] -= 1
    assert grade(case, summary)["delivery"] == "FAIL"


STIMULUS_WORDS = {
    "constant": PATTERNS["constant"][:1],
    "walking": PATTERNS["walking"],
    "counter": range(256),
    "alternating": PATTERNS["alternating"],
    "long": PATTERNS["long"],
    "sparse": next(data[:1009] for name, data in signals() if name == "sparse"),
    "tie": PATTERNS["triples"],
    "dense": PATTERNS["noise"],
}


def add_reference(case, summary, raw, stimulus="walking", words=None):
    if words is None:
        words = STIMULUS_WORDS[stimulus]
    case["stimulus"] = stimulus
    del case["case_id"]
    summary["case_id"] = case["case_id"] = cases.fingerprint(case)
    raw["request"]["reference_patterns"] = {"gpio": list(words)}
    raw["applied_timing"] = {"timestamp_hz": 8000000}
    for name in ("begin", "end"):
        raw[name]["checked"] = {"gpio": raw[name]["streams"]["gpio"]["index"]}
        raw[name]["mismatches"] = {"gpio": 0}
    raw["final_checked"] = {"gpio": raw["final_decoded"]["gpio"]["items"]}
    raw["final_mismatches"] = {"gpio": 0}
    summary["reference"] = {
        "request_id": "f" * 64,
        "v3_settings_hex": case["settings_hex"],
        "gpio_measured_hz": 8000000,
        "periodic_words_from_sample_zero": {"gpio": list(words)},
    }


@pytest.mark.parametrize("stimulus", ["walking", "counter", "dense", "alternating"])
def test_all_low_cannot_verify_stimulus(capture, stimulus):
    case, summary, raw = capture
    add_reference(case, summary, raw, stimulus, [0])
    result = grade(case, summary, summary["reference"])
    assert result["pin_values"] != "PASS"
    assert not result["rankable"]


def test_gpio4_counter_must_distinguish_lanes(capture):
    case, summary, raw = capture
    cell = dict(cases.DEFAULT_CELL, width=4)
    settings = cases.settings_for(cell).to_bytes().hex()
    worker_case(capture, cell, settings, experiment="gpio4")
    add_reference(case, summary, raw, "counter", range(16))
    assert grade(case, summary, summary["reference"])["rankable"]

    held = [word for word in range(16) for _ in range(2)]
    add_reference(case, summary, raw, "counter", held)
    aligned = grade(case, summary, summary["reference"])
    assert aligned["rankable"]
    add_reference(case, summary, raw, "counter", held[1:] + held[:1])
    rotated = grade(case, summary, summary["reference"])
    assert "invalid counter stimulus for GPIO4" not in rotated["missing"]
    assert rotated == aligned

    # All four lanes match even if D11 and D12 are exchanged.
    add_reference(case, summary, raw, "counter", [0, 15])
    result = grade(case, summary, summary["reference"])
    assert result["pin_values"] == "UNVERIFIED"
    assert "invalid counter stimulus for GPIO4" in result["missing"]
    assert not result["rankable"]


@pytest.mark.parametrize("stimulus", ["burst-short", "burst-nominal", "burst-long"])
def test_periodic_burst_needs_streaming_reference(capture, stimulus):
    case, summary, raw = capture
    add_reference(case, summary, raw, stimulus, PATTERNS["noise"])
    result = grade(case, summary, summary["reference"])
    assert result["pin_values"] == "UNVERIFIED"
    assert not result["rankable"]
    assert any("streaming reference" in reason for reason in result["missing"])


@pytest.mark.parametrize("stimulus", STIMULUS_WORDS)
def test_replay_stimulus_verifies(capture, stimulus):
    case, summary, raw = capture
    add_reference(case, summary, raw, stimulus)
    result = grade(case, summary, summary["reference"])
    assert result["delivery"] == result["cadence"] == result["pin_values"] == "PASS"
    assert result["rankable"]


@pytest.fixture
def referenced_capture(capture):
    case, summary, raw = capture
    add_reference(case, summary, raw)
    return case, summary, raw, summary["reference"]


def test_independent_reference(referenced_capture):
    case, summary, raw, ref = referenced_capture
    ref["request_id"] = "stale"
    assert grade(case, summary, ref)["cadence"] == "UNVERIFIED"
    ref["request_id"] = "f" * 64
    assert grade(case, summary, ref)["pin_values"] == "PASS"
    raw["end"]["mismatches"]["gpio"] = raw["final_mismatches"]["gpio"] = 1
    g = grade(case, summary, ref)
    assert g["pin_values"] == "FAIL" and g["cadence"] == g["delivery"] == "PASS"


@pytest.mark.parametrize("fault", ["warmup", "tail", "worker-rejected-tail"])
def test_reference_mismatch_through_stop(referenced_capture, fault):
    case, summary, raw, ref = referenced_capture
    if fault == "warmup":
        raw["begin"]["mismatches"]["gpio"] = 1
    else:
        raw["final_mismatches"]["gpio"] = 1
    if fault == "worker-rejected-tail":
        raw["errors"].append("samples disagree with the reference through STOP")
    result = grade(case, summary, ref)
    assert result["cadence"] == "PASS"
    assert result["delivery"] == ("FAIL" if fault == "worker-rejected-tail" else "PASS")
    assert result["pin_values"] == "FAIL"


@pytest.mark.parametrize("key", ["final_mismatches", "final_checked"])
def test_incomplete_stop_reference(referenced_capture, key):
    case, summary, raw, ref = referenced_capture
    del raw[key]["gpio"]
    result = grade(case, summary, ref)
    assert result["cadence"] == result["delivery"] == "PASS"
    assert result["pin_values"] == "UNVERIFIED"


def test_reversed_sample_zero_reference(referenced_capture):
    case, summary, _, ref = referenced_capture
    ref["periodic_words_from_sample_zero"]["gpio"].reverse()
    result = grade(case, summary, ref)
    assert result["delivery"] == result["cadence"] == "PASS"
    assert result["pin_values"] == "UNVERIFIED"


def test_all_low_worker_cannot_rank_against_valid_walk(referenced_capture):
    case, summary, raw, ref = referenced_capture
    raw["request"]["reference_patterns"]["gpio"] = [0]
    result = grade(case, summary, ref)
    assert result["pin_values"] == "UNVERIFIED"
    assert not result["rankable"]


def test_recovery_is_mandatory(capture):
    case, summary, _ = capture
    summary["rollback"][0]["hex_sha256"] = "wrong"
    result = grade(case, summary)
    assert result["delivery"] == "FAIL" and not result["recovered"]


@pytest.mark.parametrize("gpio,adc", [("raw", 1), ("compressed", 0), ("compressed", 1)])
@pytest.mark.parametrize("stream", ["adc", "gpio"])
def test_sparse_policy_and_reset(capture, gpio, adc, stream):
    case, summary, raw = capture
    cell = dict(
        case["cell"],
        streams="combined",
        rate_profile=0,
        gpio_rate_hz=4000000,
        width=16,
        codecs=gpio,
        adc_policy=adc,
    )
    assert worker_case(capture, cell, cases.settings_for(cell).to_bytes().hex())[
        "rankable"
    ]
    for point in raw["begin"], raw["end"]:
        reader = point["reader"]
        frames = reader[stream + "_frames_received"]
        wire = reader[stream + "_wire_bytes_received"]
        status = point["status"]
        status[stream + "_frames_produced"] = frames
        status[stream + "_items_produced"] = reader[stream + "_items_received"]
        status[stream + "_wire_bytes_transmitted"] = wire
        status[stream + "_encoded_bytes_transmitted"] = wire - frames * OVERHEAD
    assert grade(case, summary)["rankable"]
    end = raw["end"]["status"]
    for key in ("_wire_bytes_transmitted", "_encoded_bytes_transmitted"):
        end[stream + key] -= 1
    assert grade(case, summary)["delivery"] == "FAIL"
    end.update(
        dict.fromkeys(
            end.keys()
            & {
                stream + "_wire_bytes_transmitted",
                stream + "_encoded_bytes_transmitted",
            },
            0,
        )
    )
    assert grade(case, summary)["delivery"] == "FAIL"


@pytest.mark.parametrize("keep", ["wire", "encoded", "logical"])
def test_one_sparse_field(capture, keep):
    case, summary, raw = capture
    gpio8_worker_totals(raw)
    status = raw["end"]["status"]
    for field in ("wire", "logical", "encoded"):
        if field != keep:
            del status[f"gpio_{field}_bytes_transmitted"]
    assert grade(case, summary)["rankable"]
    status[f"gpio_{keep}_bytes_transmitted"] -= 1
    assert grade(case, summary)["delivery"] == "FAIL"


def test_gpio_policy_with_inactive_adc(capture):
    case, summary, _ = capture
    cell = dict(
        case["cell"],
        rate_profile=0,
        gpio_rate_hz=4000000,
        codecs="compressed",
        adc_policy=0,
    )
    assert worker_case(capture, cell, cases.settings_for(cell).to_bytes().hex())[
        "rankable"
    ]
    with pytest.raises(ValueError):
        cases.settings_for(dict(cell, adc_policy=1))
    with pytest.raises(ValueError):
        cases.settings_for(dict(cell, gpio_rate_hz=8000000))
    case["settings_hex"] = cases.settings_for(cases.DEFAULT_CELL).to_bytes().hex()
    assert grade(case, summary)["delivery"] == "FAIL"


def test_retained_grade(tmp_path, capture):
    from firmware.tools.release140_grade import save_grade

    case, summary, raw = capture
    (tmp_path / "job").mkdir()
    cases.write_once(tmp_path / "job/summary.json", summary)
    assert save_grade(tmp_path, case, summary)["rankable"]
    before = (tmp_path / "grade.json").read_bytes()
    raw["errors"].append("changed")
    with pytest.raises(ValueError, match="retained evidence"):
        save_grade(tmp_path, case, summary)
    assert (tmp_path / "grade.json").read_bytes() == before


@pytest.mark.parametrize("mode", ["control", "walk"])
def test_static_worker_grade(capture, mode):
    from firmware.tools.release140_static import CELL, simulate_case

    case, _, _ = capture
    case.update(cell=dict(CELL, bank=mode), experiment="static", duration=1, warmup=0)
    case["settings_hex"] = cases.settings_for(case["cell"]).to_bytes().hex()
    del case["case_id"]
    case["case_id"] = fingerprint(case)
    summary = simulate_case(case)
    result = grade(case, summary)
    assert result["fixture_check"] == "PASS", result
    assert result["delivery"] == "UNVERIFIED" and not result["rankable"]
    assert set(result["metrics"]["outputs"].values()) == {"UNVERIFIED"}
    assert result["metrics"]["bank"]["write_latency"]["count"] == (
        9 if mode == "walk" else 0
    )
    summary["evidence"][0]["raw"]["bank"]["streams"]["gpio"]["decoded"] -= 1
    assert grade(case, summary)["fixture_check"] == "FAIL"


@pytest.fixture(scope="module", params=[2, 4])
def browser_capture(request):
    """Run the browser benchmark against an in-memory USB peer at both rates."""
    import io
    import subprocess
    from contextlib import redirect_stdout

    from thingdone_daq import usb_transport

    from firmware.tests.rig_native_usb_benchmark import measure_cases
    from firmware.tools import collect_composite_benchmark as collector
    from firmware.tools.release140_plan import schedule

    spec = next(s for s in schedule() if s["name"] == f"webusb-{request.param}m")
    cell = spec["cells"][0]
    spec["settings"] = [cases.settings_for(cell).to_bytes().hex()]
    spec["slot"] = fingerprint(spec)
    campaign = {"mode": "webusb", "browser": {"profile": ".", "port": 0}}
    job = dict(
        spec,
        cases=spec["cells"],
        hardware_serial=SERIAL,
        build_id="fixture",
        campaign=campaign,
    )
    diag = {"version": 1, "state": 1, "generation": 1, "run_valid": 1, "run_id": 1}
    diagnostic = usb_transport._DIAGNOSTICS.pack(
        *(diag.get(k, 0) for k in usb_transport._DIAGNOSTIC_FIELDS)
    )
    run = subprocess.run

    def mock_usb(command, **kwargs):
        if command[0] == "node":
            req = json.loads(kwargs["input"])
            kwargs["input"] = json.dumps({"req": req, "diagnostic": diagnostic.hex()})
            command = ["node", str(collector.ROOT / "webusb/test/benchmark-fixture.js")]
        return run(command, **kwargs)

    output = io.StringIO()
    with pytest.MonkeyPatch.context() as patch, redirect_stdout(output):
        patch.setattr(collector, "vendor_speed", lambda serial: 480)
        patch.setattr(subprocess, "run", mock_usb)
        code = measure_cases(job, json.dumps(job).encode())
    item = json.loads(output.getvalue().removeprefix("EVIDENCE "))
    raw = item["raw"]
    assert raw["errors"] == []
    assert code == 0 and item["result"] == "PASS" and item["case"] == cell
    assert raw["board"]["simulated"] is False
    # The peer replayed every frame at accelerated speed. Project its clock
    # onto the planned interval on the test copy only.
    raw["begin"]["time_ns"] = raw["started_ns"] + spec["warmup"] * 10**9
    raw["end"]["time_ns"] = raw["begin"]["time_ns"] + spec["duration"] * 10**9
    return spec, raw


def physical_job(spec, raw, capture, tmp_path, monkeypatch):
    from firmware.tools import release140_admission as admission
    from firmware.tools import release140_bench as bench

    seed, data, _ = capture
    spec["evidence"] = str(tmp_path)
    binding = {k: seed[k] for k in ("board", "build", "cpus", "recovery")}
    binding["options"] = {}
    meta = {"spec": spec, "binding": binding, "attempt": spec["name"]}
    case = next(bench.windows(meta))
    data.pop("case_id")
    item = data["evidence"][0]
    item.update(case=case["cell"], raw=raw)
    bind_request(case, data)
    job = tmp_path / "job"
    job.mkdir()
    bench.record(job / "provenance.json", {"request_sha256": item["request_sha256"]})
    monkeypatch.setattr(
        admission,
        "validate_result",
        lambda m, d: (d["native_request"], d["submission"]),
    )
    return meta, case, data


def test_static_walk_endurance_report(capture, tmp_path, monkeypatch):
    from firmware.tests.test_composite_usb_window import campaign_window
    from firmware.tests.test_release140_static import (
        add_bank_evidence,
        scope_observation,
    )
    from firmware.tools import release140_bench as bench
    from firmware.tools.release140_report import physical

    spec = next(
        s
        for s in bench.plan(tmp_path, "a" * 40, False)["jobs"]
        if s["name"] == "static-walk-600s"
    )
    window = campaign_window(monkeypatch, spec["duration"], walk=True)
    # Use synthetic rate counters for the accelerated clock, retaining the
    # worker's actual diagnostic samples and bank replies on this test copy.
    raw = capture[2]
    meta, case, data = physical_job(spec, raw, capture, tmp_path, monkeypatch)
    sample = fixture(case, "accelerated walk")["evidence"][0]["raw"]
    raw.update(sample, board=raw["board"])
    raw["request"]["qualification_role"] = window["request"]["qualification_role"]
    raw.update(
        health_samples=window["health_samples"], temperatures=window["temperatures"]
    )
    reader_snapshots(case, raw)
    add_bank_evidence(case["cell"], raw, window["bank"])
    digest = data["evidence"][0]["request_sha256"]
    bench.record(
        tmp_path / "job/reference.json",
        {"outputs": scope_observation(digest, raw["run_id"])},
    )
    rows = []
    result = physical(meta, data, rows, {})
    assert result["verdict"] == "PASS", result["reasons"]
    assert rows[0]["static_comparable"] and not rows[0]["rankable"]
    assert (
        result["windows"][0]["observations"]["temperatures"] == window["temperatures"]
    )


@pytest.fixture
def browser_job(browser_capture, capture, tmp_path, monkeypatch):
    from firmware.tools.release140_report import physical

    spec, raw = deepcopy(browser_capture)
    meta, case, data = physical_job(spec, raw, capture, tmp_path, monkeypatch)

    def report():
        rows, summaries = [], {}
        assert not grade(case, data)["rankable"]
        result = physical(meta, data, rows, summaries)
        assert not rows and not summaries and not result["rankable"]
        assert not result["windows"][0]["rankable"]
        return result

    return raw, report


def test_webusb_release_delivery(browser_job):
    raw, report = browser_job
    result = report()
    assert result["verdict"] == "PASS", result["reasons"]
    window = result["windows"][0]
    assert window["delivery"] == "PASS" and window["recovered"]
    assert window["cadence"] == window["pin_values"] == "UNVERIFIED"
    for unit in ("frames", "items"):
        count = raw["final_status"][f"gpio_{unit}_produced"]
        assert count > raw["end"]["streams"]["gpio"][unit]
        assert window["totals"]["gpio"][unit] == {
            "produced": count,
            "received": count,
            "decoded": count,
            "dropped": 0,
        }


@pytest.mark.parametrize(
    "path,value",
    [
        ("final_loss.missing_items", 1),
        ("final_loss.sequence_errors", 1),
        ("final_loss.checksum_errors", 1),
        ("final_loss.parser_errors", 1),
        ("final_loss.buffered_bytes", 1),
        ("final_loss.queued_blocks", 1),
        ("stop_response.run_id", 2),
        ("stop_response.state", v3.DeviceState.RUNNING),
        ("final_status.gpio_items_dropped", 1),
        ("final_status.pending_frames", 1),
        ("final_status.state", v3.DeviceState.DRAINING),
        ("final_status.run_id", 2),
        ("final_reader.gpio_items_received", 1),
        ("final_decoded.gpio.frames", 1),
        ("advertised_settings_hex", "ff"),
        ("applied_settings_hex", "ff"),
        ("generation", 2),
        ("begin.diagnostic_hex", "00"),
        ("begin.diagnostics.generation", 2),
        ("end.diagnostics.state", 0),
        ("final_owner.state", 0),
        ("final_owner.generation", 2),
        ("cdc.status.state", v3.DeviceState.STOPPED),
        ("cdc.status.run_id", 2),
        ("cdc.simulated", True),
        ("landing_descriptor_hex", "030301"),
        ("transport_closed", False),
        ("rediscovery.hardware_serial", "other"),
        ("board.simulated", True),
        ("request.simulate", True),
        ("end.throttled_periods", 1),
        ("end.time_ns", 1),
    ],
)
def test_webusb_faults(browser_job, path, value):
    raw, report = browser_job
    *keys, field = path.split(".")
    target = raw
    for k in keys:
        target = target[k]
    assert field in target
    if path == "end.time_ns":
        target[field] -= value
    else:
        target[field] = value
    assert report()["verdict"] != "PASS"


@pytest.mark.parametrize(
    "field",
    [
        "rediscovery",
        "cdc",
        "final_loss",
        "stop_response",
        "final_status",
        "landing_descriptor_hex",
        "final_decoded",
        "final_reader",
        "advertised_settings_hex",
    ],
)
def test_webusb_missing_evidence(browser_job, field):
    raw, report = browser_job
    del raw[field]
    assert report()["verdict"] == "UNVERIFIED"


@pytest.mark.parametrize("mhz", [2, 4])
def test_webusb_cdc_probe_preserves_owner(monkeypatch, mhz):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from thingdone_daq import InMemoryTransport, SerialPortCandidate, ThingDAQ
    from thingdone_daq import _usb_contract as usb

    from daq_api.tests.test_version_negotiation import PhysicalV3Device
    from firmware.tests import rig_native_usb_benchmark as worker
    from firmware.tools.release140_plan import cell

    device = PhysicalV3Device(experimental_rates=True)
    port = SerialPortCandidate("offline", usb.VID, usb.PID, SERIAL)
    monkeypatch.setattr(worker, "discovery_scope", lambda serial: nullcontext())
    monkeypatch.setattr(
        "firmware.tests.rig_composite_preflight.wait_for_board",
        lambda *args: SimpleNamespace(candidate=port),
    )
    monkeypatch.setattr(
        "thingdone_daq.client.SerialTransport",
        lambda *args, **kwargs: InMemoryTransport(device),
    )
    with ThingDAQ.open(InMemoryTransport(device)) as owner:
        settings = cases.settings_for(cell(mhz))
        owner.get_capabilities(settings.rate_profile)
        owner.configure(settings)
        run_id = owner.start()
        cdc = worker.browser_cdc_status(
            {
                "campaign": {"mode": "webusb"},
                "hardware_serial": SERIAL,
                "build_id": device.info().build_id,
            }
        )
        assert cdc["status"]["state"] == owner.status().state == v3.DeviceState.RUNNING
        assert cdc["status"]["run_id"] == run_id
