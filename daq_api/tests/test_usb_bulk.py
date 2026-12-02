"""Drive real vendor discovery/claim and the bulk engine with scheduled USB callbacks."""

from concurrent.futures import ThreadPoolExecutor
from queue import Empty, Queue
from threading import Event, get_ident

import pytest
from test_usb_backend import _device, _scan, make_backend
from thingdone_daq import _usb_contract as usb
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
        (1, 2, TransportDisconnectedError, "ERROR"),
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
    transport.close()
    assert first.cancelled.is_set()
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
