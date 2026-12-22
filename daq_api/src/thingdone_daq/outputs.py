"""Session-owned STATIC_BANK research controls."""

from __future__ import annotations

import struct
from typing import TYPE_CHECKING

from ._generated import protocol_v3_constants as c
from .models_v3 import OutputStatus

if TYPE_CHECKING:
    from .client import ThingDAQ


def _byte(value: int) -> int:
    if type(value) is not int or not 0 <= value <= 255:
        raise ValueError("expected an integer byte")
    return value


class Outputs:
    """Static D16–D23. STOP holds the bank until release or session loss."""

    def __init__(self, device: ThingDAQ) -> None:
        self._device = device
        self._ticket = 0
        self._fixture = 0
        self._owned = False

    def _bind_fixture(self, serial: str, fixture: int) -> None:
        """Called by the owned worker after validating the external assignment."""
        with self._device._lock:
            session = self._device._v3
            if not (
                self._device._vendor
                and session
                and session.identity
                and session.identity.hardware_serial == serial
                and type(fixture) is int
                and 0 < fixture <= 0xFFFFFFFF
            ):
                raise ValueError("fixture does not match this vendor session")
            self._fixture = fixture

    def _command(
        self, op: c.BankOp, value: int = 0, mask: int = 0, fixture: int = 0
    ) -> OutputStatus:
        from .client import DeviceCommandError, ThingDAQError, UnexpectedMessageError

        d = self._device
        d._ensure_open()
        session = d._v3
        if (
            not session
            or not session.identity
            or not (d._vendor or session.identity.simulated)
        ):
            raise ThingDAQError("requires a v3 vendor or simulated session")
        query = op == c.BankOp.STATUS
        payload = struct.pack(
            c.STATIC_BANK_REQUEST_STRUCT_FORMAT,
            op,
            value,
            mask,
            0,
            0 if query else self._ticket,
            fixture,
        )
        try:
            response = session.command(c.CommandKind.STATIC_BANK, payload)
            result = response.value
            if (
                not isinstance(result, OutputStatus)
                or result.op != op
                or response.run_id != session.run_id
            ):
                raise UnexpectedMessageError("mismatched bank ACK")
            if not query and (
                result.ticket == self._ticket
                or result.fault
                or result.direction != (0 if op == c.BankOp.RELEASE else 255)
                or (
                    result.direction
                    and (
                        result.latch != result.requested
                        or result.latch & mask != value & mask
                    )
                )
            ):
                raise UnexpectedMessageError("inconsistent bank readback")
        except DeviceCommandError:
            raise
        except Exception:
            # An ACK may have been lost after the edge. Never replay a write or
            # continue on an uncertain ticket. Drop the lease for recovery.
            self._owned = False
            d.close(stop=False)
            raise
        self._ticket = result.ticket
        if not query:
            self._owned = op != c.BankOp.RELEASE
        return result

    def status(self) -> OutputStatus:
        with self._device._lock:
            return self._command(c.BankOp.STATUS)

    def enable(self, initial: int = 0) -> OutputStatus:
        from .client import ThingDAQError

        _byte(initial)
        with self._device._lock:
            if self._owned or self._device.state != c.DeviceState.STOPPED:
                raise ThingDAQError("enable requires an idle device and a free bank")
            status = self.status()
            fixture = self._fixture if self._device._vendor else 1
            if not status.advertised or status.direction or status.fault or not fixture:
                raise ThingDAQError("static output unavailable or fixture not assigned")
            return self._command(c.BankOp.ENABLE, initial, 255, fixture)

    def write(self, value: int, mask: int = 0xFF) -> OutputStatus:
        from .client import ThingDAQError

        _byte(value)
        if not _byte(mask):
            raise ValueError("mask must be nonzero")
        with self._device._lock:
            if not self._owned:
                raise ThingDAQError("bank is not enabled")
            return self._command(c.BankOp.WRITE, value, mask)

    def release(self) -> OutputStatus:
        with self._device._lock:
            return self._command(c.BankOp.RELEASE) if self._owned else self.status()
