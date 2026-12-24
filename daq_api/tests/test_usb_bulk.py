"""Drive real vendor discovery/claim and the bulk engine with scheduled USB callbacks."""

import json
import struct
from concurrent.futures import ThreadPoolExecutor
from queue import Empty, Queue
from threading import Event, get_ident

import pytest
from test_usb_backend import _device, _reply, _scan, make_backend
from thingdone_daq import _usb_contract as usb
from thingdone_daq.reader import BackgroundReader, DeviceDisconnectedError
from thingdone_daq.transport import (
    ByteTransport,
    TransportBufferError,
    TransportClosedError,
    TransportDisconnectedError,
    TransportError,
    TransportTimeoutError,
)
from thingdone_daq.usb_bulk import UsbBulkTransport


class Transfer:
    def __init__(self, bus):
        self.bus = bus
        self.submitted = False
        self.closes = 0
        self.cancelled = Event()

    def setBulk(self, endpoint, buffer, callback, *, timeout):
        assert not self.submitted and not self.closes
        self.endpoint = endpoint
        self.buffer = buffer
        self.callback = callback
        self.timeout = timeout

    def submit(self):
        assert not self.submitted and not self.closes
        if self.bus.fail_submit is self:
            raise self.bus.backend.USBErrorNoDevice()
        self.submitted = True
        self.bus.submits[self.endpoint].put(self)

    def complete(self, data=b"", *, status=0, actual=None):
        # Delivery only occurs inside handleEventsTimeout on the USB worker.
        finished = Event()

        def deliver():
            assert self.submitted and not self.closes
            self.submitted = False
            self.status = status
            self.actual = len(data) if actual is None else actual
            if self.endpoint == usb.BULK_IN:
                self.buffer[: len(data)] = data
            self.callback(self)
            finished.set()

        self.bus.events.put(deliver)
        return finished

    def getStatus(self):
        assert not self.submitted
        return self.status

    def getActualLength(self):
        assert not self.submitted
        return self.actual

    def cancel(self):
        assert self.submitted and not self.closes
        self.cancelled.set()
        if self.bus.auto_cancel:
            self.complete(status=3)

    def close(self):
        assert not self.submitted and not self.closes
        self.closes += 1


class Bus:
    def __init__(self, *, speed=3, packet=512):
        self.backend = make_backend()
        device, _, self.handle, _ = _device(speed=speed, packet=packet)
        self.options = _scan(self.backend, device)
        self.context = self.backend.USBContext.return_value.__enter__.return_value
        self.context.handleEventsTimeout.side_effect = self.handle_events
        self.handle.getTransfer.side_effect = self.get_transfer
        self.submits = {usb.BULK_IN: Queue(), usb.BULK_OUT: Queue()}
        self.events = Queue()
        self.threads = set()
        self.transfers = []
        self.auto_cancel = True
        self.fail_submit = None

    def get_transfer(self):
        self.threads.add(get_ident())
        transfer = Transfer(self)
        self.transfers.append(transfer)
        return transfer

    def handle_events(self, timeout):
        self.threads.add(get_ident())
        try:
            event = self.events.get(timeout=timeout)
        except Empty:
            return
        event()

    def submitted(self, endpoint=usb.BULK_IN):
        return self.submits[endpoint].get(timeout=1)

    def open(self, **settings):
        return UsbBulkTransport(**self.options, **settings)

    def assert_released(self):
        assert all(t.closes == 1 for t in self.transfers)
        self.handle.claimInterface.return_value.__exit__.assert_called_once()
        self.handle.close.assert_called_once()
        self.backend.USBContext.return_value.__exit__.assert_called_once()
        assert len(self.threads) == 1


def test_slow_reader_bounds_pool_and_reassembles_by_submission_order():
    bus = Bus()
    transport = bus.open(read_timeout=0.01)
    try:
        assert isinstance(transport, ByteTransport) and transport.is_open
        slots = [bus.submitted() for _ in range(4)]
        assert [len(t.buffer) for t in slots] == [16384] * 4
        assert len(bus.transfers) == 5  # includes one OUT transfer
        assert all(t.timeout > 0 for t in slots)
        chunks = [b"a" * 16384, b"b", b"", b"d" * 512]
        # Includes a ZLP and a packet-aligned timeout tail.
        for index in (3, 1, 2):
            assert (
                slots[index]
                .complete(chunks[index], status=2 if index == 3 else 0)
                .wait(1)
            )
        assert transport.read(777) == b""
        assert slots[0].complete(chunks[0]).wait(1)
        assert transport.read(1) == b"a"
        assert bus.submits[usb.BULK_IN].empty()
        huge_read = transport.read(2**45)
        assert huge_read == b"a" * 16383 + b"b" + b"d" * 512
        assert [bus.submitted() for _ in slots] == slots
        target = bytearray(b".....")
        assert slots[1].complete(b"1234").wait(1)
        assert slots[0].complete(status=2).wait(1)
        assert transport.readinto(memoryview(target)[1:4]) == 3
        assert target == b".123."
        assert transport.read(256) == b"4"
    finally:
        transport.close()
    transport.close()
    bus.assert_released()


