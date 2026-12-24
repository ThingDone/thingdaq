"""Exercise window capture, evidence integrity, units and repetition boundaries."""

import struct
import time
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
from thingdone_daq import _usb_contract as usb
from thingdone_daq import usb_simulator
from thingdone_daq._generated import protocol_v2_constants as v2
from thingdone_daq._generated import protocol_v3_constants as v3
from thingdone_daq.outputs import Outputs
from thingdone_daq.protocol_v2 import (
    TemperatureReading,
    decode_v2_frame,
    encode_v2_frame,
)
from thingdone_daq.reader import BackgroundReader
from thingdone_daq.transport import TransportDisconnectedError
from thingdone_daq.usb_bulk import _Status

from firmware.tests import rig_native_usb_benchmark as worker
from firmware.tests.rig_native_usb_benchmark import capture_request, case_settings
from firmware.tools import collect_composite_benchmark as collector
from firmware.tools import composite_usb_native_window as window
from firmware.tools import composite_usb_window_report as report
from firmware.tools.composite_usb_benchmark import make_plan
from firmware.tools.composite_usb_tuning import select_buffers
from firmware.tools.native_transitions import transition_cell
from firmware.tools.release140_grade import check_reader
from firmware.tools.release140_plan import cell as plan_cell
from firmware.tools.release140_static import CELL, check_bank
from firmware.tools.transition_peer import TransitionPeer


def test_shared_clock_unprimed_divider(monkeypatch):
    # Model a stock page with a divider. Current stock v3 only offers k=1.
    settings = case_settings(CELL)
    monkeypatch.setattr(v3, "SELECTABLE_CONFIGURATIONS", (settings.to_bytes(),))
    monkeypatch.setattr(v3, "EXPERIMENTAL_CONFIGURATIONS", ())
    for samples in (39, 40, 41, 42, 43, 44):
        raw = {
            "stop_counters": {
                "adc_pairs_captured": 10,
                "gpio_samples_captured": samples,
                "gpio_packer_samples_dropped": 0,
            },
            "final_status": {"adc_items_produced": 10, "gpio_items_produced": samples},
            "stop_tail_items": {"adc": 0, "gpio": 0},
        }
        error = window.shared_clock_error(settings, raw)
        assert (error is None) == (40 <= samples <= 43)


def test_shared_clock_only_checks_hardware_pairs():
    for name in ("adc", "gpio8", "gpio16"):
        assert (
            window.shared_clock_error(case_settings(transition_cell(name)), {}) is None
        )
    synthetic = case_settings(dict(CELL, source="synthetic"))
    assert window.shared_clock_error(synthetic, {}) is None


@pytest.mark.parametrize(
    "samples,expected", [(100, "r=1"), (101, "adc_pairs_captured")]
)
def test_live_shared_clock_rejects_skew_with_zero_tails(monkeypatch, samples, expected):
    # Exercise the physical STOP path using only the in-memory serial peer.
    peer = TransitionPeer()
    info = replace(peer.info(), simulated=False, hardware_serial="123456")
    monkeypatch.setattr(peer, "info", lambda: info)
    link = window.SimulatedBulkTransport(
        peer, policy=window.BATCHED, queue_capacity=65536
    )
    open_device = window.ThingDAQ.open
    monkeypatch.setattr(window.discovery, "enumerate_candidates", lambda **kw: [])
    monkeypatch.setattr(window.ThingDAQ, "open", lambda **kw: open_device(device=link))
    request = {
        "hardware_serial": info.hardware_serial,
        "build_id": info.build_id,
        "transport": "serial",
        "in_transfers": 4,
        "transfer_bytes": 16384,
        "warmup": 0,
        "duration": 0,
    }
    read_stop = window.read_stop_tail

    def skew(daq, raw):
        read_stop(daq, raw)
        raw["stop_counters"].update(
            adc_pairs_captured=101, gpio_samples_captured=samples
        )

    monkeypatch.setattr(window, "read_stop_tail", skew)
    raw = {"errors": []}
    window.capture_native(capture_request(request, transition_cell("adc+gpio8")), raw)
    assert raw["stop_tail_items"] == {"adc": 0, "gpio": 0}
    assert raw["final_status"]["adc_items_produced"] != 101
    assert raw["final_status"]["gpio_items_produced"] != samples
    (reason,) = raw["errors"]
    assert "shared-clock" in reason and expected in reason


