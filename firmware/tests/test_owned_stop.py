"""Drive the owned native window through a real SDK reader and simulated libusb."""

import time
from contextlib import nullcontext
from dataclasses import replace
from unittest.mock import Mock

import pytest
from thingdone_daq import session_v3
from thingdone_daq._generated import protocol_v2_constants as v2
from thingdone_daq._generated import protocol_v3_constants as v3
from thingdone_daq.client import UnexpectedMessageError
from thingdone_daq.protocol_v3 import (
    decode_v3_frame,
    encode_gpio_payload,
    encode_v3_frame,
)
from thingdone_daq.reader import BackgroundReader, StreamStoppedError
from thingdone_daq.simulator import SimulatedDevice
from thingdone_daq.simulator_v3 import SimulatedV3Device

from firmware.tests.rig_native_usb_benchmark import case_settings
from firmware.tools import composite_usb_native_window as window
from firmware.tools.native_transitions import transition_cell
from firmware.tools.release140_cases import DEFAULT_CELL
from firmware.tools.release140_grade import check_control_bytes

# SimulatedV3Device emits protocol maxima, larger than firmware packet pages.
FRAME_ITEMS = {"gpio": v3.MAX_LOGICAL_PAYLOAD_BYTES, "adc": v3.MAX_ADC_PAIRS}


@pytest.fixture
def combined_tail():
    # One completed GPIO DMA block holds 16 more samples than a v3 packet.
    return {
        "stop_tail_items": {"adc": 193, "gpio": 3457},
        "final_status": {
            "adc_items_produced": 18049248,
            "gpio_items_produced": 18043200,
        },
        "stop_counters": {
            "adc_items_generated": 18049248,
            "adc_pairs_delivered": 18049248,
            "adc_pairs_transmitted": 18049248,
            "adc_pairs_captured": 18049441,
            "adc_raw_pairs_lost": 193,
            "adc_items_dropped": 193,
            "adc_incomplete_buffers": 1,
            "adc_incomplete_conversions": 0,
            "adc_completion_mismatches": 0,
            "adc_overwritten_conversions": 0,
            "adc_raw_drop_pairs_projected": 0,
            "adc_raw_ring_overruns": 0,
            "adc_stop_errors": 0,
            "gpio_items_generated": 18043200,
            "gpio_samples_delivered": 18045984,
            "gpio_samples_transmitted": 18043200,
            "gpio_samples_captured": 18049441,
            "gpio_raw_samples_lost": 3457,
            "gpio_packer_samples_dropped": 2784,
            "gpio_items_dropped": 6241,
            "gpio_raw_drop_samples_projected": 0,
            "gpio_packer_drop_samples_projected": 0,
            "gpio_raw_ring_overruns": 0,
            "gpio_stop_errors": 0,
        },
    }


@pytest.mark.parametrize("stream", ["adc", "gpio"])
def test_combined_stop_requires_exact_conservation(combined_tail, stream):
    settings = case_settings(transition_cell("adc+gpio8"))
    check = window.stop_tail_errors
    assert check(settings, combined_tail, stream) == []
    counters = combined_tail["stop_counters"]
    for key, value in list(counters.items()):
        if key.startswith(stream) and key not in (
            "adc_completion_mismatches",
            "adc_incomplete_conversions",
            "adc_incomplete_buffers",
        ):
            counters[key] += 1
            assert check(settings, combined_tail, stream), key
            counters[key] = value
    assert check(replace(settings, source=v3.Source.SYNTHETIC), combined_tail, stream)
    assert check(
        case_settings(transition_cell("gpio8" if stream == "gpio" else "adc")),
        combined_tail,
        stream,
    )


@pytest.mark.parametrize("tail", [152, 2015, 2016])
def test_dual_bank_stop_requires_bounded_matched_partial(combined_tail, tail):
    settings = case_settings(transition_cell("gpio16"))
    produced = 1108800
    combined_tail["stop_tail_items"]["gpio"] = tail
    combined_tail["final_status"]["gpio_items_produced"] = produced
    counters = combined_tail["stop_counters"]
    counters.update(
        gpio_items_generated=produced,
        gpio_items_dropped=tail,
        gpio_samples_delivered=produced,
        gpio_samples_transmitted=produced,
        gpio_samples_captured=produced + tail,
        gpio_raw_samples_lost=tail,
        gpio_packer_samples_dropped=0,
    )
    assert bool(window.stop_tail_errors(settings, combined_tail, "gpio")) == (
        tail >= 2016
    )
    counters["gpio_samples_captured"] += 1
    assert window.stop_tail_errors(settings, combined_tail, "gpio")


