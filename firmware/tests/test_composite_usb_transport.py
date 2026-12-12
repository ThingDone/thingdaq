"""Check the simulated bulk adapter at its wire and SDK boundaries."""

import pytest
from thingdone_daq import BackgroundReader, ByteTransport, RequestTimeoutError
from thingdone_daq._generated import protocol_v3_constants as v3
from thingdone_daq.models_v3 import V3Command, decode_v3_response
from thingdone_daq.protocol_v3 import V3FrameParser, decode_data_payload
from thingdone_daq.simulator_v3 import SimulatedV3Device
from thingdone_daq.transport import TransportBufferError, TransportClosedError

from firmware.tools.composite_usb_transport import (
    BATCHED,
    PACKET_FRAGMENTED,
    ChunkPolicy,
    SimulatedBulkTransport,
)


def test_transfer_policies_decode_identical_adc_and_gpio():
    decoded = []
    for policy in (PACKET_FRAGMENTED, BATCHED):
        link = SimulatedBulkTransport(
            SimulatedV3Device(), policy=policy, queue_capacity=16 * 1024
        )
        assert isinstance(link, ByteTransport)
        parser = V3FrameParser()
        wire = V3Command(v3.CommandKind.START, 1).to_bytes()
        offset = 0
        for _ in range(100):
            offset += link.write(wire[offset:])
            if offset == len(wire):
                break
        assert offset == len(wire)
        if policy is PACKET_FRAGMENTED:
            assert link.write_calls > 1
        link.flush()
        # Queue four credits before the first read, behind the START reply.
        for _ in range(4):
            link.request_stream_frame()
        frames = []
        sizes = []
        for _ in range(256):
            chunk = link.read(16 * 1024)
            sizes.append(len(chunk))
            frames.extend(parser.feed(chunk))
            if len(frames) == 5:
                break
        assert len(frames) == 5 and decode_v3_response(frames[0]).ok
        if policy is PACKET_FRAGMENTED:
            assert sizes[:8] == list(policy.reads)
        else:
            assert len(sizes) == 1
        assert [f.header.kind for f in frames[1:]] == [
            v3.FrameKind.ADC_DATA,
            v3.FrameKind.GPIO_DATA,
        ] * 2
        decoded.append(
            [
                decode_data_payload(
                    f.header.kind, f.payload, f.header.item_count
                ).payload
                for f in frames[1:]
            ]
        )
        assert link.read(512) == b""
        assert link.queued_bytes == 0
        assert link.high_water_bytes == max(sizes)
        link.close()
        link.close()
        assert not link.is_open
        with pytest.raises(TransportClosedError):
            link.read(1)
    assert decoded[0] == decoded[1]


def test_prefetch_overflow_preserves_queued_transfer_and_accounts_for_rejection():
    device = SimulatedV3Device()
    link = SimulatedBulkTransport(device, policy=BATCHED, queue_capacity=64)
    request = V3Command(v3.CommandKind.INFO, 1).to_bytes()
    assert link.write(request) == len(request)
    assert link.prefetch(64) == 64
    with pytest.raises(TransportBufferError, match="discarded 12 incoming bytes"):
        link.prefetch(12)
    assert link.overflow_transfers == 1 and link.overflow_bytes == 12
    assert link.queued_bytes == link.high_water_bytes == 64
    expected = SimulatedV3Device().receive(request)[0]
    assert link.read(64) == expected[:64]
    assert link.read(64) == expected[76:140]
    link.close()


def test_stalled_partial_write_expires_at_sdk_deadline():
    link = SimulatedBulkTransport(
        SimulatedV3Device(), policy=ChunkPolicy((64,), (0,)), queue_capacity=512
    )
    with BackgroundReader(link) as reader, pytest.raises(RequestTimeoutError):
        reader.request(v3.CommandKind.INFO, protocol_version=3, timeout=0.03)
    assert link.write_calls > 0


def test_stop_with_partial_frame_delivers_tail_before_draining_reply():
    device = SimulatedV3Device()
    link = SimulatedBulkTransport(device, policy=BATCHED, queue_capacity=16 * 1024)
    parser = V3FrameParser()
    start = V3Command(v3.CommandKind.START, 1).to_bytes()
    stop = V3Command(v3.CommandKind.STOP, 2).to_bytes()
    try:
        assert link.write(start) == len(start)
        assert decode_v3_response(parser.feed(link.read(512))[0]).ok
        link.request_stream_frame()
        prefix = link.read(5)
        assert len(prefix) == 5 and parser.feed(prefix) == []

        assert link.write(stop) == len(stop)
        assert device.state == v3.DeviceState.DRAINING
        data, reply = parser.feed(link.read(16 * 1024))
        assert data.header.kind == v3.FrameKind.ADC_DATA
        assert data.header.item_count == v3.MAX_ADC_PAIRS
        draining = decode_v3_response(reply).value
        assert (
            draining.state == v3.DeviceState.DRAINING and draining.pending_frames == 1
        )
        assert device.state == v3.DeviceState.STOPPED
        assert device.status().pending_frames == device.status().adc_frames_dropped == 0
        assert link.read(1) == b""
    finally:
        link.close()
