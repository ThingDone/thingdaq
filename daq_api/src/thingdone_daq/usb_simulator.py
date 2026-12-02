"""Explicit offline libusb backend. Bulk payloads come from the v3 wire simulator."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from threading import Lock
from time import monotonic, sleep

from . import _usb_contract as usb
from .simulator_v3 import SimulatedV3Device
from .transport import ByteTransport, InMemoryTransport
from .usb_transport import _STATUS, UsbContext, UsbTransfer, _Request


class _UsbError(Exception):
    pass


class _Busy(_UsbError):
    pass


class _Pipe(_UsbError):
    pass


@dataclass
class _Endpoint:
    address: int

    def getAddress(self) -> int:
        return self.address

    def getAttributes(self) -> int:
        return 2  # bulk

    def getMaxPacketSize(self) -> int:
        return usb.HIGH_SPEED_PACKET


class _Setting:
    def getNumber(self) -> int:
        return usb.INTERFACE

    def getAlternateSetting(self) -> int:
        return usb.ALTERNATE

    def getClass(self) -> int:
        return usb.CLASS_CODES[0]

    def getSubClass(self) -> int:
        return usb.CLASS_CODES[1]

    def getProtocol(self) -> int:
        return usb.CLASS_CODES[2]

    def __iter__(self) -> Iterator[_Endpoint]:
        return iter((_Endpoint(usb.BULK_IN), _Endpoint(usb.BULK_OUT)))


class _Configuration:
    def getConfigurationValue(self) -> int:
        return usb.CONFIGURATION

    def __iter__(self) -> Iterator[tuple[_Setting]]:
        yield (_Setting(),)


class _Transfer:
    def __init__(self, context: _Context) -> None:
        self.context = context
        self.status = self.actual = 0
        self.cancelled = False

    def setBulk(
        self,
        endpoint: int,
        buffer_or_len: bytearray | memoryview,
        callback: Callable[[UsbTransfer], None],
        *,
        timeout: int,
    ) -> None:
        self.endpoint = endpoint
        self.buffer = buffer_or_len
        self.callback = callback
        self.timeout = timeout / 1000

    def submit(self) -> None:
        self.cancelled = False
        self.deadline = monotonic() + self.timeout
        self.context.pending.append(self)

    def cancel(self) -> None:
        self.cancelled = True

    def getStatus(self) -> int:
        return self.status

    def getActualLength(self) -> int:
        return self.actual

    def close(self) -> None:
        if self in self.context.pending:
            raise RuntimeError("released transfer before callback")


class _Context:
    def __init__(self, backend: SimulatedUsbBackend) -> None:
        self.backend = backend
        self.pending: deque[_Transfer] = deque()
        self.wire: ByteTransport | None = None

    def getDeviceIterator(self) -> Iterator[_Device]:
        yield _Device(self)

    def handleEventsTimeout(self, tv: float) -> None:
        wire = self.wire
        if wire is None:
            raise _Pipe("bulk transfer outside a vendor session")
        # Only the head of each endpoint can consume bytes. An idle IN must
        # still allow an OUT command to generate its reply.
        tried_in = False
        for transfer in self.pending:
            actual = status = 0
            if transfer.cancelled:
                status = 3
            elif transfer.endpoint == usb.BULK_OUT:
                actual = wire.write(transfer.buffer)
            elif not tried_in:
                data = wire.read(len(transfer.buffer))
                actual = len(data)
                transfer.buffer[:actual] = data
                tried_in = True
                if not data:
                    if monotonic() < transfer.deadline:
                        continue
                    status = 2
            else:
                continue
            self.pending.remove(transfer)
            transfer.actual, transfer.status = actual, status
            transfer.callback(transfer)
            return
        sleep(tv)


class _Device:
    def __init__(self, context: _Context) -> None:
        self.context = context

    def getVendorID(self) -> int:
        return usb.VID

    def getProductID(self) -> int:
        return usb.PID

    def getBusNumber(self) -> int:
        return 1

    def getPortNumberList(self) -> list[int]:
        return [1]

    def getDeviceSpeed(self) -> int:
        return 3  # LIBUSB_SPEED_HIGH

    def iterConfigurations(self) -> Iterator[_Configuration]:
        yield _Configuration()

    def open(self) -> _Handle:
        return _Handle(self.context)


class _Handle:
    def __init__(self, context: _Context) -> None:
        self.context = context
        self.claimed = False

    def getSerialNumber(self) -> None:
        # Simulated INFO has no hardware serial. Select by the fake port path.
        return None

    def getConfiguration(self) -> int:
        return usb.CONFIGURATION

    def setConfiguration(self, configuration: int) -> None:
        raise _Pipe("configuration already active")

    @contextmanager
    def claimInterface(self, interface: int) -> Iterator[None]:
        if interface != usb.INTERFACE:
            raise _Pipe("only the vendor interface can be claimed")
        lock = self.context.backend.claim
        if not lock.acquire(blocking=False):
            raise _Busy("vendor interface is claimed")
        self.claimed = True
        try:
            yield
        finally:
            try:
                if self.context.wire is not None:
                    self.context.wire.close()
            finally:
                self.context.wire = None
                self.claimed = False
                lock.release()

    def controlRead(
        self,
        request_type: int,
        request: int,
        value: int,
        index: int,
        length: int,
        *,
        timeout: int,
    ) -> bytes:
        if not self.claimed or (request_type, index, length) != (
            0xC1,
            usb.INTERFACE,
            _STATUS.size,
        ):
            raise _Pipe("invalid session control request")
        backend = self.context.backend
        wire = self.context.wire
        if request == _Request.OPEN:
            if wire is not None or value != backend.generation + 1:
                raise _Pipe("session open conflict")
            self.context.wire = backend.wire_factory()
            backend.generation = value
        elif request in (_Request.CLOSE, _Request.KEEPALIVE):
            if wire is None or value != backend.generation:
                raise _Pipe("stale session generation")
            if request == _Request.CLOSE:
                wire.close()
                self.context.wire = None
        elif request != _Request.QUERY or value != 0:
            raise _Pipe("unknown session request")
        state = int(self.context.wire is not None)
        return _STATUS.pack(
            usb.SESSION_VERSION,
            state,
            backend.generation,
            backend.generation - state,
            0,
        )

    def getTransfer(self) -> UsbTransfer:
        return _Transfer(self.context)

    def close(self) -> None:
        if self.claimed:
            raise RuntimeError("closed handle while claimed")


def _simulated_wire() -> ByteTransport:
    return InMemoryTransport(
        SimulatedV3Device(), demand_driven=False, stream_interval=0.03
    )


class SimulatedUsbBackend:
    """One simulated high-speed device at locator 1-1, with an exclusive vendor claim."""

    USBError: type[Exception] = _UsbError
    USBErrorPipe: type[Exception] = _Pipe
    USBErrorBusy: type[Exception] = _Busy
    USBErrorAccess = type("USBErrorAccess", (_UsbError,), {})
    USBErrorNoDevice = type("USBErrorNoDevice", (_UsbError,), {})
    USBErrorTimeout = type("USBErrorTimeout", (_UsbError,), {})
    USBErrorNotSupported = type("USBErrorNotSupported", (_UsbError,), {})
    USBErrorInterrupted = type("USBErrorInterrupted", (_UsbError,), {})
    USBErrorNotFound = type("USBErrorNotFound", (_UsbError,), {})

    def __init__(
        self, wire_factory: Callable[[], ByteTransport] = _simulated_wire
    ) -> None:
        self.wire_factory = wire_factory
        self.claim = Lock()
        self.generation = 0

    def loadLibrary(self) -> bool:
        return True

    @contextmanager
    def USBContext(self) -> Iterator[UsbContext]:
        context = _Context(self)
        try:
            yield context
        finally:
            if context.pending or context.wire is not None:
                raise RuntimeError("context released before session or transfers")