@pytest.mark.parametrize(
    "seconds,refuse",
    [(10, None), (60, None), (600, None), (600, "temperature"), (600, "both")],
)
def test_campaign_diagnostics_outside_window(monkeypatch, seconds, refuse):
    campaign_window(monkeypatch, seconds, refuse)


@pytest.mark.parametrize("warmup", [0, 5])
@pytest.mark.parametrize(
    "error", [window.DeviceDisconnectedError, TransportDisconnectedError]
)
def test_disconnect_preserves_only_partial_usb_counters(monkeypatch, warmup, error):
    peer = TransitionPeer()
    request = {
        "hardware_serial": peer.info().hardware_serial,
        "build_id": "test",
        "transport": "usb",
        "in_transfers": 4,
        "transfer_bytes": 16384,
        "warmup": warmup,
        "duration": 60,
    }
    req = capture_request(request, transition_cell("gpio8"))
    req["simulate"] = True
    raw = {"errors": []}
    failure = error("disconnected")

    def disconnect(*args, **kwargs):
        raise failure

    monkeypatch.setattr(window.ThingDAQ, "read_block", disconnect)
    with pytest.raises(error) as caught:
        window.capture_native(req, raw, peer=peer)
    assert caught.value is failure
    assert ("begin" in raw) == (warmup == 0)
    assert not {"end", "final_reader", "final_status", "metrics"}.intersection(raw)
    partial = raw["usb_failure"]
    assert partial["time_ns"] >= raw["started_ns"]
    assert partial["transfers"]["in_bytes"] >= partial["reader"]["bytes_read"] > 0
    assert partial["parser"]["corruption_events"] == 0


def burst_clock(monkeypatch, interval):
    """Advance only the worker clock, one interval per simulated burst."""
    clock = Mock(wraps=time)
    clock.monotonic.return_value = 0
    clock.monotonic_ns.side_effect = lambda: round(clock.monotonic() * 10**9)
    grant = window.SimulatedBulkTransport.grant_burst

    def advance(link, frames):
        clock.link = link
        clock.monotonic.return_value += interval()
        grant(link, frames)

    monkeypatch.setattr(window, "time", clock)
    monkeypatch.setattr(window.SimulatedBulkTransport, "grant_burst", advance)
    return clock


@pytest.mark.parametrize("phase", ["warmup", "measurement"])
@pytest.mark.parametrize("direction", ["IN", "OUT"])
@pytest.mark.parametrize(
    "failure", [_Status.ERROR, _Status.STALL, _Status.NO_DEVICE], ids=lambda s: s.name
)
def test_failed_bulk_completion_in_native_worker(
    monkeypatch, phase, direction, failure
):
    peer = window.SeededDevice(140, experimental_rates=True, gpio8_index=True)
    request = {
        "hardware_serial": peer.info().hardware_serial,
        "build_id": "test",
        "transport": "usb",
        "in_transfers": 8,
        "transfer_bytes": 16384,
        "warmup": 5,
        "duration": 60,
    }

    def capture(req, raw):
        req["simulate"] = True
        window.capture_native(req, raw, peer=peer)

    # The first grant of each phase delivers IN data, then a STATUS write.
    clock = burst_clock(monkeypatch, lambda: 1)
    target = 1 if phase == "warmup" else request["warmup"] + 1
    get_status = usb_simulator._Transfer.getStatus
    accepted = {"IN": 0, "OUT": 0}
    injected = []

    def status(transfer):
        result = get_status(transfer)
        if result != _Status.COMPLETED or not transfer.actual:
            return result
        endpoint = "IN" if transfer.endpoint == usb.BULK_IN else "OUT"
        if (
            clock.monotonic.return_value == target
            and endpoint == direction
            and not injected
        ):
            injected.append(transfer.actual)
            return failure
        accepted[endpoint] += transfer.actual
        return result

    monkeypatch.setattr(worker, "capture_native", capture)
    monkeypatch.setattr(usb_simulator._Transfer, "getStatus", status)
    raw = worker.measure(request, plan_cell(8))
    (length,) = injected
    assert raw["board"]["simulated"]
    assert ("begin" in raw) == (phase == "measurement")
    (error,) = raw["errors"]
    assert ("read_block" if direction == "IN" else "daq.status()") in raw["traceback"]
    partial = raw["usb_failure"]
    transfers = partial["transfers"]
    # The foreground open check can beat the reader to the same IN failure.
    if error.startswith("DeviceDisconnectedError:"):
        assert partial["reader"]["disconnects"] == 1
        error = raw["reader_cause"]
    else:
        assert direction == "IN"
    assert error == (
        f"TransportDisconnectedError: USB transfer ended with {failure.name} "
        f"(bulk {direction}, generation {transfers['generation']}, reported bytes {length})"
    )
    assert transfers["out_bytes"] == accepted["OUT"]
    assert transfers["in_bytes"] == accepted["IN"] == partial["reader"]["bytes_read"]
    assert partial["parser"]["bytes_received"] == accepted["IN"]
    assert not {"end", "metrics", "stop_counters", "stop_tail_items"}.intersection(raw)
    assert not any(key.startswith("final_") for key in raw)