def test_standalone_packer_remainder_requires_whole_dma_blocks(combined_tail):
    settings = case_settings(transition_cell("gpio8"))
    combined_tail["stop_tail_items"]["gpio"] = 0
    counters = combined_tail["stop_counters"]
    counters.update(
        gpio_raw_samples_lost=0, gpio_samples_captured=18045984, gpio_items_dropped=2784
    )
    assert not window.stop_tail_errors(settings, combined_tail, "gpio")
    for key in (
        "gpio_samples_delivered",
        "gpio_samples_captured",
        "gpio_packer_samples_dropped",
        "gpio_items_dropped",
    ):
        counters[key] += 1
    assert window.stop_tail_errors(settings, combined_tail, "gpio")


class StopPeer(window.SeededDevice):
    """Order wire bytes by command, independent of reader thread scheduling."""

    def __init__(self, **modes):
        super().__init__(131, experimental_rates=True, **modes)
        self.legacy = SimulatedDevice(protocol_version=2)
        self.fault = None
        self.streams = 1
        self.states = []

    def begin_host_session(self):
        super().begin_host_session()
        self.legacy.begin_host_session()
        self.expired = False

    def _gpio_payload(self, first, count, sequence):
        if self.settings.source == v3.Source.SYNTHETIC:
            return SimulatedV3Device._gpio_payload(self, first, count, sequence)
        return b"\x55\xaa" * (count // 2)

    def status(self):
        result = super().status()
        if (
            self.fault == "total"
            and result.run_id
            and result.state == v3.DeviceState.STOPPED
        ):
            return replace(result, gpio_items_produced=result.gpio_items_produced + 1)
        return result

    def stop_tail(self, data):
        # The worker has consumed its backlog snapshot. Put one complete
        # frame ahead of STOP_RESPONSE and hold the other for DRAINING.
        before = self.next_data_frame()
        self.late = self.next_data_frame()
        if self.fault == "partial":
            header = decode_v3_frame(self.late).header
            self._items[1] -= header.item_count - 16
            self.late = encode_v3_frame(
                header.kind,
                encode_gpio_payload(
                    ([5, 10] if self.settings.gpio_width_bits == 4 else [0x55, 0xAA])
                    * 8,
                    width_bits=self.settings.gpio_width_bits,
                    policy=v3.GpioPolicy.RAW,
                ),
                flags=header.flags,
                run_id=header.run_id,
                sequence=header.sequence,
                first_sample_ticks=header.first_sample_ticks,
                item_count=16,
            )
        if self.fault == "extra":
            self.extra = self.late
        self.set_transport_pending_data(True)
        stop = super().receive(data)
        self.states.append(self.state)
        if self.fault == "missing":
            return stop
        if self.fault == "duplicate":
            self.late = before  # Equal totals, repeated sequence and position.
        elif self.fault in ("wrong-run", "sequence", "position", "content", "gap"):
            frame = decode_v3_frame(self.late)
            header = frame.header
            payload = bytearray(frame.payload)
            flags = header.flags
            if self.fault == "content":
                payload[-1] ^= 1  # Re-encode with a correct Adler-32.
            if self.fault == "gap":
                flags |= v3.FrameFlag.GAP_BEFORE
            self.late = encode_v3_frame(
                header.kind,
                bytes(payload),
                flags=flags,
                run_id=header.run_id + (self.fault == "wrong-run"),
                sequence=header.sequence + (self.fault == "sequence"),
                first_sample_ticks=header.first_sample_ticks
                + (self.fault == "position"),
                item_count=header.item_count,
            )
        elif self.fault == "corrupt":
            damaged = bytearray(self.late)
            damaged[-5] ^= 1  # Last payload byte, original Adler-32 trailer.
            self.late = bytes(damaged)
        return (before, *stop)

    def receive(self, data):
        # BATCHED writes fit a complete command. Keep the worker's v2 tail query.
        if data[v2.HEADER_VERSION_OFFSET] == v2.PROTOCOL_VERSION:
            return self.legacy.receive(data)
        kind = decode_v3_frame(data).header.kind
        if kind == v3.FrameKind.START_REQUEST:
            self.states.clear()  # Exclude the previous run's reconnect STATUS.
        if kind == v3.FrameKind.STOP_REQUEST:
            if self.state == v3.DeviceState.RUNNING and self.fault != "no-tail":
                return self.stop_tail(data)
            if self.fault == "extra" and self.run_id:
                # A duplicate reaches the reader during context-manager close.
                return (self.extra, *super().receive(data))
            if self.expired:
                # Let context cleanup succeed after the failed first STOP.
                self.set_transport_pending_data(False)
        if kind == v3.FrameKind.GET_STATUS_REQUEST and self.run_id:
            if self.state == v3.DeviceState.RUNNING:
                if self.status().gpio_frames_produced == 2:
                    # The end snapshot sees a real backlog, one block per stream.
                    queued = tuple(self.next_data_frame() for _ in range(self.streams))
                    return (*queued, *super().receive(data))
            else:
                if self.state == v3.DeviceState.DRAINING and self.late is None:
                    self.set_transport_pending_data(False)
                self.states.append(self.state)
                if self.state == v3.DeviceState.DRAINING:
                    draining = super().receive(data)
                    if self.fault == "timeout":
                        self.expired = True
                        return draining
                    late, self.late = self.late, None
                    if self.fault == "host-tail":
                        # Already transmitted but still buffered host-side.
                        self.host_tail = late
                        return draining
                    return (*draining, late)
        return super().receive(data)


def capture(
    monkeypatch,
    fault=None,
    *,
    combined=False,
    control=False,
    synthetic=False,
    workload=None,
    peer=None,
    qualification=None,
):
    if peer is None:
        peer = StopPeer()
    if control:
        # Recreate the original SDK boundary without excluding any release image.
        monkeypatch.setattr(
            window, "_defer_stop_boundary", lambda reader: nullcontext()
        )
    peer.fault = fault
    peer.streams = 2 if combined else 1
    cell = DEFAULT_CELL.copy()
    if qualification:
        cell.update(qualification)
    if combined:
        cell.update(streams="combined", rate_profile=4, gpio_rate_hz=1_000_000)
    if synthetic:
        cell.update(source="synthetic", rate_profile=4, gpio_rate_hz=1_000_000)
    settings = case_settings(cell)
    req = {
        "simulate": True,
        "owned_recovery": True,
        "build": {"build_id": "test-candidate"},
        "hardware_serial": peer.info().hardware_serial,
        "transport": "usb",
        "case": {
            "fixture_seed": 131,
            "sweep": True,
            "v3_settings_hex": settings.to_bytes().hex(),
        },
        "context": {},
        "controls": {
            "native": {
                "read_size": 65536,
                "strict": False,
                "max_buffered_blocks": 1 if fault == "overflow" else 64,
            },
            "vendor": {"in_transfers": 8, "transfer_bytes": 16384},
            "common": {"status_interval_ms": 1000},
        },
        "reference_patterns": {}
        if synthetic
        else {"gpio": [5, 10] if cell["width"] == 4 else [0x55, 0xAA]},
        "warmup_seconds": 1,
        "duration": 1,
    }
    if workload:
        req["case"]["workload"] = workload
    # Advance only the worker clock, one simulated second per set of credits.
    # Reader deadlines, transport, parser, SDK commands and queues stay real.
    clock = Mock(wraps=time)
    clock.monotonic.return_value = 0
    clock.monotonic_ns.side_effect = lambda: int(clock.monotonic() * 1e9)

    class TimedLink(window.SimulatedBulkTransport):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            peer.link = self

        def grant_burst(self, frames):
            clock.monotonic.return_value += frames / peer.streams
            super().grant_burst(frames)

    monkeypatch.setattr(window, "time", clock)
    monkeypatch.setattr(
        window,
        "SimulatedV3Device" if synthetic else "SeededDevice",
        lambda *a, **kw: peer,
    )
    monkeypatch.setattr(window, "SimulatedBulkTransport", TimedLink)
    if fault == "host-tail":
        read = BackgroundReader.get_stream_item

        def release_tail(reader, **kwargs):
            # Hold the final transfer until the host has emptied its queue
            # after STOPPED. The bytes still pass through libusb and the SDK.
            if getattr(peer, "host_tail", None) and not reader.counters.queued_blocks:
                with peer.link._lock:
                    peer.link._queue.extend(peer.host_tail)
                    peer.host_tail = None
            return read(reader, **kwargs)

        monkeypatch.setattr(BackgroundReader, "get_stream_item", release_tail)
    if fault == "timeout":
        monkeypatch.setattr(session_v3, "monotonic", lambda: 2 if peer.expired else 0)
    raw = {"errors": []}
    window.capture_native(req, raw)
    assert raw["board"]["simulated"]
    assert raw["stop_delivery"] == "owned-deferred-stop-v1"
    assert raw["pre_stop_queued_blocks"] == peer.streams
    assert raw["end"]["time_ns"] - raw["begin"]["time_ns"] == 10**9
    assert raw["end"]["checked"]["gpio"] == (
        0 if synthetic else 2 * (4032 if qualification else FRAME_ITEMS["gpio"])
    )
    assert raw["end"]["mismatches"]["gpio"] == 0
    assert raw["final_status"]["state"] == v3.DeviceState.STOPPED
    assert raw["final_status"]["run_id"] == raw["run_id"] != 0
    assert raw["final_status"]["pending_frames"] == 0
    assert raw["final_reader"]["queued_blocks"] == 0
    assert raw["final_reader"]["queued_loss_reports"] == 0
    assert raw["final_reader"]["host_block_queue_drops"] == int(fault == "overflow")
    assert raw["stop_tail_items"] == {"gpio": 0, "adc": 0}
    if fault != "no-tail":
        assert peer.states == [
            v3.DeviceState.DRAINING,
            v3.DeviceState.DRAINING,
            v3.DeviceState.STOPPED,
            v3.DeviceState.STOPPED,
        ]
    return raw


@pytest.mark.parametrize(
    "args",
    [{}, {"combined": True}, {"control": True, "fault": "no-tail"}],
    ids=["gpio", "combined", "control"],
)
def test_v3_snapshot_before_diagnostic(monkeypatch, args):
    original = window.read_stop_tail
    snapshots = []

    def observe(daq, raw):
        snapshots.append(daq.reader_counters)
        original(daq, raw)
        snapshots.append(daq.reader_counters)

    monkeypatch.setattr(window, "read_stop_tail", observe)
    raw = capture(monkeypatch, **args)
    before, after = snapshots
    assert not raw["errors"] and after.responses_matched == before.responses_matched + 1
    saved = raw["final_reader"]
    readers = [raw[k]["reader"] for k in ("begin", "end")] + [saved]
    data = [
        sum(r[s + "_wire_bytes_received"] for s in ("gpio", "adc")) for r in readers
    ]
    case = {
        "experiment": "control" if args.get("control") else "gpio8",
        "duration": 1,
        "read_size": 65536,
    }
    errors, missing = [], []
    check_control_bytes(case, raw, readers, data, errors, missing)
    assert not missing
    counts = saved["bytes_read"], saved["responses_matched"]
    assert counts == (before.bytes_read, before.responses_matched)
    assert not errors
    saved["bytes_read"] += 1
    check_control_bytes(case, raw, readers, data, errors, missing)
    assert errors == ["control and data bytes"]


def test_control_accepts_fully_delivered_backlog(monkeypatch):
    raw = capture(monkeypatch, "no-tail", control=True)
    assert raw["final_decoded"]["gpio"]["frames"] == 3
    assert not raw["errors"]


def test_control_keeps_stock_boundary_and_fails_lost_delivery(monkeypatch):
    raw = capture(monkeypatch, control=True)
    reader = raw["final_reader"]
    assert (
        raw["final_status"]["gpio_frames_produced"]
        == reader["gpio_frames_received"]
        == 5
    )
    assert reader["gpio_boundary_blocks_discarded"] == 1
    assert reader["gpio_stale_blocks_discarded"] == 1
    assert raw["final_decoded"]["gpio"] == {
        "frames": 3,
        "items": 3 * FRAME_ITEMS["gpio"],
    }
    assert "boundary_blocks_discarded after STOP" in raw["errors"]
    assert "stale_blocks_discarded after STOP" in raw["errors"]
    assert "gpio frames lost or unreconciled" in raw["errors"]


@pytest.mark.parametrize(
    "fault, expected",
    [
        pytest.param("no-tail", {"gpio": 3}, id="backlog-only"),
        pytest.param(None, {"gpio": 5}, id="gpio"),
        pytest.param("host-tail", {"gpio": 5}, id="after-stopped"),
        pytest.param(None, {"gpio": 4, "adc": 4}, id="combined"),
    ],
)
def test_owned_stop_delivery(monkeypatch, fault, expected):
    raw = capture(monkeypatch, fault, combined="adc" in expected)
    reader = raw["final_reader"]
    for stream, frames in expected.items():
        size = FRAME_ITEMS[stream]
        assert raw["begin"]["streams"][stream]["items"] == size
        assert raw["end"]["streams"][stream]["items"] == 3 * size
        assert raw["end"]["streams"][stream]["index"] == 2 * size
        for unit, count in (("frames", frames), ("items", frames * size)):
            assert raw["final_status"][f"{stream}_{unit}_produced"] == count
            assert raw["final_status"][f"{stream}_{unit}_dropped"] == 0
            assert reader[f"{stream}_{unit}_received"] == count
    assert raw["final_parser"]["corruption_events"] == 0
    assert raw["final_checked"]["gpio"] == expected["gpio"] * FRAME_ITEMS["gpio"]
    assert raw["final_mismatches"]["gpio"] == 0
    for stream, frames in expected.items():
        assert raw["final_decoded"][stream] == {
            "frames": frames,
            "items": frames * FRAME_ITEMS[stream],
        }
    assert not reader["boundary_blocks_discarded"]
    assert not reader["stale_blocks_discarded"]
    assert not raw["gaps"] and not raw["sequence_errors"] and not raw["errors"]


@pytest.mark.parametrize(
    "fault",
    [
        "missing",
        "duplicate",
        "wrong-run",
        "sequence",
        "position",
        "gap",
        "content",
        "overflow",
        "corrupt",
        "total",
    ],
)
def test_owned_stop_rejects_bad_tail(monkeypatch, fault):
    raw = capture(monkeypatch, fault)
    assert raw["final_status"]["gpio_frames_produced"] == 5
    received = 4 if fault in ("missing", "corrupt") else 5
    assert raw["final_reader"]["gpio_frames_received"] == received
    assert raw["final_reader"]["gpio_items_received"] == received * FRAME_ITEMS["gpio"]
    assert raw["final_parser"]["checksum_errors"] == int(fault == "corrupt")
    assert raw["errors"]
    if fault == "content":
        assert raw["final_mismatches"]["gpio"] == 1
        assert raw["final_checked"]["gpio"] == 5 * FRAME_ITEMS["gpio"]
        assert not raw["sequence_errors"]
    elif fault == "wrong-run":
        assert raw["final_reader"]["gpio_stale_blocks_discarded"] == 1
        assert raw["gaps"]["StreamAnomaly"]["events"] == 1
        assert raw["final_decoded"]["gpio"]["frames"] == 4
    elif fault == "overflow":
        assert raw["gaps"]["HostQueueLoss"]["events"] == 1
    elif fault == "total":
        assert raw["final_decoded"]["gpio"]["frames"] == received
        assert raw["errors"] == ["gpio items lost or unreconciled"]
    elif fault in ("duplicate", "sequence", "position", "gap"):
        assert raw["sequence_errors"]
        assert raw["final_decoded"]["gpio"]["frames"] == 4


def test_extra_frame_during_close_fails_capture(monkeypatch):
    raw = capture(monkeypatch, "extra")
    assert raw["final_decoded"]["gpio"]["frames"] == 5
    assert raw["closed_reader"]["gpio_stale_blocks_discarded"] == 1
    assert raw["errors"]


@pytest.mark.parametrize("fault", [None, "content"])
def test_owned_synthetic_tail(monkeypatch, fault):
    raw = capture(monkeypatch, fault, synthetic=True)
    assert raw["final_parser"]["checksum_errors"] == 0
    assert bool(raw["errors"]) == (fault == "content")
    if fault:
        assert raw["synthetic_bad_frames"] == {"gpio": 1, "adc": 0}


def test_recovered_acquisition_drains_in_flight_frames(monkeypatch):
    pressure = Mock()
    monkeypatch.setattr(window, "pressure", pressure)
    raw = capture(monkeypatch, "host-tail", synthetic=True, workload="read-pause")
    pressure.assert_called_once()
    assert not raw["errors"]
    assert raw["final_decoded"]["gpio"]["frames"] == 5
    assert not raw["final_reader"]["gpio_boundary_blocks_discarded"]


@pytest.mark.parametrize("fault", ["timeout", "interrupted"])
def test_owned_stop_restores_reader_and_reopens(monkeypatch, fault):
    peer = StopPeer()
    exit_daq = window.ThingDAQ.__exit__
    readers = []

    def observe_exit(daq, *exc):
        # The SDK sends another STOP and clears the queue on close. Check
        # restoration first, while the original reader is still running.
        reader = daq.reader
        try:
            assert "_deactivate_stream_locked" not in vars(reader)
            with pytest.raises(StreamStoppedError):
                reader.get_stream_item(timeout=0.1)
            readers.append(reader)
        finally:
            exit_daq(daq, *exc)

    monkeypatch.setattr(window.ThingDAQ, "__exit__", observe_exit)
    with monkeypatch.context() as patch:
        if fault == "timeout":
            with pytest.raises(
                UnexpectedMessageError, match="STOP drain deadline exceeded"
            ):
                capture(patch, fault, peer=peer)
        else:
            drain = window._stop_items

            def interrupt(reader, final, baseline):
                assert final.state == v3.DeviceState.STOPPED
                yield next(drain(reader, final, baseline))
                raise KeyboardInterrupt

            patch.setattr(window, "_stop_items", interrupt)
            with pytest.raises(KeyboardInterrupt):
                capture(patch, peer=peer)

    assert len(readers) == 1
    assert readers[0].counters.gpio_boundary_blocks_discarded == 1
    assert peer.state == v3.DeviceState.STOPPED
    assert not peer.link.is_open

    # Reconnect without rebooting. Each worker owns a fresh reader, while
    # the peer retains its run ID and starts each sequence at zero.
    for run_id, control in ((2, False), (3, False), (4, True)):
        with monkeypatch.context() as patch:
            raw = capture(patch, peer=peer, control=control)
        assert raw["run_id"] == run_id
        frames = 3 if control else 5  # Stock STOP still loses both tail blocks.
        assert raw["final_decoded"]["gpio"] == {
            "frames": frames,
            "items": frames * FRAME_ITEMS["gpio"],
        }
        assert bool(raw["errors"]) == control
        assert not peer.link.is_open
    assert len(readers) == 4
    assert all(not reader.is_running for reader in readers)


def test_partial_final_frame(monkeypatch):
    raw = capture(monkeypatch, "partial")
    assert not raw["errors"]
    expected = 4 * FRAME_ITEMS["gpio"] + 16
    assert raw["final_decoded"]["gpio"] == {"frames": 5, "items": expected}
    assert raw["final_reader"]["gpio_items_received"] == expected
    assert raw["final_status"]["gpio_items_produced"] == expected


def test_lost_lease_during_drain_releases_usb(monkeypatch):
    peer = StopPeer()

    def lost(reader, final, baseline):
        raise ConnectionError("USB lease lost")

    monkeypatch.setattr(window, "_stop_items", lost)
    with pytest.raises(ConnectionError, match="USB lease lost"):
        capture(monkeypatch, peer=peer)
    assert not peer.link.is_open


@pytest.mark.parametrize(
    "page,codecs,flag",
    [
        (6, "compressed", "gpio8_rle"),
        (7, "raw", "gpio8_index"),
        (7, "compressed", "gpio12_rle"),
    ],
)
def test_gpio8_qualification_tail(monkeypatch, page, codecs, flag):
    cell = {
        "rate_profile": page,
        "gpio_rate_hz": (page - 4) * 4000000,
        "codecs": codecs,
    }
    raw = capture(
        monkeypatch, "partial", peer=StopPeer(**{flag: True}), qualification=cell
    )
    assert not raw["errors"]
    assert raw["final_decoded"]["gpio"] == {"frames": 5, "items": 4 * 4032 + 16}
    cursor = raw["end"]["streams"]["gpio"]
    assert cursor["tick"] == (cursor["index"] if page == 6 else None)


@pytest.mark.parametrize("page", range(6, 11))
def test_flexio_worker_tail(monkeypatch, page):
    cell = {"width": 4, "rate_profile": page, "gpio_rate_hz": (page - 4) * 4000000}
    raw = capture(
        monkeypatch,
        "partial",
        peer=StopPeer(gpio4_packed=True, flexio4=True),
        qualification=cell,
    )
    assert not raw["errors"]
    assert raw["gpio_capture_id"] == 5 and raw["gpio_encoding"] == 3
    assert raw["final_decoded"]["gpio"] == {"frames": 5, "items": 4 * 4032 + 16}
