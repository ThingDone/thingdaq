"""Drive the owned native window through a real SDK reader and simulated libusb."""

import time
from unittest.mock import Mock

import pytest
from thingdone_daq import session_v3
from thingdone_daq._generated import protocol_v2_constants as v2
from thingdone_daq._generated import protocol_v3_constants as v3
from thingdone_daq.client import UnexpectedMessageError
from thingdone_daq.protocol_v3 import decode_v3_frame, encode_v3_frame
from thingdone_daq.simulator import SimulatedDevice

from firmware.tests.rig_native_usb_benchmark import case_settings
from firmware.tools import composite_usb_native_window as window
from firmware.tools.stream131_cases import DEFAULT_CELL

# SimulatedV3Device emits protocol maxima, larger than firmware packet pages.
FRAME_ITEMS = {"gpio": v3.MAX_LOGICAL_PAYLOAD_BYTES, "adc": v3.MAX_ADC_PAIRS}


class StopPeer(window.SeededDevice):
    """Order wire bytes by command, independent of reader thread scheduling."""

    def __init__(self, fault, combined):
        super().__init__(131, experimental_rates=True)
        self.legacy = SimulatedDevice(protocol_version=2)
        self.fault = fault
        self.streams = 2 if combined else 1
        self.states = []
        self.expired = False

    def _gpio_payload(self, first, count, sequence):
        return b"\x55\xaa" * (count // 2)

    def stop_tail(self, data):
        # The worker has consumed its backlog snapshot. Put one complete
        # frame ahead of STOP_RESPONSE and hold the other for DRAINING.
        before = self.next_data_frame()
        self.late = self.next_data_frame()
        self.set_transport_pending_data(True)
        stop = super().receive(data)
        self.states.append(self.state)
        if self.fault == "missing":
            return stop
        if self.fault == "duplicate":
            self.late = before  # Equal totals, repeated sequence and position.
        elif self.fault == "wrong-run":
            frame = decode_v3_frame(self.late)
            header = frame.header
            self.late = encode_v3_frame(
                header.kind,
                frame.payload,
                flags=header.flags,
                run_id=header.run_id + 1,
                sequence=header.sequence,
                first_sample_ticks=header.first_sample_ticks,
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
        if kind == v3.FrameKind.STOP_REQUEST:
            if self.state == v3.DeviceState.RUNNING and self.fault != "no-tail":
                return self.stop_tail(data)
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
                    return (*draining, late)
        return super().receive(data)


def capture(monkeypatch, fault=None, *, combined=False):
    peer = StopPeer(fault, combined)
    settings = case_settings(
        dict(DEFAULT_CELL, streams="combined", rate_profile=4, gpio_rate_hz=1_000_000)
        if combined
        else DEFAULT_CELL
    )
    req = {
        "simulate": True,
        "owned_recovery": True,
        "hardware_serial": peer.info().hardware_serial,
        "transport": "usb",
        "case": {
            "fixture_seed": 131,
            "sweep": True,
            "v3_settings_hex": settings.to_bytes().hex(),
        },
        "context": {},
        "controls": {
            "native": {"read_size": 65536, "strict": False},
            "vendor": {"in_transfers": 8, "transfer_bytes": 16384},
            "common": {"status_interval_ms": 1000},
        },
        "reference_patterns": {"gpio": [0x55, 0xAA]},
        "warmup_seconds": 1,
        "duration": 1,
    }
    # Advance only the worker clock, one simulated second per set of credits.
    # Reader deadlines, transport, parser, SDK commands and queues stay real.
    clock = Mock(wraps=time)
    clock.monotonic.return_value = 0
    clock.monotonic_ns.side_effect = lambda: int(clock.monotonic() * 1e9)

    class TimedLink(window.SimulatedBulkTransport):
        def grant_burst(self, frames):
            clock.monotonic.return_value += frames / peer.streams
            super().grant_burst(frames)

    monkeypatch.setattr(window, "time", clock)
    monkeypatch.setattr(window, "SeededDevice", lambda *a, **kw: peer)
    monkeypatch.setattr(window, "SimulatedBulkTransport", TimedLink)
    if fault == "timeout":
        monkeypatch.setattr(session_v3, "monotonic", lambda: 2 if peer.expired else 0)
    raw = {"errors": []}
    window.capture_native(req, raw)
    assert raw["board"]["simulated"]
    assert raw["pre_stop_queued_blocks"] == peer.streams
    assert raw["end"]["time_ns"] - raw["begin"]["time_ns"] == 10**9
    assert raw["end"]["checked"]["gpio"] == 2 * FRAME_ITEMS["gpio"]
    assert raw["end"]["mismatches"]["gpio"] == 0
    assert raw["final_status"]["state"] == v3.DeviceState.STOPPED
    assert raw["final_status"]["run_id"] == raw["run_id"] != 0
    assert raw["final_status"]["pending_frames"] == 0
    assert raw["final_reader"]["queued_blocks"] == 0
    assert raw["final_reader"]["host_block_queue_drops"] == 0
    assert raw["stop_tail_items"] == {"gpio": 0, "adc": 0}
    if fault != "no-tail":
        assert peer.states == [
            v3.DeviceState.DRAINING,
            v3.DeviceState.DRAINING,
            v3.DeviceState.STOPPED,
            v3.DeviceState.STOPPED,
        ]
    return raw


class DiscardedTail(AssertionError):
    """Only the reproduced stock STOP loss may xfail."""


stock_loss = pytest.mark.xfail(
    strict=True, raises=DiscardedTail, reason="SDK deactivates on STOP_RESPONSE"
)


def check_stock_loss(raw, streams):
    reader = raw["final_reader"]
    if reader["boundary_blocks_discarded"] == reader["stale_blocks_discarded"] == 1:
        first = "adc" if "adc" in streams else "gpio"
        assert reader[f"{first}_boundary_blocks_discarded"] == 1
        assert reader["gpio_stale_blocks_discarded"] == 1
        for stream in streams:
            assert raw["final_decoded"][stream] == {
                "frames": 3,
                "items": 3 * FRAME_ITEMS[stream],
            }
        assert not raw["errors"] and not raw["sequence_errors"] and not raw["gaps"]
        raise DiscardedTail(
            f"{first} boundary discard, gpio stale discard, "
            f"decoded {raw['final_decoded']} without worker errors"
        )


@pytest.mark.parametrize(
    "fault, expected",
    [
        pytest.param("no-tail", {"gpio": 3}, id="backlog-only"),
        pytest.param(None, {"gpio": 5}, id="gpio", marks=stock_loss),
        pytest.param(None, {"gpio": 4, "adc": 4}, id="combined", marks=stock_loss),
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
    check_stock_loss(raw, expected)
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
        pytest.param("duplicate", marks=stock_loss),
        pytest.param("wrong-run", marks=stock_loss),
        "corrupt",
    ],
)
def test_owned_stop_rejects_bad_tail(monkeypatch, fault):
    raw = capture(monkeypatch, fault)
    assert raw["final_status"]["gpio_frames_produced"] == 5
    received = 4 if fault in ("missing", "corrupt") else 5
    assert raw["final_reader"]["gpio_frames_received"] == received
    assert raw["final_reader"]["gpio_items_received"] == received * FRAME_ITEMS["gpio"]
    assert raw["final_parser"]["checksum_errors"] == int(fault == "corrupt")
    if not raw["errors"]:
        check_stock_loss(raw, ("gpio",))
    assert raw["errors"]


def test_owned_stop_drain_deadline(monkeypatch):
    with pytest.raises(UnexpectedMessageError, match="STOP drain deadline exceeded"):
        capture(monkeypatch, "timeout")