@pytest.mark.parametrize("seconds", [10, 60, 600])
def test_walk_diagnostics_outside_window(monkeypatch, seconds):
    campaign_window(monkeypatch, seconds, walk=True)


@pytest.mark.parametrize("phase", ["before", "running", "after"])
def test_native_temperature_ready_before_start(monkeypatch, phase):
    with monkeypatch.context() as m:
        immediate = campaign_window(m, 600)
    raw = campaign_window(monkeypatch, 600, delayed=phase)
    for key in ("begin", "end", "final_reader"):
        original, delayed = immediate[key], raw[key]
        if key != "final_reader":
            original, delayed = original["reader"], delayed["reader"]
        extra = int(phase == "before" or (phase == "running" and key == "final_reader"))
        assert delayed["responses_matched"] - original["responses_matched"] == extra
        data = (
            delayed["gpio_wire_bytes_received"] - original["gpio_wire_bytes_received"]
        )
        assert delayed["bytes_read"] - original["bytes_read"] == data + extra * 60
    probe = next(p for p in raw["temperature_probes"] if p["phase"] == phase)
    a, b = probe["attempts"]
    assert (a["status"], a["celsius"]) == ("NOT_READY", None)
    assert (b["status"], b["celsius"]) == ("VALID", 53.125)
    assert b["issue_ns"] - a["ack_ns"] == 7_000_000
    assert probe["end"]["responses_matched"] - probe["begin"]["responses_matched"] == 3
    assert raw["begin"]["time_ns"] - raw["started_ns"] == 5 * 10**9
    assert raw["status_latency"]["count"] == 1
    count = 3 if phase == "running" else 2
    assert raw["final_decoded"]["gpio"]["frames"] == count
    assert raw["final_status"]["gpio_frames_produced"] == count
    assert raw["stop_tail_items"] == {"gpio": 0, "adc": 0}


