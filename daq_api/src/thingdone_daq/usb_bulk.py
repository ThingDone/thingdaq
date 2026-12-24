"""Bounded asynchronous libusb transfers exposed as a synchronous byte stream."""

from __future__ import annotations

from collections import deque
from contextlib import ExitStack
from dataclasses import dataclass
from enum import IntEnum
from math import ceil, isfinite
from threading import TIMEOUT_MAX, Condition, Thread
from time import monotonic, sleep

from . import _usb_contract as usb
from .discovery import PortEnumerator
from .transport import (
    BytesLike,
    TransportBufferError,
    TransportClosedError,
    TransportDisconnectedError,
    TransportError,
    TransportTimeoutError,
)
from .usb_transport import (
    UsbBackend,
    UsbContext,
    UsbLeaseLostError,
    UsbTransfer,
    VendorDevice,
    VendorSession,
    _resolve_backend,
    open_vendor_session,
    read_vendor_diagnostics,
    renew_vendor_session,
)

DEFAULT_IN_TRANSFERS = 4
DEFAULT_TRANSFER_BYTES = 16 * 1024


class _Status(IntEnum):
    """libusb_transfer_status ABI, available without loading the optional binding."""

    COMPLETED = 0
    ERROR = 1
    TIMED_OUT = 2
    CANCELLED = 3
    STALL = 4
    NO_DEVICE = 5
    OVERFLOW = 6


@dataclass(slots=True)
class _Input:
    transfer: UsbTransfer
    buffer: bytearray
    length: int | None = None
    offset: int = 0


@dataclass(slots=True)
class _Write:
    length: int
    deadline: float
    started: bool = False
    actual: int | None = None


@dataclass(frozen=True, slots=True)
class UsbTransferStats:
    """Successful and timed-out bulk completions in this vendor generation."""

    generation: int
    in_transfers: int
    transfer_bytes: int
    in_completions: int
    out_completions: int
    in_bytes: int
    out_bytes: int
    in_timeouts: int
    out_timeouts: int
    in_short_completions: int
    out_short_completions: int
    # Index is actual_length.bit_length(): 0, 1, 2–3, 4–7, ... bytes.
    in_length_bins: tuple[int, ...] = ()