@pytest.mark.parametrize("speed,packet", [(2, 64), (3, 512)])
def test_out_short_and_timeout_progress_flush_and_single_writer(speed, packet):
    bus = Bus(speed=speed, packet=packet)
    transport = bus.open(transfer_bytes=packet, in_transfers=1, write_timeout=1)
    try:
        with ThreadPoolExecutor(3) as pool:
            data = bytearray(b"a" * (packet + 1))
            writing = pool.submit(transport.write, data)
            out = bus.submitted(usb.BULK_OUT)
            assert len(out.buffer) == packet and out.buffer == data[:packet]
            data[:] = b"x" * len(data)
            assert out.buffer == b"a" * packet
            flushing = pool.submit(transport.flush)
            assert not flushing.done()
            assert out.complete(status=2, actual=packet - 1).wait(1)
            assert writing.result(1) == packet - 1
            flushing.result(1)
            writing = pool.submit(transport.write, b"bc")
            assert bus.submitted(usb.BULK_OUT) is out
            other = pool.submit(transport.write, b"d")
            assert out.buffer == b"bc"
            assert out.complete(actual=1).wait(1)
            assert writing.result(1) == 1
            assert bus.submitted(usb.BULK_OUT) is out and out.buffer == b"d"
            assert out.complete(status=2, actual=0).wait(1)
            assert other.result(1) == 0
            transport.flush()
    finally:
        transport.close()
    bus.assert_released()


@pytest.mark.parametrize(
    "status,actual,error,match",
    [
        (
            1,
            2,
            TransportDisconnectedError,
            r"ERROR \(bulk IN, generation \d+, reported bytes 2\)",
        ),
        (3, 2, TransportDisconnectedError, "CANCELLED"),
        (4, 0, TransportDisconnectedError, "STALL"),
        (5, 0, TransportDisconnectedError, "NO_DEVICE"),
        (6, 2, TransportBufferError, "overflow"),
        (2, 513, TransportBufferError, "actual length"),
    ],
)
def test_uncertain_input_stops_stream_and_drains_other_slots(
    status, actual, error, match
):
    bus = Bus()
    transport = bus.open(transfer_bytes=512, in_transfers=2)
    first, second = bus.submitted(), bus.submitted()
    assert second.complete(status=status, actual=actual).wait(1)
    with pytest.raises(error, match=match):
        transport.read(1)
    with pytest.raises(error, match=match):
        transport.write(b"x")
    assert not transport.is_open
    assert transport.transfer_stats.in_bytes == 0
    transport.close()
    assert first.cancelled.is_set()
    bus.assert_released()


def test_failed_completion_between_idle_read_and_open_check(monkeypatch):
    bus = Bus()
    transport = bus.open(in_transfers=1, read_timeout=0.01)
    incoming = bus.submitted()
    readinto = transport.readinto

    def idle_read(buffer):
        count = readinto(buffer)
        assert count == 0
        assert incoming.complete(b"bad", status=1).wait(1)
        return count

    monkeypatch.setattr(transport, "readinto", idle_read)
    with BackgroundReader(transport) as reader:
        with pytest.raises(DeviceDisconnectedError) as caught:
            reader.get_event(timeout=1)
        assert isinstance(caught.value.cause, TransportDisconnectedError)
        assert "ERROR (bulk IN" in str(caught.value.cause)
        assert reader.counters.disconnects == 1
        assert reader.counters.bytes_read == transport.transfer_stats.in_bytes == 0
    bus.assert_released()


def test_failed_out_reports_direction_without_accepting_prefix():
    bus = Bus()
    transport = bus.open(in_transfers=1)
    incoming = bus.submitted()
    with ThreadPoolExecutor(1) as pool:
        writing = pool.submit(transport.write, b"abc")
        assert bus.submitted(usb.BULK_OUT).complete(status=1, actual=1).wait(1)
        with pytest.raises(
            TransportDisconnectedError, match="bulk OUT, .*reported bytes 1"
        ):
            writing.result(1)
    assert transport.transfer_stats.out_bytes == 0
    transport.close()
    assert incoming.cancelled.is_set()
    bus.assert_released()