@pytest.mark.parametrize(
    "fault",
    [
        "attempts",
        "deadline",
        "late",
        "timeout",
        "refused",
        "health",
        "malformed",
        "invalid",
        "unsafe",
        "unavailable",
        "not-ready-value",
        "missing-value",
    ],
)
def test_native_temperature_blocks_start(monkeypatch, fault):
    peer = TransitionPeer()
    request = {
        "hardware_serial": peer.info().hardware_serial,
        "build_id": "test",
        "transport": "usb",
        "in_transfers": 8,
        "transfer_bytes": 16384,
        "warmup": 5,
        "duration": 600,
        "campaign": {"mode": "rle"},
    }
    req = capture_request(request, transition_cell("gpio8"))
    req["simulate"] = True
    raw = {"errors": [], "request": req}
    clock = burst_clock(monkeypatch, lambda: 1)
    start = Mock(side_effect=AssertionError("unexpected START"))
    monkeypatch.setattr(window.ThingDAQ, "start", start)
    timeouts = []
    original = BackgroundReader.request

    def observe(reader, kind, *args, **kwargs):
        if kind == v2.FrameKind.GET_RUNTIME_HEALTH_REQUEST and fault == "health":
            raise window.RequestTimeoutError(kind, 1, kwargs["timeout"])
        if kind != v2.FrameKind.GET_TEMPERATURE_REQUEST:
            return original(reader, kind, *args, **kwargs)
        timeouts.append(kwargs["timeout"])
        if fault == "timeout":
            raise window.RequestTimeoutError(kind, 2, kwargs["timeout"])
        if fault == "refused":
            return Mock(
                ok=False,
                request_id=2,
                kind=v2.FrameKind.GET_TEMPERATURE_RESPONSE,
                error_code=v2.ErrorCode.BUSY,
            )
        if fault == "late":
            clock.monotonic.return_value = 1
        sensor = v2.TemperatureStatus
        value = {
            "health": TemperatureReading(sensor.VALID, 42500),
            "late": TemperatureReading(sensor.VALID, 42500),
            "malformed": object(),
            "invalid": TemperatureReading(sensor.INVALID_CALIBRATION, None),
            "unsafe": TemperatureReading(sensor.VALID, 80000),
            "unavailable": TemperatureReading(sensor.UNAVAILABLE, None),
            "not-ready-value": TemperatureReading(sensor.NOT_READY, 42500),
            "missing-value": TemperatureReading(sensor.VALID, None),
        }.get(fault, TemperatureReading(sensor.NOT_READY, None))
        return Mock(ok=True, request_id=len(timeouts), value=value)

    def advance(seconds):
        # Independently exercise the count cap with a frozen clock.
        if fault != "attempts":
            clock.monotonic.return_value += seconds

    clock.sleep.side_effect = advance
    monkeypatch.setattr(BackgroundReader, "request", observe)
    with pytest.raises((TypeError, ValueError), match="pre-START|malformed before"):
        window.capture_native(req, raw, peer=peer)
    start.assert_not_called()
    assert "started_ns" not in raw and "begin" not in raw
    (probe,) = raw["temperature_probes"]
    assert len(probe["attempts"]) == len(timeouts)
    if fault == "attempts":
        assert len(timeouts) == 64 and clock.sleep.call_count == 63
    elif fault == "deadline":
        assert 1 < len(timeouts) < 64
        assert clock.monotonic_ns() == 10**9
        for attempt, timeout in zip(probe["attempts"], timeouts, strict=True):
            assert 0 < timeout <= 1
            assert attempt["issue_ns"] + round(timeout * 1e9) == 10**9
    else:
        assert timeouts == [1]
        clock.sleep.assert_not_called()
    if fault in ("timeout", "refused", "health"):
        assert len(raw["diagnostics_unavailable"]) == 1
    if fault == "late":
        assert probe["attempts"][0]["celsius"] == 42.5
        assert raw["temperatures"] == [None]


def test_temperature_readiness_does_not_retry_start(monkeypatch):
    failure = ValueError("refused START")
    start = Mock(side_effect=failure)
    monkeypatch.setattr(window.ThingDAQ, "start", start)
    with pytest.raises(ValueError) as caught:
        campaign_window(monkeypatch, 600, delayed="before")
    assert caught.value is failure
    start.assert_called_once()


