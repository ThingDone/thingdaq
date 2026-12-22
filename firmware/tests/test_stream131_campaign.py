"""Offline campaign gates. No rig, Arduino installation or credentials required."""

import getpass
import json
import re
import shutil
import time
from types import SimpleNamespace

import pytest
import requests
from thingdone_daq._generated import protocol_v3_constants as v3

from firmware.tests.rig_native_usb_benchmark import case_settings
from firmware.tests.test_rig_http_retry import Clock, reply
from firmware.tools import stream131_build as builds
from firmware.tools import stream131_campaign as campaign
from firmware.tools import stream131_cases as cases
from firmware.tools import stream131_grade as grading
from firmware.tools import stream131_report as report
from firmware.tools.stream131 import FULL, main
from firmware.tools.stream131_grade import fixture, grade, save_grade

SERVICE = "http://fixture"
SERIAL = "123456"
native = campaign.native


def test_offline_plan_and_storage(tmp_path):
    rows = cases.plan()
    assert rows == cases.plan()
    assert [(c["duration"], c["repetition"]) for c in rows] == [
        (10, 1),
        (60, 1),
        (60, 2),
    ]
    assert len({c["case_id"] for c in rows}) == 3
    assert rows[0]["settings_hex"] == "020001030106000800000c0040420f0000127a00"
    assert rows[0]["board"] == "unassigned" and rows[0]["cpus"] is None
    a, b = (cases.attempt_dir(tmp_path, rows[0]) for _ in range(2))
    assert a != b and a.parent == b.parent and a.parent.name == rows[0]["case_id"]
    with pytest.raises(FileExistsError):
        cases.write_once(a / "case.json", {})
    with pytest.raises(ValueError):
        cases.plan("../other")
    with pytest.raises(ValueError):
        cases.settings_for(dict(cases.DEFAULT_CELL, width=16), None)


def test_unavailable_fixture_and_report(tmp_path, monkeypatch):
    monkeypatch.setattr(native, "main", lambda *_: pytest.fail("submission"))
    monkeypatch.setenv("FW_RIG_AUTH", "never-persist-this")
    args = ["--working", str(tmp_path)]
    assert main(["run", "--live", *args]) == 0
    # Let the CLI import the comparison's repository-relative paths first.
    monkeypatch.setattr(report, "RESULTS", tmp_path / "out")
    assert main(["report", *args]) == main(["report", *args, "--check"]) == 0
    rows = cases.load_json_object(report.RESULTS / "control.json")["attempts"]
    assert len(rows) == 3 and all(
        r["delivery"] == "UNVERIFIED" and r["fixture_check"] == "PASS" for r in rows
    )
    assert all(
        "never-persist-this" not in p.read_text()
        for p in tmp_path.rglob("*")
        if p.is_file()
    )
    path = next(tmp_path.rglob("fixture.json"))
    path.write_text(path.read_text().replace("80000000", "80000001") + " ")
    with pytest.raises(ValueError):
        main(["report", *args])
    with pytest.raises(ValueError):
        main(["report", *args, "--experiment", "../redirect"])


def fake_image(root, profile, *, commit="a" * 40):
    folder = root / profile
    folder.mkdir()
    path = folder / "build-manifest.json"
    data = profile.encode()
    path.with_name("firmware.ino.hex").write_bytes(data)
    cases.write_once(
        path,
        {
            "source": {
                "build_id": "thingdaq-" + "b" * 16,
                "source_id": "b" * 64,
                "firmware_inputs_clean": True,
                "git_commit": commit,
            },
            "usb_profile": {
                "name": profile,
                "buffer_profile": "frame-tail",
                "experimental_rate_pages": {
                    "cpu_profile": 1,
                    "configuration_filters": {},
                    "stream_masks": [2],
                    "rate_profiles": [
                        {"rate_profile": 6, "gpio_sample_rate_hz": 8000000}
                    ],
                },
            },
            "artifacts": [
                {
                    "path": "firmware.ino.hex",
                    "sha256": cases.digest(data),
                    "size_bytes": len(data),
                }
            ],
        },
    )
    return path


def test_wrong_branch_and_hex(tmp_path):
    manifest = fake_image(tmp_path, "composite")
    for slug in ("candidate", "control"):
        with pytest.raises(ValueError):
            cases.plan(slug, manifest)
    manifest.with_name("firmware.ino.hex").write_bytes(b"changed")
    with pytest.raises(ValueError, match="HEX"):
        cases.image(manifest, "composite")


def test_linked_artifacts_and_floors(tmp_path):
    path = fake_image(tmp_path, "composite")
    manifest = cases.load_json_object(path)
    for suffix in ("elf", "map"):
        artifact = path.with_name("firmware.ino." + suffix)
        artifact.write_bytes(b"ok")
        manifest["artifacts"].append(
            {
                "path": artifact.name,
                "size_bytes": 2,
                "sha256": cases.sha256_file(artifact),
            }
        )
    dma = {"address": "0x20200000", "alignment_bytes": 32}
    manifest["usb_profile"].update(
        linked_descriptors={
            k: {"interfaces": [1]} for k in ("high_speed", "full_speed")
        },
        diagnostic_budget={
            "diagnostic_irq_estimate_bytes": 236,
            "diagnostic_irq_budget_bytes": 256,
        },
    )
    manifest.update(
        target={
            "core_version": "1.62.0",
            "fqbn": builds.composite.pinned_profile("composite").fqbn,
        },
        compiler={"identity": "15.2.1"},
        memory_usage={
            "flash": {"free_for_files_bytes": 1},
            "ram1": {"code_bytes": 32712, "free_for_locals_bytes": 32832},
            "ram2": {"free_for_heap_bytes": 4128},
        },
        binary_inspection={
            "linker_memory": {"sections": [1]},
            "gpio_raw_dma_buffers": {"allocations": {"RING": dma}},
            "adc_dma_buffers": {"allocations": {"RING": dma}},
            "experimental_capture_budgets": {
                "deadline_stop_tcd": dma,
                "layouts": [{"rate_profile": 6}],
            },
        },
    )

    def inspect():
        path.write_text(json.dumps(manifest))
        return builds.inspect_build(path)

    assert inspect()["itcm_banks"] == 1
    for obj, key, bad in [
        (dma, "address", "0x20200008"),
        (manifest["memory_usage"]["ram1"], "free_for_locals_bytes", 32767),
        (
            manifest["usb_profile"]["diagnostic_budget"],
            "diagnostic_irq_estimate_bytes",
            257,
        ),
    ]:
        old, obj[key] = obj[key], bad
        with pytest.raises((ValueError, builds.base.BuildError)):
            inspect()
        obj[key] = old
    artifact.write_bytes(b"no")
    with pytest.raises(ValueError, match="artifact"):
        inspect()


OVERHEAD = v3.MIN_FRAME_BYTES + v3.DATA_PREFIX_BYTES
STATUS_BYTES = v3.MIN_FRAME_BYTES + v3.STATUS_RESPONSE_PAYLOAD_SIZE
STOP_BYTES = v3.MIN_FRAME_BYTES + v3.STOP_RESPONSE_PAYLOAD_SIZE