class UsbBulkTransport:
    """Own one vendor session, a fixed IN pool, and one reusable OUT transfer.

    Only the event thread touches native resources. Each IN buffer is either
    free, submitted, or waiting in submission order for the synchronous reader.
    A full pool applies USB backpressure until the reader returns a buffer.
    The default pool uses four 16 KiB IN buffers and one 16 KiB OUT buffer.
    Select 1–8 IN buffers and a packet-aligned size of up to 64 KiB each.
    If close times out, the worker retains ownership until callbacks drain.
    Call close again to wait for its release.
    """

    _POLL_SECONDS = 0.005
    _IN_TIMEOUT_MS = 50

    def __init__(
        self,
        *,
        hardware_serial: str | int | None = None,
        locator: str | None = None,
        backend: UsbBackend | None = None,
        port_enumerator: PortEnumerator | None = None,
        in_transfers: int = DEFAULT_IN_TRANSFERS,
        transfer_bytes: int = DEFAULT_TRANSFER_BYTES,
        read_timeout: float = 0.05,
        write_timeout: float = 0.25,
        close_timeout: float = 1.0,
        open_timeout: float = 5.0,
    ) -> None:
        if type(in_transfers) is not int or not 1 <= in_transfers <= 8:
            raise ValueError("in_transfers must be an integer from 1 to 8")
        if type(transfer_bytes) is not int or not 1 <= transfer_bytes <= 65536:
            raise ValueError("transfer_bytes must be an integer from 1 to 65536")
        for timeout in (read_timeout, write_timeout, close_timeout, open_timeout):
            if not isfinite(timeout) or not 0 < timeout <= TIMEOUT_MAX:
                raise ValueError(
                    "USB timeouts must be positive and within the platform wait limit"
                )
        self._backend = _resolve_backend(backend)
        self._cv = Condition()
        self._read_timeout = read_timeout
        self._write_timeout = write_timeout
        self._close_timeout = close_timeout
        self._capacity = transfer_bytes * in_transfers
        self._out_buffer = bytearray(transfer_bytes)
        self._out_request: _Write | None = None
        self._inputs: dict[UsbTransfer, _Input] = {}
        self._free: deque[_Input] = deque()
        self._ordered: deque[_Input] = deque()
        self._active: set[UsbTransfer] = set()
        self.device: VendorDevice
        self.generation: int
        self._depth = in_transfers
        self._in_completions = self._out_completions = 0
        self._in_bytes = self._out_bytes = 0
        self._in_timeouts = self._out_timeouts = 0
        self._in_short = self._out_short = 0
        self._in_lengths = [0] * (transfer_bytes.bit_length() + 1)
        self._diagnostic_requested = False
        self._diagnostic: dict[str, int] | None = None
        self._ready = False
        self._stopping = False
        self._error: Exception | None = None
        self._cleanup_error: Exception | None = None
        self._worker = Thread(
            target=self._run,
            args=(hardware_serial, locator, port_enumerator, in_transfers),
            name="thingdaq-usb-events",
            daemon=True,
        )
        self._worker.start()
        try:
            with self._cv:
                if not self._cv.wait_for(
                    lambda: self._ready or self._stopping, open_timeout
                ):
                    raise TransportTimeoutError("USB open timed out")
                self._require_open()
        except BaseException:
            # The caller never receives this instance on a failed/interrupted
            # open. Its worker must still finish any late handshake and release.
            self._stop()
            self._worker.join(close_timeout)
            raise

    def _run(
        self,
        serial: str | int | None,
        locator: str | None,
        ports: PortEnumerator | None,
        depth: int,
    ) -> None:
        try:
            with (
                open_vendor_session(
                    hardware_serial=serial,
                    locator=locator,
                    backend=self._backend,
                    port_enumerator=ports,
                ) as session,
                ExitStack() as pool,
            ):
                opened_at = monotonic()
                self.device = session.device
                self.generation = session.generation
                size = len(self._out_buffer)
                if size % session.device.packet_bytes:
                    raise ValueError(
                        "transfer_bytes must be a multiple of the endpoint packet size"
                    )
                out = session.handle.getTransfer()
                pool.callback(out.close)
                for _ in range(depth):
                    transfer = session.handle.getTransfer()
                    pool.callback(transfer.close)
                    slot = _Input(transfer, bytearray(size))
                    transfer.setBulk(
                        usb.BULK_IN,
                        slot.buffer,
                        self._completed,
                        timeout=self._IN_TIMEOUT_MS,
                    )
                    self._inputs[transfer] = slot
                    self._free.append(slot)
                try:
                    self._pump(session, out, opened_at)
                except Exception as exc:  # noqa: BLE001 - the stream must stop before draining
                    with self._cv:
                        self._fail(self._io_error(exc))
                finally:
                    self._cancel_and_drain(session.context)
        except Exception as exc:  # noqa: BLE001 - propagate session and setup failures to the caller
            with self._cv:
                if self._stopping:
                    self._cleanup_error = exc
                self._fail(exc)

        finally:
            with self._cv:
                self._ordered.clear()
                self._free.clear()
                self._inputs.clear()
                self._out_buffer = bytearray()
                self._out_request = None

    def _pump(self, session: VendorSession, out: UsbTransfer, renewed: float) -> None:
        interval = usb.KEEPALIVE_MS / 1000
        while True:
            with self._cv:
                if self._stopping:
                    return
                diagnostic_requested = self._diagnostic_requested
            now = monotonic()
            if now >= renewed + interval:
                if now >= renewed + usb.LEASE_MS / 1000:
                    raise UsbLeaseLostError(
                        "USB lease expired. Reopen and configure a fresh run."
                    )
                try:
                    renew_vendor_session(session)
                except self._backend.USBErrorNoDevice as exc:
                    raise TransportDisconnectedError(
                        "USB device disconnected during KEEPALIVE"
                    ) from exc
                except Exception as exc:
                    raise UsbLeaseLostError(
                        f"Lost USB lease for generation {session.generation}. Reopen and configure a fresh run."
                    ) from exc
                renewed = now
            if diagnostic_requested:
                snapshot = read_vendor_diagnostics(session)
                with self._cv:
                    self._diagnostic = snapshot
                    self._diagnostic_requested = False
                    self._cv.notify_all()
            # Reserve one submission under the lock. A stalled backend call
            # cannot hold a caller past its deadline or reserve another slot
            # after close. Only this thread dispatches callbacks.
            with self._cv:
                if self._stopping:
                    return
                slot = self._free.popleft() if self._free else None
                request = self._out_request
                if slot is not None:
                    self._ordered.append(slot)
                elif request is not None and not request.started:
                    request.started = True
                else:
                    request = None
                    if not self._ready:
                        self._ready = True
                        self._cv.notify_all()
                    if not self._active:
                        # All slots contain unread data. Wait for a reader,
                        # writer or close without spinning the event loop.
                        if not self._diagnostic_requested:
                            self._cv.wait(renewed + interval - monotonic())
                        continue
            if slot is not None:
                slot.transfer.submit()
                self._active.add(slot.transfer)
            elif request is not None:
                # Reserve half the remaining caller budget for the timeout
                # callback, which can still report a transferred prefix.
                timeout_ms = min(
                    0xFFFFFFFF, max(1, ceil((request.deadline - monotonic()) * 500))
                )
                out.setBulk(
                    usb.BULK_OUT,
                    memoryview(self._out_buffer)[: request.length],
                    self._completed,
                    timeout=timeout_ms,
                )
                out.submit()
                self._active.add(out)
            else:
                try:
                    session.context.handleEventsTimeout(self._POLL_SECONDS)
                except self._backend.USBErrorInterrupted:
                    continue

    def _completed(self, transfer: UsbTransfer) -> None:
        # Exceptions cannot propagate through a ctypes callback to _pump.
        with self._cv:
            try:
                self._active.remove(transfer)
                if self._stopping:
                    return
                status = _Status(transfer.getStatus())
                if status == _Status.OVERFLOW:
                    raise TransportBufferError(
                        "USB transfer overflow, byte count is uncertain"
                    )
                if status not in (_Status.COMPLETED, _Status.TIMED_OUT):
                    # The backend's reported length is diagnostic only. No part
                    # of an uncertain completion can enter the byte stream.
                    direction = "IN" if transfer in self._inputs else "OUT"
                    raise TransportDisconnectedError(
                        f"USB transfer ended with {status.name} "
                        f"(bulk {direction}, generation {self.generation}, "
                        f"reported bytes {transfer.getActualLength()})"
                    )
                actual = transfer.getActualLength()
                slot = self._inputs.get(transfer)
                request = self._out_request
                if slot is not None:
                    if not 0 <= actual <= len(slot.buffer):
                        raise TransportBufferError("Invalid USB IN actual length")
                    self._in_completions += 1
                    self._in_lengths[actual.bit_length()] += 1
                    self._in_timeouts += status == _Status.TIMED_OUT
                    self._in_short += actual < len(slot.buffer)
                    self._in_bytes += actual
                    slot.length = actual
                    self._recycle_consumed()
                elif request is not None and 0 <= actual <= request.length:
                    self._out_completions += 1
                    self._out_timeouts += status == _Status.TIMED_OUT
                    self._out_short += actual < request.length
                    self._out_bytes += actual
                    request.actual = actual
                    self._out_request = None
                else:
                    raise TransportError("Invalid USB OUT completion or actual length")
            except Exception as exc:  # noqa: BLE001 - ctypes cannot propagate callback exceptions
                self._fail(self._io_error(exc))
            self._cv.notify_all()

    def _recycle_consumed(self) -> None:
        while self._ordered and self._ordered[0].length == self._ordered[0].offset:
            slot = self._ordered.popleft()
            slot.length = None
            slot.offset = 0
            self._free.append(slot)

    def _cancel_and_drain(self, context: UsbContext) -> None:
        for transfer in tuple(self._active):
            try:
                transfer.cancel()
            except self._backend.USBErrorNotFound:
                pass  # Completion is already pending dispatch.
            except Exception as exc:  # noqa: BLE001 - a failed cancellation still needs a callback
                self._cleanup_error = self._io_error(exc)
        # A caller's close deadline never transfers ownership back to it.
        # Keep pumping with every native resource alive until the last callback.
        while self._active:
            try:
                context.handleEventsTimeout(self._POLL_SECONDS)
            except self._backend.USBErrorInterrupted:
                continue
            except Exception as exc:  # noqa: BLE001 - retain ownership through native event failures
                self._cleanup_error = self._io_error(exc)
                sleep(self._POLL_SECONDS)

    @staticmethod
    def _io_error(exc: Exception) -> TransportError:
        if isinstance(exc, TransportError):
            return exc
        return TransportDisconnectedError(f"USB bulk I/O failed ({exc})")

    def _fail(self, exc: Exception) -> None:
        if self._error is None:
            self._error = exc
        self._stopping = True
        self._cv.notify_all()

    def _require_open(self) -> None:
        if isinstance(self._error, TransportError):
            # Repeated failed reads must not append caller buffers to the
            # traceback of the exception retained for the lifetime of the stream.
            raise type(self._error)(*self._error.args) from self._error
        if self._error is not None:
            raise self._error
        if self._stopping:
            raise TransportClosedError("USB transport is closed")

    @property
    def is_open(self) -> bool:
        with self._cv:
            return self._ready and not self._stopping

    def check_open(self) -> None:
        """Raise the terminal USB error, including its lease/disconnect reason."""
        with self._cv:
            self._require_open()

    @property
    def transfer_stats(self) -> UsbTransferStats:
        with self._cv:
            return UsbTransferStats(
                generation=self.generation,
                in_transfers=self._depth,
                transfer_bytes=self._capacity // self._depth,
                in_completions=self._in_completions,
                out_completions=self._out_completions,
                in_bytes=self._in_bytes,
                out_bytes=self._out_bytes,
                in_timeouts=self._in_timeouts,
                out_timeouts=self._out_timeouts,
                in_short_completions=self._in_short,
                out_short_completions=self._out_short,
                in_length_bins=tuple(self._in_lengths),
            )

    def firmware_diagnostics(self, timeout: float = 1.0) -> dict[str, int]:
        """Request a fresh generation-checked EP0 snapshot on the USB worker."""
        if not isfinite(timeout) or not 0 < timeout <= TIMEOUT_MAX:
            raise ValueError("invalid USB diagnostic timeout")
        with self._cv:
            self._require_open()
            previous = self._diagnostic
            self._diagnostic_requested = True
            self._cv.notify_all()
            if not self._cv.wait_for(
                lambda: self._stopping or self._diagnostic is not previous, timeout
            ):
                raise TransportTimeoutError("USB diagnostic snapshot timed out")
            self._require_open()
            assert self._diagnostic is not None
            return self._diagnostic.copy()

    def read(self, size: int) -> bytes:
        if not isinstance(size, int) or size <= 0:
            raise ValueError("read size must be a positive integer")
        buffer = bytearray(min(size, self._capacity))
        count = self.readinto(buffer)
        return bytes(memoryview(buffer)[:count])

    def readinto(self, buffer: bytearray | memoryview) -> int:
        view = memoryview(buffer).cast("B")
        if view.readonly:
            raise TypeError("readinto requires a writable buffer")
        with self._cv:
            self._require_open()
            if not view:
                return 0
            self._cv.wait_for(
                lambda: (
                    self._stopping
                    or bool(self._ordered and self._ordered[0].length is not None)
                ),
                self._read_timeout,
            )
            self._require_open()
            count = 0
            while count < len(view) and self._ordered:
                slot = self._ordered[0]
                if slot.length is None:
                    break
                take = min(len(view) - count, slot.length - slot.offset)
                view[count : count + take] = memoryview(slot.buffer)[
                    slot.offset : slot.offset + take
                ]
                slot.offset += take
                count += take
                self._recycle_consumed()
            if count:
                self._cv.notify_all()
            return count

    def write(self, data: BytesLike) -> int:
        view = memoryview(data).cast("B")
        deadline = monotonic() + self._write_timeout
        with self._cv:
            self._require_open()
            if not view:
                return 0
            self._cv.wait_for(
                lambda: self._stopping or self._out_request is None,
                deadline - monotonic(),
            )
            self._require_open()
            if self._out_request is not None or monotonic() >= deadline:
                return 0
            count = min(len(view), len(self._out_buffer))
            self._out_buffer[:count] = view[:count]
            request = self._out_request = _Write(count, deadline)
            self._cv.notify_all()
            self._cv.wait_for(
                lambda: self._stopping or request.actual is not None,
                deadline - monotonic(),
            )
            if request.actual is not None:
                return request.actual
            self._require_open()
            if not request.started:
                request.actual = 0
                self._out_request = None
                self._cv.notify_all()
                return 0
            error = TransportTimeoutError(
                "USB OUT completion missing at deadline, byte count is uncertain"
            )
            self._fail(error)
            raise error

    def flush(self) -> None:
        with self._cv:
            self._require_open()
            request = self._out_request
            if request is not None:
                self._cv.wait_for(
                    lambda: self._stopping or request.actual is not None,
                    self._write_timeout,
                )
                self._require_open()
                if request.actual is None:
                    raise TransportTimeoutError("USB flush timed out")

    def _stop(self) -> None:
        with self._cv:
            self._stopping = True
            self._cv.notify_all()

    def close(self) -> None:
        self._stop()
        self._worker.join(self._close_timeout)
        if self._worker.is_alive():
            raise TransportTimeoutError(
                "USB close timed out, event worker retains ownership"
            )
        if self._cleanup_error is not None:
            raise self._cleanup_error