def campaign_window(monkeypatch, seconds, refuse=None, *, walk=False, delayed=None):
    peer = TransitionPeer(static_bank=walk)
    cell = dict(CELL, bank="walk") if walk else transition_cell("gpio8")
    campaign = {"mode": "static" if walk else "rle"}
    if walk:
        # A SIM- serial cannot have a physical assignment. Bind only the
        # in-memory peer's fixture ID, keeping SDK ticket checks and USB I/O.
        def bind_simulated(outputs, serial, request):
            assert outputs._device.device_info.simulated and serial.startswith("SIM-")
            outputs._fixture = 1
            outputs._expires = time.time() + 3600

        monkeypatch.setattr(Outputs, "_bind_fixture", bind_simulated)
        campaign["bank"] = {"mode": "walk"}
    case = {
        "hardware_serial": peer.info().hardware_serial,
        "build_id": "test",
        "transport": "usb",
        "in_transfers": 4,
        "transfer_bytes": 16384,
        "read_size": 65536,
        "warmup": 5,
        "duration": seconds,
        "experiment": campaign["mode"],
        "campaign": campaign,
        "cell": cell,
    }
    req = capture_request(case, cell)
    req["simulate"] = True
    case["settings_hex"] = req["case"]["v3_settings_hex"]
    raw = {"errors": [], "request": req}

    def interval():
        # Warm up both streams and allow all nine measured writes.
        if walk:
            return seconds // 10 if "begin" in raw else 1
        return seconds if "begin" in raw else case["warmup"]

    calls = []
    starts = []
    start = window.ThingDAQ.start

    def observed_start(daq):
        starts.append(deepcopy(raw.get("temperatures")))
        return start(daq)

    monkeypatch.setattr(window.ThingDAQ, "start", observed_start)
    receive = peer.legacy.receive
    health = v2.FrameKind.GET_RUNTIME_HEALTH_REQUEST
    temperature = v2.FrameKind.GET_TEMPERATURE_REQUEST

    def diagnostic(data):
        frame = decode_v2_frame(data)
        kind = frame.header.kind
        calls.append((kind, peer.state.name, "end" in raw, "final_reader" in raw))
        if walk and peer.state.name == "RUNNING":
            assert peer.latch_trace[-1][1:] == (133, 255)
        if (
            refuse
            and peer.state.name == "RUNNING"
            and (kind == temperature or refuse == "both")
        ):
            return (peer.legacy._typed_error(frame, v2.ErrorCode.BUSY),)
        if kind != temperature:
            return receive(data)
        phase = ("before", "running", "after")[len(raw["health_samples"]) - 1]
        status, value = v2.TemperatureStatus.VALID, 42500
        if delayed == phase:
            if calls[-2][0] == health:
                status, value = v2.TemperatureStatus.NOT_READY, 0
            else:
                value = 53125
        return (
            encode_v2_frame(
                v2.FrameKind.GET_TEMPERATURE_RESPONSE,
                struct.pack("<BBHBBHi", 0, 0, 0, status, 0, 0, value),
                request_id=frame.header.request_id,
                run_id=peer.run_id,
            ),
        )

    clock = burst_clock(monkeypatch, interval)

    def advance(seconds):
        clock.monotonic.return_value += seconds

    clock.sleep.side_effect = advance
    read_block = window.ThingDAQ.read_block

    def read_during_wait(daq, *, timeout=None):
        if "end" in raw:
            # Supply a real frame while the sensor is busy, outside the window.
            advance(timeout)
            clock.link.request_stream_frame()
            timeout = 1
        return read_block(daq, timeout=timeout)

    if delayed == "running":
        monkeypatch.setattr(window.ThingDAQ, "read_block", read_during_wait)
    monkeypatch.setattr(peer.legacy, "receive", diagnostic)
    window.capture_native(req, raw, peer=peer)
    assert not raw["errors"] and raw["board"]["simulated"]
    assert raw["end"]["time_ns"] - raw["begin"]["time_ns"] == seconds * 10**9
    tail = (v2.FrameKind.GET_STATUS_REQUEST, "STOPPED", True, True)
    if seconds == 600:
        assert starts == [
            [
                {
                    "phase": "before",
                    "status": "VALID",
                    "celsius": 53.125 if delayed == "before" else 42.5,
                }
            ]
        ]
        expected_calls = [
            (health, "STOPPED", False, False),
            (temperature, "STOPPED", False, False),
            (health, "RUNNING", True, False),
            (temperature, "RUNNING", True, False),
            tail,
            (health, "STOPPED", True, True),
            (temperature, "STOPPED", True, True),
        ]
        if delayed:
            index = {"before": 1, "running": 3, "after": 6}[delayed]
            expected_calls.insert(index, expected_calls[index])
        assert calls == expected_calls
        assert [bool(h) for h in raw["health_samples"]] == [
            True,
            refuse != "both",
            True,
        ]
        assert raw["temperatures"] == [
            None
            if refuse and phase == "running"
            else {
                "phase": phase,
                "status": "VALID",
                "celsius": 53.125 if delayed == phase else 42.5,
            }
            for phase in ("before", "running", "after")
        ]
    else:
        assert calls == [tail]
        assert "health_samples" not in raw and "temperatures" not in raw
        assert "temperature_probes" not in raw

    def expect(record, key, value):
        assert record[key] == value

    failures, missing = [], []
    if walk:
        assert "diagnostics_unavailable" not in raw
        check_bank("walk", raw, failures, missing)
    check_reader(case, raw, expect, failures, missing)
    assert not failures and not missing, (failures, missing)
    return raw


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