def test_close_deadline_keeps_resources_until_all_callbacks_and_wakes_io():
    bus = Bus()
    bus.auto_cancel = False
    transport = bus.open(
        in_transfers=1, close_timeout=0.03, read_timeout=1, write_timeout=1
    )
    with ThreadPoolExecutor(3) as pool:
        slot = bus.submitted()
        reading = pool.submit(transport.read, 1)
        writing = pool.submit(transport.write, b"cmd")
        out = bus.submitted(usb.BULK_OUT)
        flushing = pool.submit(transport.flush)
        try:
            with pytest.raises(TransportTimeoutError, match="retains ownership"):
                transport.close()
            for task in (reading, writing, flushing):
                with pytest.raises(TransportClosedError):
                    task.result(1)
            assert out.cancelled.is_set() and slot.cancelled.is_set()
            assert out.complete(status=0, actual=3).wait(1)
            assert all(t.closes == 0 for t in bus.transfers)
            bus.handle.close.assert_not_called()
            bus.handle.claimInterface.return_value.__exit__.assert_not_called()
        finally:
            assert slot.complete(status=3).wait(1)
            transport.close()
    transport.close()
    bus.assert_released()


def test_close_wakes_bulk_io_while_keepalive_is_in_flight(monkeypatch):
    monkeypatch.setattr(usb, "KEEPALIVE_MS", 20)
    bus = Bus()
    out_pending, renewing, resume = Event(), Event(), Event()

    def control(_, request, token, interface, length, *, timeout):
        if request == 0x32:
            assert token == 8
            if out_pending.is_set():
                renewing.set()
                assert resume.wait(5)
            return _reply(1, 8)
        return {0x30: _reply(0, 7), 0x31: _reply(1, 8), 0x33: _reply(2, 8)}[request]

    bus.handle.controlRead.side_effect = control
    transport = bus.open(
        in_transfers=1, read_timeout=4, write_timeout=4, close_timeout=3
    )
    with ThreadPoolExecutor(3) as pool:
        try:
            slot = bus.submitted()
            reading = pool.submit(transport.read, 1)
            writing = pool.submit(transport.write, b"command")
            out = bus.submitted(usb.BULK_OUT)
            out_pending.set()
            assert renewing.wait(1)
            closing = pool.submit(transport.close)
            for task in (reading, writing):
                with pytest.raises(TransportClosedError):
                    task.result(1)
            assert not closing.done()
            bus.handle.close.assert_not_called()
        finally:
            resume.set()
            transport.close()
        closing.result(1)
    assert slot.cancelled.is_set() and out.cancelled.is_set()
    assert bus.handle.controlRead.call_args.args[1:3] == (0x33, 8)
    bus.assert_released()


def test_missing_write_callback_is_terminal_and_prevents_suffix_retry():
    bus = Bus()
    transport = bus.open(write_timeout=0.05)
    with pytest.raises(TransportTimeoutError, match="uncertain"):
        transport.write(b"abc")
    with pytest.raises(TransportTimeoutError, match="uncertain"):
        transport.write(b"abc")
    transport.close()
    assert bus.submitted(usb.BULK_OUT).cancelled.is_set()
    assert bus.submits[usb.BULK_OUT].empty()
    bus.assert_released()


def test_partial_pool_start_failure_cancels_prior_submissions():
    bus = Bus()
    allocate = bus.get_transfer

    def allocate_fail_last():
        transfer = allocate()
        if len(bus.transfers) == 3:
            bus.fail_submit = transfer
        return transfer

    bus.handle.getTransfer.side_effect = allocate_fail_last
    with pytest.raises(TransportDisconnectedError, match="bulk I/O"):
        bus.open(in_transfers=2)
    assert bus.submitted().cancelled.is_set()
    bus.assert_released()


@pytest.mark.parametrize(
    "options",
    [
        {"in_transfers": 0},
        {"in_transfers": 9},
        {"transfer_bytes": 65537},
        {"read_timeout": float("inf")},
        {"close_timeout": 0},
    ],
)
def test_invalid_pool_configuration_never_opens(options):
    bus = Bus()
    with pytest.raises(ValueError):
        bus.open(**options)
    bus.backend.USBContext.assert_not_called()


def test_unaligned_transfer_releases_session_before_bulk_io():
    bus = Bus()
    with pytest.raises(ValueError, match="packet size"):
        bus.open(transfer_bytes=513)
    assert not bus.transfers
    bus.handle.claimInterface.return_value.__exit__.assert_called_once()