def reader_snapshots(case, raw):
    """Build worker-shaped observations independently of the legacy fixture."""
    cell = case["cell"]
    for point, queued, controls in (
        (raw["begin"], 0, STATUS_BYTES),
        (raw["end"], 1, 2 * STATUS_BYTES),
        (None, 0, 3 * STATUS_BYTES + STOP_BYTES),
    ):
        reader = dict(raw["final_reader"], bytes_read=controls, queued_blocks=queued)
        decoded = 0
        for stream, totals in raw["final_decoded"].items():
            gpio = stream == "gpio"
            packed = gpio and cell["width"] == 4
            compressed = cell["codecs"] == "compressed"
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
    case = cases.plan(board=cases.digest(SERIAL.encode()), cpus=2, serial=serial)[0]
    summary = fixture(case, "fake service")
    del summary["fixture_reason"]
    row = summary["evidence"][0]
    row.update(evidence_kind="physical", result="PASS", request_sha256="request")
    raw = row["raw"]
    raw["board"].update(simulated=False, hardware_serial=SERIAL)
    summary.update(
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
        reader["responses_matched"] = replies
        reader["frames_received"] = reader["gpio_frames_received"] + replies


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


def test_partial_production_span(capture):
    case, summary, raw = capture
    complete_worker_totals(raw)
    for reader in raw["begin"]["reader"], raw["end"]["reader"], raw["final_reader"]:
        reader["frames_received"] += 2  # Unrelated events remain in the total.
    # A short warmup frame cannot add room to the next interval.
    raw["begin"]["status"]["gpio_items_produced"] -= 1
    result = grade(case, summary)
    assert result["delivery"] == "FAIL"
    assert "gpio production capacity" in result["failures"]
    # A one-item lag at both boundaries leaves a valid short STOP tail.
    raw["end"]["status"]["gpio_items_produced"] -= 1
    assert grade(case, summary)["rankable"]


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
        raw["final_status"]["gpio_items_produced"] = gpio["items"]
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


def set_release(status, stream, frames, logical, encoded):
    status[stream + "_logical_bytes_transmitted"] = logical
    status[stream + "_encoded_bytes_transmitted"] = encoded
    status[stream + "_wire_bytes_transmitted"] = frames * OVERHEAD + encoded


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


@pytest.mark.parametrize("tail", [16, 17])
def test_status_packed_release(capture, tail):
    case, summary, raw = capture
    cell = dict(case["cell"], width=4)
    settings = bytearray.fromhex(case["settings_hex"])
    settings[v3.SETTINGS_GPIO_WIDTH_BITS_OFFSET] = 4
    assert worker_case(capture, cell, settings.hex(), experiment="gpio4", tail=tail)[
        "rankable"
    ]
    # STATUS may also lead the reader. The last nibble is padded per frame.
    end = raw["end"]["status"]
    final = raw["final_status"]
    frames = final["gpio_frames_produced"]
    items = final["gpio_items_produced"]
    end.update(gpio_frames_produced=frames, gpio_items_produced=items)
    set_release(end, "gpio", frames, items, (items + 1) // 2)
    assert grade(case, summary)["rankable"]
    # Leave the tail queued, then overstate the preceding payload by one.
    full_items = items - tail
    set_release(end, "gpio", frames - 1, full_items, full_items // 2)
    assert grade(case, summary)["rankable"]
    set_release(end, "gpio", frames - 1, full_items, full_items // 2 + 1)
    assert grade(case, summary)["delivery"] == "FAIL"


def combined_capture(capture, codecs):
    cell = dict(
        cases.DEFAULT_CELL,
        streams="combined",
        rate_profile=0,
        gpio_rate_hz=4_000_000,
        codecs=codecs,
    )
    assert worker_case(capture, cell, case_settings(cell).to_bytes().hex())["rankable"]
    return capture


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


def add_reference(case, summary, raw):
    case["stimulus"] = "walking"
    del case["case_id"]
    summary["case_id"] = case["case_id"] = cases.fingerprint(case)
    raw["request"]["reference_patterns"] = {"gpio": [0x55, 0xAA]}
    raw["applied_timing"] = {"timestamp_hz": 8000000}
    for name in ("begin", "end"):
        raw[name]["checked"] = {"gpio": raw[name]["streams"]["gpio"]["index"]}
        raw[name]["mismatches"] = {"gpio": 0}
    raw["final_checked"] = {"gpio": raw["final_decoded"]["gpio"]["items"]}
    raw["final_mismatches"] = {"gpio": 0}
    summary["reference"] = {
        "request_id": "request",
        "v3_settings_hex": case["settings_hex"],
        "gpio_measured_hz": 8000000,
        "periodic_words_from_sample_zero": {"gpio": [0x55, 0xAA]},
    }


@pytest.fixture
def referenced_capture(capture):
    case, summary, raw = capture
    add_reference(case, summary, raw)
    return case, summary, raw, summary["reference"]


def test_independent_reference(referenced_capture):
    case, summary, raw, ref = referenced_capture
    ref["request_id"] = "stale"
    assert grade(case, summary, ref)["cadence"] == "UNVERIFIED"
    ref["request_id"] = "request"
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


def test_recovery_is_mandatory(capture):
    case, summary, _ = capture
    summary["rollback"][0]["hex_sha256"] = "wrong"
    result = grade(case, summary)
    assert result["delivery"] == "FAIL" and not result["recovered"]


@pytest.fixture
def prepared(tmp_path, monkeypatch):
    composite = fake_image(tmp_path, "composite")
    serial = fake_image(tmp_path, "serial")
    recovery = cases.image(serial, "serial")[1]
    owner = {
        "authorized": True,
        "owner": getpass.getuser(),
        "exclusive": True,
        "board": native.rig.BOARD,
        "service": SERVICE,
        "hardware_serial": SERIAL,
        "pins": "unstimulated",
        "expires_at": time.time() + 10000,
        "serial_manifest": str(serial),
        "original_serial": recovery,
    }
    cases.write_once(tmp_path / "assignment.json", owner)
    # Synthetic image includes the current research SDK.
    monkeypatch.setattr(cases, "BASE", cases.git("rev-parse", "HEAD"))
    monkeypatch.setattr(report, "BASE", cases.BASE)
    monkeypatch.setattr(cases, "CONTROL", cases.image(composite, "composite")[1])
    monkeypatch.setattr(native, "cpu_limit", lambda *_: (2, {}))
    monkeypatch.setattr(native, "bundle_files", lambda _: {"worker.py": b"fake"})
    monkeypatch.setattr(
        campaign, "git", lambda *args: "" if args[0] == "status" else cases.git(*args)
    )
    monkeypatch.setenv("FW_RIG_AUTH", "fixture-key")
    case = cases.plan(
        "control",
        composite,
        board=cases.digest(SERIAL.encode()),
        cpus=2,
        serial=recovery,
    )[0]
    return case, owner, composite


@pytest.fixture(
    params=["empty", "saved", "retry", "later", "duplicate", "completed", "conflict"]
)
def control_history(request, tmp_path, monkeypatch):
    """Retain real attempt directories. At most one fake start per history."""
    work = tmp_path
    scenario = request.param
    if scenario in ("empty", "retry"):
        case = cases.plan()[0]
        cases.attempt_dir(work, case)
        if scenario == "retry":
            later = cases.attempt_dir(work, case)
            summary = fixture(case, "offline retry")
            cases.write_once(later / "fixture.json", summary)
            save_grade(later, case, summary)
        return work, case, scenario

    case, owner, manifest = request.getfixturevalue("prepared")
    monkeypatch.setattr(report, "CONTROL", case["build"])
    if scenario == "later":
        cases.attempt_dir(work, case)  # Interrupted before submission.
    calls = []

    def interrupt(service, endpoint, **kwargs):
        assert service == SERVICE
        calls.append(endpoint)
        if endpoint == "start":
            return {"test_id": "job-retained"}
        assert endpoint == "status"
        raise requests.ConnectionError("interrupted")

    rig = native.rig
    monkeypatch.setattr(rig, "service_preflight", lambda *_: {})
    monkeypatch.setattr(rig, "request_json", interrupt)
    with pytest.raises(requests.ConnectionError, match="interrupted"):
        campaign.live_case(work, case, SERVICE, owner, manifest)
    assert calls == ["start", "status"]
    monkeypatch.setattr(native, "main", lambda *_: pytest.fail("resubmission"))
    (job,) = work.glob("runs/control/*/attempt-*/job")
    first = job.parent
    attempts = [first]
    if scenario in ("duplicate", "completed", "conflict"):
        other = cases.attempt_dir(work, case)
        shutil.copyfile(first / "seal.json", other / "seal.json")
        shutil.copytree(job, other / "job")
        attempts.append(other)
    if scenario in ("later", "completed", "conflict"):
        _, summary, raw = request.getfixturevalue("capture")
        summary.pop("case_id")
        summary["test_id"] = "job-retained"
        summary["rollback"][0].update(case["recovery"])
        proof = cases.load_json_object(job / "provenance.json")
        summary["evidence"][0]["request_sha256"] = proof["request_sha256"]
        for attempt in attempts:
            if attempt != first and scenario == "conflict":
                raw["end"]["sequence_errors"] = 1
            cases.write_once(attempt / "job/summary.json", summary)
            save_grade(attempt, case, summary)
    return work, case, scenario


def test_interrupted_control_report(control_history, tmp_path, monkeypatch):
    work, case, scenario = control_history
    data = report.collect(work, "control")
    monkeypatch.setattr(report, "RESULTS", tmp_path / "out")
    args = SimpleNamespace(working=work, experiment="control", check=False)
    report.render(args)
    args.check = True
    report.render(args)
    assert cases.load_json_object(report.RESULTS / "control.json") == data
    md = (report.RESULTS / "control.md").read_text()
    paths = {p.name: p for p in work.glob("runs/control/*/attempt-*")}
    rows = data["attempts"]
    assert sorted(row["attempt"] for row in rows) == sorted(paths)
    assert case["case_id"] in md
    for row in rows:
        path = paths[row["attempt"]]
        assert row["attempt"] in md and row["case"] == case
        if (path / "job/start.json").exists():
            assert row["job_id"] == "job-retained" and row["job_id"] in md
        if row["kind"] == "incomplete":
            assert row["case_id"] == case["case_id"]
            assert row["evidence_sha256"] == cases.sha256_file(path / "case.json")
            assert row["evidence_sha256"] in md
            if "job_id" in row:
                job = path / "job"
                proof = cases.load_json_object(job / "provenance.json")
                submission = cases.load_json_object(job / "submission.json")
                assert row["request_sha256"] == proof["request_sha256"]
                assert row["submission_tag"] == submission["agent_name"]
                assert row["request_sha256"] in md and row["submission_tag"] in md
                assert row["receipt_sha256"] == {
                    f"job/{name}": cases.sha256_file(job / name)
                    for name in ("submission.json", "start.json")
                }
                assert all(h in md for h in row["receipt_sha256"].values())
                assert SERVICE not in md
            assert (
                row["delivery"] == row["cadence"] == row["pin_values"] == "UNVERIFIED"
            )
            assert not row["rankable"] and not row.get("metrics")
            assert row["missing"] and all(reason in md for reason in row["missing"])
    assert (
        sorted((r["kind"], r["delivery"]) for r in rows)
        == {
            "empty": [("incomplete", "UNVERIFIED")],
            "saved": [("incomplete", "UNVERIFIED")],
            "retry": [("incomplete", "UNVERIFIED"), ("simulation", "UNVERIFIED")],
            "later": [("incomplete", "UNVERIFIED"), ("physical", "PASS")],
            "duplicate": [("incomplete", "UNVERIFIED")] * 2,
            "completed": [("physical", "PASS")] * 2,
            "conflict": [("physical", "FAIL"), ("physical", "PASS")],
        }[scenario]
    )


def test_interrupted_control_case_id(tmp_path):
    attempt = cases.attempt_dir(tmp_path, cases.plan()[0])
    (row,) = report.collect(tmp_path, "control")["attempts"]
    assert row["case_id"] == attempt.parent.name


@pytest.mark.parametrize("control_history", ["saved"], indirect=True)
def test_interrupted_control_rejects_changed_seal(control_history):
    work, _, _ = control_history
    (seal,) = work.glob("runs/control/*/attempt-*/seal.json")
    record = cases.load_json_object(seal)
    seal.write_text(json.dumps(dict(record, provenance="0" * 64)))
    with pytest.raises(ValueError, match="unrelated job"):
        report.collect(work, "control")


@pytest.mark.parametrize("fault", ["case", "graded"])
def test_interrupted_control_rejects_damaged_evidence(tmp_path, fault):
    case = cases.plan()[0]
    attempt = cases.attempt_dir(tmp_path, case)
    if fault == "case":
        (attempt / "case.json").write_text(json.dumps(dict(case, repetition=2)))
        error = "case identity mismatch"
    else:
        cases.write_once(attempt / "grade.json", {"case_id": case["case_id"]})
        error = "graded evidence removed"
    with pytest.raises(ValueError, match=error):
        report.collect(tmp_path, "control")


def test_current_assignment(tmp_path, prepared):
    _, owner, _ = prepared
    assert campaign.assignment(tmp_path, SERVICE) == owner
    for change in (
        {"pins": "outputs"},
        {"owner": "someone-else"},
        {"expires_at": 0},
        {"original_serial": {}},
        {"authorized": False},
    ):
        (tmp_path / "assignment.json").write_text(json.dumps({**owner, **change}))
        with pytest.raises(ValueError):
            campaign.assignment(tmp_path, SERVICE)


@pytest.mark.parametrize(
    "expiry",
    ["1e999", "null", "true", '"later"', pytest.param("9" * 400, id="oversize-int")],
)
def test_invalid_assignment_expiry(tmp_path, prepared, expiry):
    _, owner, _ = prepared
    # Keep the overflow a JSON number, not the nonstandard Infinity token.
    text = json.dumps(dict(owner, expires_at="expiry"))
    (tmp_path / "assignment.json").write_text(text.replace('"expiry"', expiry))
    with pytest.raises(ValueError):
        campaign.assignment(tmp_path, SERVICE)


def test_ambiguous_start_queue_and_resume(tmp_path, prepared, monkeypatch):
    case, owner, manifest = prepared
    clock = Clock()
    calls = []
    rig = native.rig
    monkeypatch.setattr(rig.time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(rig.time, "sleep", clock.sleep)
    monkeypatch.setattr(rig, "service_preflight", lambda *_: {})

    def recover(service, submission, path):
        assert service == SERVICE and submission["agent_name"]
        rig.save_record(path / "start.json", {"test_id": "one"})
        return {"test_id": "one"}

    monkeypatch.setattr(rig, "recover_submission", recover)

    def post(url, **kwargs):
        endpoint = url.split("/")[-1]
        calls.append(endpoint)
        if endpoint == "start":
            return reply(599)
        assert kwargs["json"]["test_id"] == "one"
        if endpoint == "status":
            if calls.count("status") == 1:
                clock.now += 2000
                return reply(body={"status": "queued"})
            if calls.count("status") == 2:
                raise requests.ConnectionError("interrupted")
            return reply(body={"status": "done"})
        assert endpoint == "results"
        return reply(
            body={
                "results": {
                    "test_id": "one",
                    "completed": True,
                    "program_success": False,
                    "stdout": 'ROLLBACK {"result":"FAIL"}',
                }
            }
        )

    monkeypatch.setattr(requests, "post", post)
    with pytest.raises(requests.ConnectionError):
        campaign.live_case(tmp_path, case, SERVICE, owner, manifest)
    completed = campaign.retained_jobs(tmp_path, SERVICE)
    attempt, summary = completed[case["case_id"]]
    assert not grade(case, summary)["recovered"]
    assert campaign.retained_jobs(tmp_path, SERVICE) == completed
    assert calls == [
        "start",
        "status",
        "status",
        "status",
        "results",
    ] and clock.sleeps == [30, 1]
    assert "fixture-key" not in (attempt / "job/submission.json").read_text()
    with pytest.raises(ValueError):
        campaign.retained_jobs(tmp_path, "http://different")
    (attempt / "job/folder.zip").write_bytes(b"changed")
    with pytest.raises(ValueError):
        campaign.retained_jobs(tmp_path, SERVICE)


class RecoveryRig:
    """Fake the HTTP and SSH boundaries, keeping both runners and seals real."""

    test_id = "cafe0000-1111-2222-3333-444444444444"

    def __init__(self, work, prepared, capture):
        self.work = work
        self.case, self.owner, self.manifest = prepared
        self.job = None
        _, summary, self.raw = capture
        self.row = summary["evidence"][0]
        self.rollback = summary["rollback"][0]
        self.rollback.update(self.case["recovery"])
        self.clock = Clock()
        self.calls = []
        self.journal = "accepted"
        self.damaged_tag = None
        self.statuses = iter(["done"])

    def expire(self):
        self.clock.now += self.owner["expires_at"] - time.time() + 1
        assert time.time() > self.owner["expires_at"]

    def submit(self, interrupt):
        self.interrupt = interrupt
        return campaign.live_case(
            self.work, self.case, SERVICE, self.owner, self.manifest
        )

    def retain(self, receipt):
        with pytest.raises(requests.ConnectionError, match="interrupted"):
            self.submit("start" if receipt == "tag" else "status")
        assert self.calls == (["start"] if receipt == "tag" else ["start", "status"])
        assert (self.job / "start.json").exists() == (receipt == "id")
        assert not (self.job / "summary.json").exists()
        self.interrupt = None
        self.calls.clear()

    def damage_submission(self, **changes):
        path = self.job / "submission.json"
        receipt = cases.load_json_object(path)
        assert receipt["agent_name"] == self.tag
        receipt.update(changes)
        if "agent_name" in changes:
            self.damaged_tag = changes["agent_name"]
            assert self.damaged_tag != self.tag
        # Keep the runner's serialization so only the specified fields differ.
        native.rig.save_record(path, receipt)
        return path.read_bytes()

    def lookup(self, command, **kwargs):
        assert command[0] == "ssh" and command[-2] == "bill@fixture"
        # The original tag was accepted. Only the altered identity is absent.
        if (
            self.damaged_tag is not None
            and f"--grep {self.damaged_tag} " in command[-1]
        ):
            self.calls.append("journal-miss")
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        assert f"--grep {self.tag} " in command[-1]
        self.calls.append("journal")
        if self.journal == "absent":
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        if self.journal == "unreadable":
            return SimpleNamespace(returncode=255, stdout="", stderr="SSH failed")
        message = (
            f"Starting new test {self.test_id} for board teensy (agent {self.tag})"
        )
        return SimpleNamespace(
            returncode=0, stdout=json.dumps({"MESSAGE": message}), stderr=""
        )

    def post(self, url, **kwargs):
        service, endpoint = url.rsplit("/", 1)
        assert service == SERVICE
        fields = kwargs["json"]
        self.calls.append(endpoint)
        if endpoint == "start":
            assignment = self.work / "assignment.json"
            owner = cases.load_json_object(assignment)
            assert time.time() + 900 < owner["expires_at"]
            assert owner == self.owner and owner["authorized"] is True
            assert self.job is None, f"second start: {self.calls}"
            (self.job,) = self.work.glob(f"runs/*/{self.case['case_id']}/attempt-*/job")
            self.tag = cases.load_json_object(self.job / "submission.json")[
                "agent_name"
            ]
            assert self.tag == fields["agent_name"]
            assert re.fullmatch(r"teensy_daq-[0-9a-f]{32}", self.tag)
            if self.interrupt == "start":
                raise requests.ConnectionError("interrupted start")
            if self.interrupt == "599":
                # The operator shortens the lease during the retry wait.
                owner["expires_at"] = time.time() + 15
                assignment.write_text(json.dumps(owner))
                return reply(599)
            return reply(body={"test_id": self.test_id})
        assert fields["test_id"] == self.test_id
        assert (
            cases.load_json_object(self.job / "start.json")["test_id"] == self.test_id
        )
        if endpoint == "status":
            if self.interrupt == "status":
                raise requests.ConnectionError("interrupted status")
            status = next(self.statuses)
            if status == "queued":
                self.clock.now += 2000
            if status == 599:
                return reply(599)
            return reply(body={"status": status})
        assert endpoint == "results"
        proof = cases.load_json_object(self.job / "provenance.json")
        self.row["request_sha256"] = proof["request_sha256"]
        stdout = (
            f"EVIDENCE {json.dumps(self.row)}\nROLLBACK {json.dumps(self.rollback)}"
        )
        return reply(
            body={
                "results": {
                    "test_id": self.test_id,
                    "completed": True,
                    "program_success": True,
                    "exit_code": 0,
                    "stdout": stdout,
                    "resources": {
                        "cpus": 2,
                        "cpus_requested": 2,
                        "cpu_throttled_periods": 0,
                    },
                    "usb": {"requested": True},
                }
            }
        )

    def run(self, *args):
        original = (self.job / "submission.json").read_bytes()
        try:
            rc = main(["run", "--live", "--working", str(self.work), *args])
        finally:
            assert (self.job / "submission.json").read_bytes() == original
            assert list(self.work.glob("runs/*/*/attempt-*/job")) == [self.job]
            assert not (self.job.parent / "fixture.json").exists()
        assert rc == 0
        fixtures = list(self.work.rglob("fixture.json"))
        for path in fixtures:
            result = cases.load_json_object(path.with_name("grade.json"))
            assert result["delivery"] == "UNVERIFIED" and not result["rankable"]
        return fixtures

    def check_tracking(self, expected):
        assert self.calls == expected
        if "results" in expected:
            summary = cases.load_json_object(self.job / "summary.json")
            assert summary["test_id"] == self.test_id
            assert summary["rollback"] == [self.rollback]


@pytest.fixture
def recovery(tmp_path, monkeypatch, prepared, capture):
    fake = RecoveryRig(tmp_path, prepared, capture)
    rig = native.rig
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + fake.clock.now)
    monkeypatch.setattr(time, "monotonic", lambda: fake.clock.now)
    monkeypatch.setattr(time, "sleep", fake.clock.sleep)
    monkeypatch.setenv("FW_RIG_SERVICE", SERVICE)
    monkeypatch.delenv("FW_RIG_SSH", raising=False)
    # Keep real Git subprocesses available to plan() and verify_job().
    monkeypatch.setattr(
        rig,
        "subprocess",
        SimpleNamespace(
            run=fake.lookup, SubprocessError=rig.subprocess.SubprocessError
        ),
    )
    monkeypatch.setattr(rig, "service_preflight", lambda *_: {})
    monkeypatch.setattr(requests, "get", lambda *a, **kw: pytest.fail("unexpected GET"))
    monkeypatch.setattr(requests, "post", fake.post)
    return fake


@pytest.fixture
def candidate(recovery, monkeypatch):
    root = recovery.work / "candidate"
    root.mkdir()
    head = cases.git("rev-parse", "HEAD")
    manifest = fake_image(root, "composite", commit=head)
    monkeypatch.setattr(builds, "inspect_build", lambda _: {})
    cases.write_once(
        manifest.with_name("inspection.json"), {"kind": "candidate", "commit": head}
    )
    recovery.case = cases.plan(
        "gpio8",
        manifest,
        board=recovery.case["board"],
        cpus=2,
        serial=recovery.case["recovery"],
    )[0]
    recovery.manifest = manifest
    return recovery


@pytest.mark.parametrize("receipt", ["tag", "id"])
def test_recovery_native_resume(recovery, receipt):
    recovery.retain(receipt)
    if receipt == "id":
        recovery.expire()
    # Explicit offline mode must leave ownership and receipts alone.
    assert main(["run", "--working", str(recovery.work)]) == 0
    assert not recovery.calls
    previous = campaign.retained_jobs(recovery.work, SERVICE)
    attempt, summary = previous[recovery.case["case_id"]]
    assert attempt == recovery.job.parent and grade(recovery.case, summary)["recovered"]
    expected = ["journal"] if receipt == "tag" else []
    recovery.check_tracking([*expected, "status", "results"])


@pytest.mark.parametrize(
    "fault,delivery",
    [
        (None, "PASS"),
        ("missing", "UNVERIFIED"),
        ("wire", "FAIL"),
        ("frames", "FAIL"),
        ("index", "FAIL"),
        ("discard", "FAIL"),
    ],
)
def test_recovery_interrupted_control_grade(recovery, monkeypatch, fault, delivery):
    """A restored board does not prove the retained capture was delivered."""
    monkeypatch.setattr(report, "CONTROL", recovery.case["build"])
    recovery.retain("id")
    recovery.expire()
    (pending,) = report.collect(recovery.work, "control")["attempts"]
    assert pending["kind"] == "incomplete" and not pending["rankable"]
    raw = recovery.raw
    if fault == "missing":
        del raw["end"]["reader"]["gpio_wire_bytes_received"]
    elif fault == "wire":
        raw["end"]["wire_bytes"] = raw["begin"]["wire_bytes"] + 1
    elif fault == "frames":
        raw["final_status"]["gpio_frames_produced"] = 1
        raw["final_reader"]["gpio_frames_received"] = 1
        raw["final_decoded"]["gpio"]["frames"] = 1
    elif fault == "index":
        raw["end"]["streams"]["gpio"]["index"] = (
            raw["begin"]["streams"]["gpio"]["index"] - 1
        )
    elif fault == "discard":
        raw["final_reader"]["boundary_blocks_discarded"] = 1

    previous = campaign.retained_jobs(recovery.work, SERVICE)
    campaign.check_recovery(previous, "control")
    (row,) = report.collect(recovery.work, "control")["attempts"]
    recovery.check_tracking(["status", "results"])
    for key in ("case_id", "attempt", "job_id", "request_sha256"):
        assert row[key] == pending[key]
    assert row["recovered"] and row["delivery"] == delivery
    assert row["rankable"] == (delivery == "PASS")
    assert row["pin_values"] == row["cadence"] == "UNVERIFIED"


def test_recovery_saved_id_does_not_authorize_next_window(recovery):
    recovery.retain("id")
    recovery.expire()
    assert recovery.run("--manifest", str(recovery.manifest))
    recovery.check_tracking(["status", "results"])
    summary = cases.load_json_object(recovery.job / "summary.json")
    result = grade(recovery.case, summary)
    assert result["recovered"] and result["delivery"] == "PASS"


@pytest.mark.parametrize("journal", ["accepted", "absent"])
def test_recovery_expired_tag(recovery, journal):
    recovery.retain("tag")
    recovery.expire()
    recovery.journal = journal
    assert recovery.run("--manifest", str(recovery.manifest))
    if journal == "absent":
        assert not (recovery.job / "start.json").exists()
        assert not (recovery.job / "summary.json").exists()
        recovery.check_tracking(["journal"])
    else:
        recovery.check_tracking(["journal", "status", "results"])
        assert (
            cases.load_json_object(recovery.job / "start.json")["recovered_from"]
            == "journal"
        )


def test_recovery_saved_id_without_manifest(recovery):
    recovery.retain("id")
    assert recovery.run()
    recovery.check_tracking(["status", "results"])


def test_recovery_missing_assignment(recovery):
    recovery.retain("tag")
    assignment = recovery.work / "assignment.json"
    assignment.rename(assignment.with_name("previous.json"))
    assert recovery.run("--manifest", str(recovery.manifest))
    recovery.check_tracking(["journal", "status", "results"])


def test_recovery_different_service_never_receives_receipt(recovery, monkeypatch):
    recovery.retain("tag")
    monkeypatch.setenv("FW_RIG_SERVICE", "http://different")
    assert recovery.run("--manifest", str(recovery.manifest))
    assert not recovery.calls
    assert not (recovery.job / "start.json").exists()


@pytest.mark.parametrize("damage", ["missing", "redirected", "mixed"])
def test_recovery_bad_attempt_holds_admission_but_tracks_others(recovery, damage):
    recovery.retain("id")
    # Make the damaged record sort before the accepted receipt.
    earlier = recovery.job.parent.with_name("attempt-0")
    earlier.mkdir()
    shutil.copyfile(recovery.job.parent / "case.json", earlier / "case.json")
    if damage == "missing":
        cases.write_once(earlier / "grade.json", {"recovered": True})
    else:
        shutil.copyfile(recovery.job.parent / "seal.json", earlier / "seal.json")
        if damage == "redirected":
            (earlier / "job").symlink_to(recovery.job, target_is_directory=True)
        else:
            shutil.copytree(recovery.job, earlier / "job")
            cases.write_once(earlier / "fixture.json", {})
    reason = "seal.json" if damage == "missing" else "unsafe retained job"
    with pytest.raises((ValueError, RuntimeError), match=reason):
        campaign.retained_jobs(recovery.work, SERVICE)
    recovery.check_tracking(["status", "results"])
    assert damage == "redirected" or not (earlier / "job/summary.json").exists()


@pytest.mark.parametrize("bad", ["[]", "null"])
def test_recovery_non_object_submission(recovery, bad):
    recovery.retain("id")
    earlier = recovery.job.parent.with_name("attempt-0")
    shutil.copytree(recovery.job.parent, earlier)
    (earlier / "job/submission.json").write_text(bad)
    recovery.expire()
    # Damage must inhibit admission, but only after following the other ID.
    with pytest.raises(ValueError, match="saved submission object"):
        campaign.retained_jobs(recovery.work, SERVICE)
    recovery.check_tracking(["status", "results"])
    assert not (earlier / "job/summary.json").exists()


@pytest.fixture
def interrupted_control(candidate, prepared, capture, monkeypatch):
    # Control sorts before gpio8. Use distinct cases so a duplicate case error
    # cannot hide a gate that incorrectly accepted the damaged tag as absent.
    control = RecoveryRig(candidate.work, prepared, capture)
    control.test_id = "cafe0001-1111-2222-3333-444444444444"
    control.clock = candidate.clock
    with monkeypatch.context() as patch:
        patch.setattr(requests, "post", control.post)
        control.retain("tag")
    monkeypatch.setattr(native.rig.subprocess, "run", control.lookup)
    return control


def check_damaged_submission(recovery, reason, *, candidate=None, **damage):
    if candidate:
        candidate.retain("id")
        receipts = {
            name: (candidate.job / name).read_bytes()
            for name in ("submission.json", "start.json")
        }
    saved = recovery.damage_submission(**damage)
    recovery.expire()
    try:
        with pytest.raises(ValueError, match=reason):
            previous = campaign.retained_jobs(recovery.work, SERVICE)
            campaign.check_recovery(
                previous, (candidate or recovery).case["experiment"]
            )
            pytest.fail(f"admission cleared after {recovery.calls}")
    finally:
        assert (recovery.job / "submission.json").read_bytes() == saved
        assert not (recovery.job / "start.json").exists()
        assert not (recovery.job / "summary.json").exists()
        assert "start" not in recovery.calls
        assert not recovery.clock.sleeps
        if candidate:
            candidate.check_tracking(["status", "results"])
            for name, original in receipts.items():
                assert (candidate.job / name).read_bytes() == original


def test_recovery_null_submission_time(interrupted_control, candidate):
    check_damaged_submission(
        interrupted_control,
        "submission timestamp",
        candidate=candidate,
        created_at=None,
    )
    assert not interrupted_control.calls


def test_recovery_non_string_submission_tag(interrupted_control, candidate):
    check_damaged_submission(
        interrupted_control, "submission", candidate=candidate, agent_name=7
    )
    assert not interrupted_control.calls


@pytest.fixture(
    params=[
        pytest.param(lambda tag: tag + "x", id="suffix"),
        pytest.param(lambda tag: tag[:-1], id="truncated"),
        pytest.param(lambda tag: "T" + tag[1:], id="wrong-prefix"),
        pytest.param(
            lambda tag: tag[:-1] + ("1" if tag[-1] == "0" else "0"), id="digit"
        ),
    ]
)
def damaged_tag(request, interrupted_control):
    return request.param(interrupted_control.tag)


@pytest.mark.parametrize("other_id", [False, True], ids=["alone", "with-id"])
def test_recovery_damaged_tag(interrupted_control, candidate, damaged_tag, other_id):
    check_damaged_submission(
        interrupted_control,
        "submission",
        candidate=candidate if other_id else None,
        agent_name=damaged_tag,
    )


@pytest.mark.parametrize("experiment", ["control", "gpio8"])
def test_recovery_damaged_tag_blocks_fresh_plan(
    interrupted_control, candidate, damaged_tag, experiment, monkeypatch
):
    # Keep the lease valid for both a retry and an unrelated fresh candidate.
    interrupted_control.damage_submission(agent_name=damaged_tag)
    manifest = (
        candidate.manifest if experiment == "gpio8" else interrupted_control.manifest
    )
    monkeypatch.setattr(requests, "post", interrupted_control.post)
    assert interrupted_control.run(
        "--experiment", experiment, "--manifest", str(manifest)
    )
    assert "start" not in interrupted_control.calls
    assert not (interrupted_control.job / "start.json").exists()
    assert not (interrupted_control.job / "summary.json").exists()


@pytest.mark.parametrize("accepted_late", [False, True])
def test_recovery_absent_tag_rechecked_under_fresh_plan(
    recovery, monkeypatch, accepted_late
):
    recovery.retain("tag")
    recovery.journal = "absent"
    recovery.raw["final_reader"]["queued_blocks"] = 1  # No subsequent window.

    def limits(service):
        assert service == SERVICE and recovery.calls == ["journal"]
        if accepted_late:
            recovery.journal = "accepted"
        return 2, {}

    def post(url, **kwargs):
        if url == SERVICE + "/start":
            assert not accepted_late
            assert kwargs["json"]["agent_name"] == recovery.tag
            recovery.calls.append("start")
            return reply(body={"test_id": recovery.test_id})
        return recovery.post(url, **kwargs)

    monkeypatch.setattr(native, "cpu_limit", limits)
    monkeypatch.setattr(requests, "post", post)
    assert recovery.run("--manifest", str(recovery.manifest))
    posts = [] if accepted_late else ["start"]
    recovery.check_tracking(["journal", "journal", *posts, "status", "results"])
    start = cases.load_json_object(recovery.job / "start.json")
    assert start["test_id"] == recovery.test_id
    assert start.get("recovered_from") == ("journal" if accepted_late else None)


def test_recovery_no_retry_for_absent_tag_without_manifest(recovery, monkeypatch):
    recovery.retain("tag")
    recovery.journal = "absent"
    monkeypatch.setattr(native.rig, "service_preflight", lambda _: pytest.fail("start"))
    assert recovery.run()
    recovery.check_tracking(["journal"])


def test_recovery_identity_sealed_before_start(recovery, monkeypatch):
    def preflight(service):
        (job,) = recovery.work.glob("runs/*/*/attempt-*/job")
        request = cases.load_json_object(job / "request.json")
        receipt = cases.load_json_object(job / "submission.json")
        assert request["submission"] == {
            key: receipt[key] for key in ("agent_name", "created_at")
        }
        assert report.sealed_request(job.parent, recovery.case)
        return {}

    monkeypatch.setattr(native.rig, "service_preflight", preflight)
    recovery.retain("tag")


def test_recovery_substituted_time(recovery):
    recovery.retain("tag")
    receipt = cases.load_json_object(recovery.job / "submission.json")
    recovery.journal = "absent"
    check_damaged_submission(
        recovery, "sealed request", created_at=receipt["created_at"] + 120
    )
    assert not recovery.calls


def test_recovery_id_survives_tag_damage(recovery):
    recovery.retain("id")
    saved = recovery.damage_submission(agent_name=recovery.tag + "x")
    recovery.expire()
    campaign.retained_jobs(recovery.work, SERVICE)
    recovery.check_tracking(["status", "results"])
    assert (recovery.job / "submission.json").read_bytes() == saved


@pytest.mark.parametrize(
    "receipt,journal", [("id", "absent"), ("tag", "accepted"), ("tag", "absent")]
)
def test_recovery_legacy_submission(recovery, monkeypatch, receipt, journal):
    # Prepare and interrupt a real native job in the old, unbound format.
    run = native.main

    def legacy(argv, **kwargs):
        kwargs.pop("bind_submission", None)
        return run(argv, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(native, "main", legacy)
        recovery.retain(receipt)
    assert "submission" not in cases.load_json_object(recovery.job / "request.json")
    saved = (recovery.job / "submission.json").read_bytes()
    recovery.journal = journal
    recovery.expire()
    if receipt == "tag" and journal == "absent":
        with pytest.raises(native.rig.InvalidSubmission, match="unsealed"):
            campaign.retained_jobs(recovery.work, SERVICE)
        with pytest.raises(native.rig.InvalidSubmission, match="unsealed"):
            native.main(["--resume", "--output", str(recovery.job)])
        recovery.check_tracking(["journal", "journal"])
        assert not (recovery.job / "start.json").exists()
    else:
        campaign.retained_jobs(recovery.work, SERVICE)
        lookup = ["journal"] if receipt == "tag" else []
        recovery.check_tracking([*lookup, "status", "results"])
    assert (recovery.job / "submission.json").read_bytes() == saved


def test_recovery_missing_receipt_after_preflight(recovery):
    recovery.retain("tag")
    path = recovery.job / "submission.json"
    path.rename(path.with_suffix(".saved"))
    with pytest.raises(ValueError, match="missing submission"):
        campaign.retained_jobs(recovery.work, SERVICE)
    with pytest.raises(ValueError, match="missing submission"):
        native.main(["--submit-prepared", "--output", str(recovery.job)])
    assert not recovery.calls and not path.exists()


def test_recovery_torn_start_preserved(recovery, monkeypatch):
    recovery.retain("tag")
    path = recovery.job / "start.json"
    path.write_bytes(b"{")

    def status(url, **kwargs):
        assert url == SERVICE + "/status"
        assert kwargs["json"]["test_id"] == recovery.test_id
        raise requests.ConnectionError("interrupted status")

    monkeypatch.setattr(requests, "post", status)
    with pytest.raises(requests.ConnectionError, match="interrupted status"):
        campaign.retained_jobs(recovery.work, SERVICE)
    recovery.check_tracking(["journal"])
    assert path.read_bytes() == b"{"


def test_recovery_native_rejects_damaged_tag(interrupted_control, damaged_tag):
    saved = interrupted_control.damage_submission(agent_name=damaged_tag)
    job = interrupted_control.job
    with pytest.raises(native.rig.InvalidSubmission, match="submission"):
        native.main(["--resume", "--output", str(job), "--service", SERVICE])
    assert not interrupted_control.calls
    assert (job / "submission.json").read_bytes() == saved


def test_recovery_before_candidate_planning(candidate):
    candidate.retain("id")
    try:
        candidate.run("--experiment", "gpio8")
    except ValueError as exc:
        # A missing image may still prevent fresh planning after reconciliation.
        assert str(exc) == "candidate must match this checkout"
    candidate.check_tracking(["status", "results"])
    assert cases.load_json_object(candidate.job.parent / "grade.json")["recovered"]


@pytest.mark.parametrize("fault", ["rollback", "undrained"])
def test_recovery_uncertain_inhibits_fresh_work(recovery, fault):
    recovery.retain("id")
    if fault == "rollback":
        recovery.rollback["board"]["usb_serial"] = "different"
    else:
        recovery.raw["final_reader"]["queued_blocks"] = 1
    assert recovery.run("--manifest", str(recovery.manifest))
    recovery.check_tracking(["status", "results"])
    result = cases.load_json_object(recovery.job.parent / "grade.json")
    assert not result["recovered"] and not result["rankable"]


@pytest.mark.parametrize("missing", [False, True], ids=["wrong-run", "missing-run"])
def test_recovery_requires_matching_stop(recovery, missing):
    recovery.retain("id")
    recovery.expire()
    final = recovery.raw["final_status"]
    if missing:
        del final["run_id"]
    else:
        final["run_id"] = recovery.raw["run_id"] + 1
    check_unresolved_stop(recovery, "UNVERIFIED" if missing else "FAIL")


@pytest.mark.parametrize(
    "section,key,value",
    [
        ("final_status", "state", True),
        ("final_status", "pending_frames", False),
        ("stop_counters", "packet_owned_depth", False),
        ("final_reader", "pending_requests", False),
        ("final_reader", "queued_blocks", False),
        ("final_reader", "queued_events", False),
        ("final_reader", "queued_loss_reports", False),
    ],
)
def test_recovery_boolean_stop(recovery, section, key, value):
    recovery.retain("id")
    recovery.expire()
    recovery.raw[section][key] = value
    check_unresolved_stop(recovery, "FAIL")


def check_unresolved_stop(recovery, delivery):
    previous = campaign.retained_jobs(recovery.work, SERVICE)
    recovery.check_tracking(["status", "results"])
    with pytest.raises(ValueError, match="unresolved restoration"):
        campaign.check_recovery(previous, recovery.case["experiment"])
    result = cases.load_json_object(recovery.job.parent / "grade.json")
    assert result["delivery"] == delivery
    assert not result["recovered"] and not result["rankable"]


def test_recovery_unreadable_journal_holds_admission(recovery):
    recovery.retain("tag")
    recovery.journal = "unreadable"
    assert recovery.run("--manifest", str(recovery.manifest))
    assert recovery.calls == ["journal"] * 21
    assert recovery.clock.sleeps == [30] * 20
    assert not (recovery.job / "start.json").exists()


@pytest.mark.parametrize("completed", [False, True])
def test_recovery_foreign_receipt(candidate, prepared, monkeypatch, completed):
    candidate.retain("id")
    path = candidate.job.parent / "grade.json"
    if completed:
        summary = campaign.follow(
            candidate.work, candidate.job.parent, candidate.case, SERVICE
        )
        save_grade(candidate.job.parent, candidate.case, summary)
        saved = path.read_bytes()
        candidate.calls.clear()
    candidate.expire()

    def control_only(case, *args, **kwargs):
        if case["experiment"] != "control":
            assert case == candidate.case
            assert candidate.calls == ([] if completed else ["status", "results"])
            pytest.fail("control attempted to grade another experiment")
        return grade(case, *args, **kwargs)

    monkeypatch.setattr(grading, "grade", control_only)
    assert candidate.run("--manifest", str(prepared[2]))
    if completed:
        assert not candidate.calls and path.read_bytes() == saved
    else:
        candidate.check_tracking(["status", "results"])
        assert not path.exists()


@pytest.mark.parametrize(
    "fault",
    ["missing", "evidence", "case", "undrained", "wrong-run", "boolean-depth", None],
)
def test_recovery_foreign_grade_gate(candidate, prepared, monkeypatch, fault):
    if fault == "undrained":
        candidate.raw["final_reader"]["pending_requests"] = 1
    if fault == "boolean-depth":
        candidate.raw["final_reader"]["queued_events"] = False
    if fault == "wrong-run":
        candidate.raw["final_status"]["run_id"] += 1
    attempt, summary = candidate.submit(None)
    if fault != "missing":
        save_grade(attempt, candidate.case, summary)
    if fault == "evidence":
        with (candidate.job / "summary.json").open("a") as handle:
            handle.write(" ")
    if fault in ("case", "wrong-run", "boolean-depth"):
        path = attempt / "grade.json"
        record = cases.load_json_object(path)
        if fault == "case":
            record["case_id"] = "wrong"
        else:
            # A previous grader could clear recovery despite invalid STOP evidence.
            record["recovered"] = True
        path.write_text(json.dumps(record))
    candidate.calls.clear()

    def limits(service):
        candidate.calls.append("limits")
        raise RuntimeError("stop before a new case")

    monkeypatch.setattr(native, "cpu_limit", limits)
    assert candidate.run("--manifest", str(prepared[2]))
    assert candidate.calls == (["limits"] if fault is None else [])
    assert (attempt / "grade.json").exists() == (fault != "missing")


def test_recovery_assignment_revoked_during_preflight(recovery, monkeypatch):
    def revoke(service):
        assert service == SERVICE
        owner = dict(recovery.owner, authorized=False)
        (recovery.work / "assignment.json").write_text(json.dumps(owner))
        return {}

    monkeypatch.setattr(native.rig, "service_preflight", revoke)
    with pytest.raises(ValueError, match="exclusive assignment"):
        recovery.submit(None)
    assert not recovery.calls
    assert not list(recovery.work.rglob("start.json"))


def test_recovery_599_accepted_then_queued(recovery):
    recovery.statuses = iter(["queued", "queued", 599, "running", "done"])
    attempt, summary = recovery.submit("599")
    recovery.check_tracking(["start", "journal", *(["status"] * 5), "results"])
    assert recovery.clock.sleeps == [30, 1, 1, 30, 1]
    assert grade(recovery.case, summary)["recovered"]
    recovery.calls.clear()
    completed = campaign.retained_jobs(recovery.work, SERVICE)
    assert completed == {recovery.case["case_id"]: (attempt, summary)}
    assert not recovery.calls


def test_recovery_599_absent_after_expiry(recovery):
    recovery.journal = "absent"
    with pytest.raises((ValueError, RuntimeError)):
        recovery.submit("599")
    recovery.check_tracking(["start", "journal"])
    assert recovery.clock.sleeps == [30]
    assert not (recovery.job / "start.json").exists()


def test_reject_redirected_attempts(tmp_path):
    (tmp_path / "runs").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError, match="unsafe"):
        cases.attempt_dir(tmp_path, cases.plan()[0])


def test_rate_outside_one_percent_and_incomplete_tail(capture):
    case, summary, raw = capture
    raw["end"]["time_ns"] += 200000000
    assert "gpio rate" in grade(case, summary)["failures"]
    del raw["final_status"]["pending_frames"]
    assert not grade(case, summary)["recovered"]


def test_both_active_streams():
    case = cases.plan()[0]
    case["cell"].update(streams="combined", gpio_rate_hz=2000000, rate_profile=5)
    summary = fixture(case, "offline")
    result = grade(case, summary)
    assert result["fixture_check"] == "PASS"
    assert result["metrics"]["logical_MB_s"] == 6
    summary["evidence"][0]["raw"]["final_status"]["adc_dma_error_events"] = 1
    assert grade(case, summary)["fixture_check"] == "FAIL"


def test_reject_changed_worker_before_start(tmp_path, prepared, monkeypatch):
    case, owner, manifest = prepared
    files = iter([{"worker.py": b"original"}, {"worker.py": b"changed"}])
    monkeypatch.setattr(native, "bundle_files", lambda _: next(files))
    monkeypatch.setattr(
        native.rig, "submit_program", lambda *a, **kw: pytest.fail("started")
    )
    with pytest.raises(ValueError, match="sources"):
        campaign.live_case(tmp_path, case, SERVICE, owner, manifest)


@pytest.fixture(scope="module")
def bank_records():
    from firmware.tools.stream131_static import CELL, simulate

    return {name: simulate(dict(CELL, bank=name)) for name in ("control", "walk")}


def bank_capture(capture, mode, records):
    """Use SDK command replies alongside independently constructed USB counts."""
    from copy import deepcopy

    from firmware.tools.stream131_static import CELL

    case, summary, raw = capture
    worker_case(
        capture,
        dict(CELL, bank=mode),
        case_settings(CELL).to_bytes().hex(),
        experiment="static",
    )
    raw["request"]["bank"] = {"mode": mode}
    raw["bank"] = {
        key: deepcopy(records[mode][key]) for key in ("commands", "drive_requests")
    }
    # Walk.prepare calls status, and enable also queries before mutating.
    prepare, writes, finish = (3, 9, 3) if mode == "walk" else (1, 0, 2)
    raw["status_latency"] = {"count": 1}
    for point, count, replies in (("begin", prepare, 1), ("end", prepare + writes, 2)):
        p = raw[point]
        p["wire_bytes"] += 64 * count
        p["reader"].update(
            bytes_read=p["wire_bytes"], responses_matched=replies + count
        )
    final = raw["final_reader"]
    total = prepare + writes + finish
    final["bytes_read"] += 64 * total
    final["responses_matched"] = 4 + total
    summary["test_id"] = "bank-job"
    return grade(case, summary)


@pytest.mark.parametrize("mode", ["control", "walk"])
def test_bank_combined_delivery(capture, bank_records, mode):
    case, summary, raw = capture
    result = bank_capture(capture, mode, bank_records)
    assert result["delivery"] == "PASS" and result["recovered"]
    assert result["rankable"]
    assert result.get("output_rankable", True) == (mode == "control")
    assert result["metrics"]["bank"]["electrical"] == "UNVERIFIED"
    assert result["metrics"]["logical_MB_s"] == pytest.approx(8, abs=0.001)
    assert result["totals"]["adc"]["items"]["decoded"] == 15_000_032
    assert result["totals"]["gpio"]["items"]["decoded"] == 60_000_032
    final = raw["final_reader"]
    final["responses_matched"] -= 1
    assert "responses_matched" in grade(case, summary)["failures"]
    final["responses_matched"] += 1
    final["bytes_read"] += 1
    assert "control and data bytes" in grade(case, summary)["failures"]
    final["bytes_read"] -= 1
    raw["final_decoded"]["adc"]["items"] -= 1
    assert grade(case, summary)["delivery"] == "FAIL"


@pytest.mark.parametrize(
    "fault",
    [
        "drive",
        "boolean",
        "op",
        "mode",
        "missing",
        "direction",
        "write",
        "fixture",
        "fault",
        "lease",
        "hold",
    ],
)
def test_no_drive_exclusions(capture, bank_records, fault):
    case, summary, raw = capture
    bank_capture(capture, "control", bank_records)
    commands = raw["bank"]["commands"]
    if fault == "drive":
        raw["bank"]["drive_requests"] = 1
    elif fault == "boolean":
        raw["bank"]["drive_requests"] = False
    elif fault == "mode":
        raw["request"]["bank"]["mode"] = "walk"
    elif fault == "missing":
        del raw["bank"]
    elif fault == "write":
        commands[1]["name"] = "write"
    elif fault == "lease":
        commands[-1]["ticket"] += 1
    elif fault == "hold":
        commands[-1]["hold_on_stop"] = False
    elif fault == "fixture":
        raw["request"]["bank"]["binding"] = [123, 7]
    else:
        commands[-1][fault] = 1
    result = grade(case, summary)
    assert not result["rankable"]
    assert result["delivery"] == ("UNVERIFIED" if fault == "missing" else "FAIL")


@pytest.mark.parametrize(
    "fault",
    [
        "absent",
        "fail",
        "private",
        "pass",
        "latch",
        "stale",
        "unlinked",
        "run_id",
        "case_id",
        "job_id",
        "request_sha256",
    ],
)
def test_walk_observation(capture, bank_records, fault):
    case, summary, raw = capture
    bank_capture(capture, "walk", bank_records)
    check_observation(case, summary, raw, fault)


def check_observation(case, summary, raw, fault):
    observation = {
        "case_id": case["case_id"],
        "job_id": summary["test_id"],
        "run_id": raw["run_id"],
        "request_sha256": summary["evidence"][0]["request_sha256"],
        "observer": "scope",
        "verdict": "FAIL",
        "reason": "wrong output state",
    }
    if fault == "private":
        observation["reason"] = "details at /private/record"
    elif fault == "pass":
        observation["verdict"] = "PASS"
    elif fault == "latch":
        observation["observer"] = "latch"
    elif fault == "stale":
        observation["expires_at"] = 1
    elif fault == "unlinked":
        observation = {"verdict": "FAIL"}
    elif fault in observation:
        observation[fault] = None
    if fault != "absent":
        summary["output_observations"] = observation
    result = grade(case, summary)
    assert result["delivery"] == "PASS" and result["rankable"]
    assert not result["output_rankable"]
    assert result["output"] == (
        "FAIL" if fault in ("fail", "private") else "UNVERIFIED"
    )
    assert result["output_exclusions"]
    assert ("wrong output state" in result["output_exclusions"]) == (fault == "fail")
    assert "/private/record" not in str(result)


@pytest.fixture
def walk_job(candidate, capture, bank_records):
    from firmware.tools.stream131_static import CELL

    manifest = cases.load_json_object(candidate.manifest)
    manifest["target"] = {"carrier": "bare"}
    usb = manifest["usb_profile"]
    usb["static_bank"] = [int(SERIAL), 7]
    pages = usb["experimental_rate_pages"]
    pages["stream_masks"].append(3)
    pages["rate_profiles"].append({"rate_profile": 0, "gpio_sample_rate_hz": 4_000_000})
    candidate.manifest.write_text(json.dumps(manifest))
    owner = candidate.owner
    owner["static_bank"] = {
        "serial": SERIAL,
        "id": 7,
        "carrier": "bare",
        "pins": list(range(16, 24)),
        "modes": ["static"],
        "loads": "isolated",
        "other_drivers": False,
        "observer": "scope",
        "expires_at": time.time() + 915,
        "recovery_sha256": owner["original_serial"]["hex_sha256"],
    }
    (candidate.work / "assignment.json").write_text(json.dumps(owner))
    case = candidate.case = cases.plan(
        "static",
        candidate.manifest,
        cell=dict(CELL, bank="walk"),
        board=candidate.case["board"],
        cpus=2,
        serial=candidate.case["recovery"],
    )[0]
    _, summary, raw = capture
    raw["board"]["build_id"] = case["build"]["build_id"]
    assert (
        bank_capture((case, summary, raw), "walk", bank_records)["delivery"] == "PASS"
    )
    return candidate


@pytest.mark.parametrize("receipt", ["id", "tag"])
def test_walk_resume_after_fixture_expiry(walk_job, receipt):
    job = walk_job
    job.retain(receipt)
    job.clock.now += 1000
    data = report.collect(job.work, "static")
    (pending,) = data["attempts"]
    assert pending["kind"] == "incomplete" and not pending["rankable"]
    assert data["missing_windows"] == 6 and job.tag in report.markdown(data)
    accepted = campaign.retained_jobs(job.work, SERVICE)
    campaign.check_recovery(accepted, "static")
    job.check_tracking(
        (["journal"] if receipt == "tag" else []) + ["status", "results"]
    )
    data = report.collect(job.work, "static")
    (row,) = data["attempts"]
    assert row["delivery"] == "PASS" and row["recovered"] and row["rankable"]
    assert not row["output_rankable"]
    assert data["missing_windows"] == 5
    text = report.markdown(data)
    assert "Independent output UNVERIFIED" in text
    assert "| PASS | UNVERIFIED | UNVERIFIED | False |" in text


@pytest.mark.parametrize("direct", [True, False])
def test_expired_walk_tag_cannot_restart(walk_job, direct):
    job = walk_job
    job.retain("tag")
    job.journal = "absent"
    job.clock.now += 1000
    assert campaign.assignment(job.work, SERVICE) == job.owner
    with pytest.raises(ValueError, match="expired"):
        if direct:
            native.main(["--resume", "--output", str(job.job), "--service", SERVICE])
        else:
            campaign.follow(
                job.work, job.job.parent, job.case, SERVICE, allow_start=True
            )
    job.check_tracking(["journal"])


def test_walk_fixture_expired_during_preflight(walk_job, monkeypatch):
    def expire(*args):
        walk_job.clock.now += 1000
        return {}

    monkeypatch.setattr(native.rig, "service_preflight", expire)
    with pytest.raises(ValueError, match="expired"):
        walk_job.submit(None)
    assert not walk_job.calls


def pattern_capture(capture, name):
    from firmware.tools.stream131_pattern import CELL, PROGRAMS

    case, summary, _ = capture
    case.update(pattern=name, program=PROGRAMS[name])
    summary["test_id"] = "input-only"
    return worker_case(
        capture, CELL, case_settings(CELL).to_bytes().hex(), experiment="pattern"
    )


@pytest.mark.parametrize(
    "fault", ["fail", "absent", "pass", "private", "latch", "stale", "job_id", "run_id"]
)
def test_pattern_observation(capture, fault):
    case, summary, raw = capture
    pattern_capture(capture, "walk")
    check_observation(case, summary, raw, fault)
    raw["pattern"] = {"simulator": {}}
    assert grade(case, summary)["delivery"] == "FAIL"


@pytest.mark.parametrize("fault", ["program", "bank", "armed", "ratio", "missing"])
def test_pattern_off_delivery(capture, fault):
    case, summary, raw = capture
    result = pattern_capture(capture, "off")
    assert result["delivery"] == "PASS" and result["rankable"]
    assert "output" not in result and "pattern" not in result["metrics"]
    if fault == "armed":
        raw["pattern"] = {"arm_requests": 1}
    elif fault == "bank":
        raw["request"]["bank"] = {"mode": "walk"}
    elif fault == "program":
        case["program"] = [0, 1, [[1, 1]]]
    elif fault == "missing":
        del raw["final_decoded"]["adc"]["items"]
    else:
        # All three final item counts and wire and payload totals still agree.
        raw["final_status"]["gpio_items_produced"] -= 1
        raw["final_decoded"]["gpio"]["items"] -= 1
        reader_snapshots(case, raw)
        assert grade(case, summary)["failures"] == ["pattern input ratio"]
    result = grade(case, summary)
    assert not result["rankable"]
    assert result["delivery"] == ("UNVERIFIED" if fault == "missing" else "FAIL")


@pytest.mark.parametrize("fault", ["lease", "missing", "held", "release"])
def test_walk_loss_blocks_recovery(capture, bank_records, fault):
    case, summary, raw = capture
    bank_capture(capture, "walk", bank_records)
    commands = raw["bank"]["commands"]
    if fault == "lease":
        commands[-3]["ticket"] += 1
    elif fault == "missing":
        del commands[-1]["direction"]
    elif fault == "held":
        commands[-3]["direction"] = 0
    else:
        commands[-1]["direction"] = 255
    result = grade(case, summary)
    assert not result["recovered"] and not result["rankable"]
    assert result["delivery"] == ("UNVERIFIED" if fault == "missing" else "FAIL")


@pytest.mark.parametrize("accepted", [False, True])
def test_walk_599_after_fixture_expiry(walk_job, monkeypatch, accepted):
    # The fixture, but not the board assignment, expires while waiting for
    # the journal after a 599. Only the accepted request can proceed.
    def post(url, **kwargs):
        if url.endswith("/start"):
            walk_job.post(url, **kwargs)
            return reply(599)
        return walk_job.post(url, **kwargs)

    monkeypatch.setattr(requests, "post", post)
    if accepted:
        attempt, summary = walk_job.submit(None)
        assert grade(walk_job.case, summary)["recovered"]
        assert attempt == walk_job.job.parent
        walk_job.check_tracking(["start", "journal", "status", "results"])
    else:
        walk_job.journal = "absent"
        with pytest.raises(ValueError, match="expired"):
            walk_job.submit(None)
        walk_job.check_tracking(["start", "journal"])
    assert walk_job.clock.sleeps == [30]
    assert campaign.assignment(walk_job.work, SERVICE) == walk_job.owner