def test_snapshot_backlog_is_checked_before_stop(capture, monkeypatch):
    from thingdone_daq import HostQueueLoss, ThingDAQ
    from thingdone_daq._generated.protocol_constants import FrameKind, Source

    calls = []
    blocks = ThingDAQ.blocks

    def tail(daq, count):
        calls.append(("drain", count))
        yield from blocks(daq, count)
        yield HostQueueLoss(
            kind=FrameKind.GPIO_DATA,
            source=Source.HARDWARE,
            run_id=1,
            first_sequence=0,
            last_sequence=0,
            first_sample_ticks=0,
            end_sample_ticks=16128,
            dropped_blocks=1,
            dropped_items=2016,
            period_ticks=8,
            frame_item_count=2016,
        )

    stop = ThingDAQ.stop

    def record_stop(daq):
        calls.append(("stop", None))
        return stop(daq)

    monkeypatch.setattr(ThingDAQ, "blocks", tail)
    monkeypatch.setattr(ThingDAQ, "stop", record_stop)
    _, path = capture()
    _, raw, _ = collector.load_run(path)
    assert calls[:2] == [("drain", raw["pre_stop_queued_blocks"]), ("stop", None)]
    assert raw["gaps"]["HostQueueLoss"]["events"] == 1
    assert "parser, sequence or host queue loss" in raw["errors"]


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


@pytest.fixture
def screen(capture, monkeypatch, tmp_path):
    """A deterministic fixture for a scheduled GPIO8 screen, kept in pytest's tmpdir."""

    def fake_capture(req, raw):
        raw["host"].update(cpu_affinity=[0], cpu_model="fixture CPU")
        raw.update(
            board={
                "hardware_serial": req["hardware_serial"],
                "simulated": False,
                "build_id": req["build"]["build_id"],
            },
            applied_settings_hex=req["case"]["v3_settings_hex"],
            started_ns=10**9,
            usb={
                "controller": "xhci",
                "port_path": "1-2",
                "negotiated_mbps": 480,
                "configuration_value": 1,
            },
            stop_latency_seconds=0.01,
        )
        status = {
            "state": 3,
            "run_id": 9,
            "gpio_items_dropped": 0,
            "gpio_frames_dropped": 0,
        }
        for boundary, t, wire, useful in (
            ("begin", 6, 7_000_000, 5_000_000),
            ("end", 36, 52_000_000, 35_000_000),
        ):
            raw[boundary] = {
                "time_ns": t * 10**9,
                "wire_bytes": wire,
                "decoded_bytes": useful,
                "streams": {"gpio": {"items": useful}},
                "status": status.copy(),
                "checksum_errors": 0,
                "sequence_errors": 0,
                "parser_errors": 0,
            }
        raw["final_status"] = {**status, "state": 1, "pending_frames": 0}
        raw.update(
            gaps={},
            final_parser={"corruption_events": 0, "checksum_errors": 0},
            final_reader={
                "host_block_queue_drops": 0,
                "host_event_queue_drops": 0,
                "loss_report_queue_drops": 0,
            },
        )

    monkeypatch.setattr(collector, "capture_native", fake_capture)
    # Use the collector's normal physical request path with a declared fixture.
    context = tmp_path / "context.json"
    collector.write_json(
        context,
        {
            "input_condition": "disconnected",
            "hardware_serial": "12345",
            "input_map": {f"D{i}": "fixture" for i in range(6, 14)},
            "host_load_condition": "idle",
            "power_profile": "performance",
            "stimulus_id": "fixture",
            "stimulus_configuration": "GPIO8",
        },
    )
    code, path = capture(
        extra=[
            "--repetition",
            "0",
            "--hardware-serial",
            "12345",
            "--duration",
            "30",
            "--warmup",
            "5",
            "--context",
            str(context),
        ],
        simulate=False,
    )
    assert code == 0
    req, raw, ref = collector.load_run(path)
    return req, raw, ref