def test_stalled_resubmission_keeps_close_bounded_and_unsent_write_retryable():
    bus = Bus()
    transport = bus.open(in_transfers=2, write_timeout=0.04, close_timeout=0.04)
    first, second = bus.submitted(), bus.submitted()
    in_submit, resume = Event(), Event()
    submit = first.submit

    def delayed_submit():
        in_submit.set()
        assert resume.wait(2)
        submit()

    first.submit = delayed_submit
    try:
        assert first.complete(b"1").wait(1)
        assert second.complete(b"2").wait(1)
        assert transport.read(2) == b"12"
        assert in_submit.wait(1)
        assert transport.write(b"unsent") == 0
        assert transport.is_open
        transport.flush()
        with pytest.raises(TransportTimeoutError, match="retains ownership"):
            transport.close()
        bus.handle.close.assert_not_called()
    finally:
        resume.set()
        transport.close()
    assert bus.submitted() is first
    assert first.cancelled.is_set() and not second.cancelled.is_set()
    assert all(queue.empty() for queue in bus.submits.values())
    bus.assert_released()


def test_cancel_racing_pending_completion_retains_transfer_until_dispatch():
    bus = Bus()
    transport = bus.open(in_transfers=1)
    slot = bus.submitted()

    def already_finished():
        slot.complete(b"late")
        raise bus.backend.USBErrorNotFound()

    slot.cancel = already_finished
    transport.close()
    assert bus.submits[usb.BULK_IN].empty()
    bus.assert_released()


def test_event_interrupt_is_retryable_and_event_failure_stops_io():
    bus = Bus()
    transport = bus.open(in_transfers=1)

    def interrupt():
        raise bus.backend.USBErrorInterrupted()

    def unplug():
        raise bus.backend.USBErrorNoDevice()

    bus.events.put(interrupt)
    slot = bus.submitted()
    assert slot.complete(b"after interrupt").wait(1)
    assert transport.read(64) == b"after interrupt"
    assert bus.submitted() is slot
    bus.events.put(unplug)
    with pytest.raises(TransportDisconnectedError, match="bulk I/O"):
        transport.read(64)
    transport.close()
    bus.assert_released()


def test_invalid_out_count_prevents_retry_and_stops_reader():
    bus = Bus()
    transport = bus.open()
    try:
        with ThreadPoolExecutor(1) as pool:
            writing = pool.submit(transport.write, b"abc")
            out = bus.submitted(usb.BULK_OUT)
            assert out.complete(status=2, actual=4).wait(1)
            with pytest.raises(TransportError, match="Invalid USB OUT"):
                writing.result(1)
        with pytest.raises(TransportError, match="Invalid USB OUT"):
            transport.read(1)
    finally:
        transport.close()
    bus.assert_released()


def test_keepalive_with_full_pool_and_stale_generation(monkeypatch):
    monkeypatch.setattr(usb, "KEEPALIVE_MS", 30)
    renewed = Event()
    stale = Event()
    bus = Bus()

    def control(request_type, request, token, interface, length, *, timeout):
        assert (request_type, interface, length) == (0xC1, 2, 8)
        if request == 0x32:
            assert token == 8
            renewed.set()
            return _reply(1, 9 if stale.is_set() else 8)
        return {0x30: _reply(0, 7), 0x31: _reply(1, 8), 0x33: _reply(2, 8)}[request]

    bus.handle.controlRead.side_effect = control
    transport = bus.open(in_transfers=1)
    try:
        assert bus.submitted().complete(b"full slot", status=2).wait(1)
        assert renewed.wait(1)
        stats = transport.transfer_stats
        assert (
            stats.generation,
            stats.in_completions,
            stats.in_bytes,
            stats.in_timeouts,
        ) == (8, 1, 9, 1)
        assert stats.in_short_completions == 1
        stale.set()
        transport._worker.join(1)
        assert not transport._worker.is_alive()
        with pytest.raises(TransportDisconnectedError, match="Lost USB lease"):
            transport.read(1)
    finally:
        transport.close()
    bus.assert_released()


@pytest.mark.parametrize("generation", [8, 7])
def test_firmware_diagnostics_checked_separately_from_transfer_stats(generation):
    bus = Bus()

    def control(_, request, token, interface, length, *, timeout):
        if request == 0x35:
            assert (token, interface, length) == (1, 2, 168)
            payload = bytearray(length)
            struct.pack_into(
                "<BBHHBBQ", payload, 0, 1, 1, generation, generation - 1, 0, 1, 123
            )
            struct.pack_into("<IQ", payload, 84, 3, 321)
            struct.pack_into("<Q", payload, 160, 987)
            return payload
        return {0x30: _reply(0, 7), 0x31: _reply(1, 8), 0x33: _reply(2, 8)}[request]

    bus.handle.controlRead.side_effect = control
    transport = bus.open(in_transfers=1)
    try:
        assert bus.submitted().complete(b"x").wait(1)
        if generation == 8:
            snapshot = transport.firmware_diagnostics()
            assert (
                snapshot["adc_captured"],
                snapshot["usb_irq_cycles"],
                snapshot["bulk_io_cycles"],
            ) == (321, 123, 987)
            assert transport.transfer_stats.in_bytes == 1
        else:
            with pytest.raises(TransportError, match="stale"):
                transport.firmware_diagnostics()
            assert not transport.is_open
    finally:
        transport.close()
    bus.assert_released()


@pytest.fixture
def streaming_bus(request):
    from test_version_negotiation import PhysicalV3Device, RecordingTransport

    peer = RecordingTransport(
        PhysicalV3Device(**getattr(request, "param", {})),
        demand_driven=False,
        stream_interval=0.02,
    )
    bus = Bus()
    bus.peer = peer
    # Match the physical persona's INFO to both USB descriptor reads.
    (device,) = bus.context.getDeviceIterator.return_value
    probe, handle = list(device.open.side_effect)
    device.open.side_effect = [probe, handle]
    for instance in (probe, handle):
        instance.getSerialNumber.return_value = "123456"

    def dispatch(timeout):
        if bus.events.empty():
            if not bus.submits[usb.BULK_OUT].empty():
                out = bus.submitted(usb.BULK_OUT)
                out.complete(actual=peer.write(out.buffer))
            elif not bus.submits[usb.BULK_IN].empty():
                data = peer.read(1024)
                if data:
                    bus.submitted().complete(data)
        bus.handle_events(timeout)

    bus.context.handleEventsTimeout.side_effect = dispatch
    yield bus
    peer.close()
    bus.assert_released()


def test_public_usb_open_runs_shared_v3_stream_and_requires_configuration(
    streaming_bus,
):
    from thingdone_daq import DeviceCapabilityError, ThingDAQ, V3DeviceState

    with ThingDAQ.open(
        transport="usb",
        usb_backend=streaming_bus.backend,
        hardware_serial=123456,
        usb_in_transfers=2,
        usb_transfer_bytes=1024,
        strict=True,
    ) as daq:
        assert daq.verified_identity.hardware_serial == 123456
        with pytest.raises(DeviceCapabilityError, match="Configure a fresh run"):
            daq.start()
        daq.configure()
        assert daq.start() > 0
        assert daq.read_block().protocol_version == 3
        assert daq.stop() == V3DeviceState.STOPPED
        daq.validate_stream_health(daq.status())
        assert daq.transport.transfer_stats.in_bytes > 0
    assert not daq.reader.is_running
    assert not daq.transport._worker.is_alive()
    assert streaming_bus.handle.controlRead.call_args.args[1:3] == (0x33, 8)


def test_cli_vendor_capture_reports_transfer_and_firmware_measurements(
    streaming_bus, monkeypatch, capsys
):
    from thingdone_daq.cli import main

    def control(_, request, token, interface, length, *, timeout):
        if request == 0x35:
            return struct.pack("<BBHHBB", 1, 1, 8, 7, 0, 1).ljust(168, b"\0")
        return {
            0x30: _reply(0, 7),
            0x31: _reply(1, 8),
            0x32: _reply(1, 8),
            0x33: _reply(2, 8),
        }[request]

    streaming_bus.handle.controlRead.side_effect = control
    monkeypatch.setattr(
        "thingdone_daq.usb_transport.import_module", lambda _: streaming_bus.backend
    )
    result = main(
        [
            "capture",
            "--transport",
            "usb",
            "--usb-locator",
            "1-2.6",
            "--usb-in-transfers",
            "2",
            "--usb-transfer-bytes",
            "1024",
            "--duration",
            "0.15",
            "--strict-loss",
            "--json",
        ]
    )
    output = capsys.readouterr()
    assert result == 0, output.err
    capture = json.loads(output.out)
    assert capture["final_state"] == "STOPPED"
    assert capture["summary"]["adc_blocks"] + capture["summary"]["gpio_blocks"] > 0
    assert capture["usb_transfer_stats"]["in_bytes"] > 0
    assert capture["usb_transfer_stats"]["in_transfers"] == 2
    assert capture["firmware_usb_diagnostics"]["generation"] == 8