def test_normalize_scheduled_screen_uses_only_measured_deltas(screen):
    result = report.summarize([screen])
    (row,) = result["runs"]
    (group,) = result["groups"]
    assert (group["evidence_kind"], group["result"]) == ("physical", "OBSERVED")
    metrics = row["metrics"]
    assert metrics["host_window_seconds"] == 30
    assert metrics["wire_bytes"] == 45_000_000 and metrics["wire_MB_s"] == 1.5
    assert metrics["gpio_items"] == metrics["useful_payload_bytes"] == 30_000_000
    assert (
        metrics["gpio_host_items_s"] == 1_000_000
        and metrics["useful_payload_MB_s"] == 1
    )
    assert metrics["in_completions"] is None and row["null_reasons"]["in_completions"]


@pytest.mark.parametrize(
    "section,field",
    [
        ("end", "wire_bytes"),
        ("begin", "decoded_bytes"),
        ("end", "checksum_errors"),
        ("final_status", "run_id"),
        ("final_status", "pending_frames"),
        ("raw", "started_ns"),
        ("raw", "stop_latency_seconds"),
        ("final_reader", "host_event_queue_drops"),
        ("raw", "final_parser"),
    ],
)
def test_partial_physical_screen_stays_unverified(screen, section, field):
    _, raw, _ = screen
    del (raw if section == "raw" else raw[section])[field]
    result = report.summarize([screen])
    assert result["runs"][0]["result"] == result["groups"][0]["result"] == "UNVERIFIED"
    assert result["runs"][0]["unavailable"]


@pytest.mark.parametrize(
    "fault", ["short-warmup", "short-window", "wrong-run", "undrained", "loss", "crc"]
)
def test_failed_physical_screen_stays_failed(screen, fault):
    _, raw, _ = screen
    if fault == "short-warmup":
        raw["started_ns"] += 1
    elif fault == "short-window":
        raw["end"]["time_ns"] -= 1
    elif fault == "wrong-run":
        raw["final_status"]["run_id"] += 1
    elif fault == "undrained":
        raw["final_status"]["pending_frames"] = 1
    elif fault == "loss":
        raw["end"]["status"]["gpio_items_dropped"] += 1
    else:
        raw["end"]["checksum_errors"] += 1
    result = report.summarize([screen])
    assert result["runs"][0]["result"] == result["groups"][0]["result"] == "FAILED"


def test_simulation_cannot_complete_physical_repetitions(screen):
    req, raw, ref = screen
    rows = []
    for rep in (1, 2, 3):
        request = {
            **req,
            "phase": "measured",
            "repetition": rep,
            "request_id": str(rep),
            "window_seconds": 60,
            "duration": 60,
            "simulate": rep != 2,
        }
        observation = deepcopy(raw)
        observation["end"]["time_ns"] += 30 * 10**9
        observation["board"]["simulated"] = request["simulate"]
        rows.append((request, observation, ref))
    groups = report.summarize(rows)["groups"]
    assert {
        (g["evidence_kind"], tuple(g["request_ids"]), g["result"]) for g in groups
    } == {("simulation", ("1", "3"), "UNVERIFIED"), ("physical", ("2",), "UNVERIFIED")}


def test_matched_native_pair_retains_comparison_inputs(capture):
    rows = []
    for condition in ("native-serial", "native-vendor"):
        code, path = capture(condition)
        assert code == 0
        rows.append(report.normalize(*collector.load_run(path)))
    serial, vendor = rows
    assert serial["request"]["pair_id"] == vendor["request"]["pair_id"]
    assert (
        serial["request"]["build"]["firmware_sha256"]
        != vendor["request"]["build"]["firmware_sha256"]
    )
    required = make_plan()["policy"]["required_equal_observations"]
    assert {k: serial["observations"][k] for k in required} == {
        k: vendor["observations"][k] for k in required
    }
    assert serial["evidence_kind"] == vendor["evidence_kind"] == "simulation"
    assert "negotiated_speed_mbps" in serial["missing_comparison_fields"]
    req, raw, ref = collector.load_run(path)
    raw["host"]["host_id"] = "other-worker"
    other = report.normalize(req, raw, ref)
    assert [
        k for k in required if serial["observations"][k] != other["observations"][k]
    ] == ["host_id"]


def test_tampered_request_rejected_by_report(capture, tmp_path):
    _, path = capture()
    req, _, _ = collector.load_run(path)
    collector.write_json(path / "request.json", {**req, "simulate": False})
    with pytest.raises(ValueError, match="hash mismatch"):
        collector.main(["report", str(path), "--output", str(tmp_path / "summary")])
    assert not (tmp_path / "summary").exists()


def test_browser_window_requires_final_worker_loss_counters(screen):
    req, raw, ref = screen
    req["transport"] = "webusb"
    raw["final_loss"] = {
        "checksum_errors": 0,
        "sequence_errors": 0,
        "parser_errors": 0,
        "missing_items": "0",
    }
    assert report.normalize(req, raw, ref)["result"] == "OBSERVED"
    raw["final_loss"]["missing_items"] = "3"
    assert report.summarize([screen])["groups"][0]["result"] == "FAILED"
    del raw["final_loss"]["missing_items"]
    row = report.normalize(req, raw, ref)
    assert row["result"] == "UNVERIFIED" and "missing_items" in row["unavailable"]


def test_normalized_single_missing_item_disqualifies_fastest_capacity_arm(screen):
    req, raw, provenance = screen
    req.update(transport="usb", phase="measured", window_seconds=60, duration=60)
    capacity = next(
        (key, case)
        for key, case in make_plan()["workload_cells"].items()
        if case["workload"] == "capacity" and case["condition"] == "native-vendor"
    )
    req["cell"], req["case"] = capacity
    raw["applied_settings_hex"] = req["case"]["v3_settings_hex"]
    req["stimulus"] = "capacity fixture"
    policy = collector.evidence.load_json_object(collector.POLICY)["buffer_tuning"]
    rows = []
    for depth in (4, 2):
        cfg = collector.transfer_configuration(
            policy, req["controls"], "usb", "control", 16384, depth
        )
        request = dict(
            req,
            controls={**req["controls"], "vendor": cfg["host"]},
            buffer_tuning=cfg,
            tuning_policy_sha256="fixture",
        )
        for boundary, seconds, frames in (("begin", 6, 1), ("end", 66, 300)):
            snap = raw[boundary]
            snap.update(
                time_ns=seconds * 10**9,
                verified_capacity_frames=frames,
                transfers=cfg["host"],
                cpu_ns=seconds * 1000,
                diagnostics={
                    "usb_irq_cycles": seconds,
                    "bulk_io_cycles": seconds,
                    "peak_pending_bytes": 512,
                },
            )
        raw["end"]["decoded_bytes"] = 60_000_000 if depth == 4 else 120_000_000
        for rep in (1, 2, 3):
            request = dict(request, repetition=rep, request_id=f"{depth}-{rep}")
            rows.append(report.normalize(request, raw, provenance))
    assert all(row["result"] == "OBSERVED" for row in rows)
    assert select_buffers(rows)["comparisons"][0]["selected"] == cfg
    raw["gaps"] = {"StreamGap": {"events": 1, "missing_items": 1, "missing_frames": 0}}
    rows[-1] = report.normalize(request, raw, provenance)
    assert rows[-1]["result"] == "FAILED"
    assert (
        rows[-1]["metrics"]["useful_payload_MB_s"]
        > rows[0]["metrics"]["useful_payload_MB_s"]
    )
    assert select_buffers(rows)["comparisons"][0]["selected"]["control"]


def test_rate_pair_ids_distinguish_rates_and_match_display_arms(
    capture, monkeypatch, tmp_path
):
    monkeypatch.setattr(collector, "window_build", lambda *args, **kwargs: {})
    pairs = {}
    for rate in (2_000_000, 4_000_000):
        for display in ("off", "on"):
            condition = f"browser-vendor-{display}"
            cell = f"rate/{condition}-combined-gpio16-high-transition/{rate}"
            output = tmp_path / f"{rate}-{display}"
            code, _ = capture(
                condition,
                ["--transport", "webusb", "--cell", cell, "--output", str(output)],
            )
            # The fixture's manifest has no high-rate pages. Admission still seals the request.
            assert code == 2
            req, _, _ = collector.load_run(output)
            pairs[rate, display] = req["pair_id"]
        assert pairs[rate, "off"] == pairs[rate, "on"]
    assert pairs[2_000_000, "off"] != pairs[4_000_000, "off"]
