"""Session-owned STATIC_BANK research controls."""

from __future__ import annotations

import struct
import zlib
from typing import TYPE_CHECKING

from ._generated import protocol_v3_constants as c
from .models_v3 import OutputStatus, PatternStatus

if TYPE_CHECKING:
    from .client import ThingDAQ


def _byte(value: int) -> int:
    if type(value) is not int or not 0 <= value <= 255:
        raise ValueError("expected an integer byte")
    return value


def _word(value: int, minimum: int = 0) -> int:
    if type(value) is not int or not minimum <= value <= 0xFFFFFFFF:
        raise ValueError("expected a bounded unsigned integer")
    return value


class Program:
    """Durations in microseconds. Repeat zero plays until STOP."""

    def __init__(self, *, idle: int = 0, repeat: int = 1) -> None:
        self._idle = _byte(idle)
        self._repeat = _word(repeat)
        self._segments: list[tuple[int, int]] = []
        self._total = 0

    def add(self, duration: int, state: int) -> Program:
        _byte(state)
        total = _word(self._total + _word(duration, 1))
        if total * self._repeat * 8 >= 1 << 64:
            raise ValueError("completion tick overflow")
        if self._segments and self._segments[-1][1] == state:
            self._segments[-1] = (self._segments[-1][0] + duration, state)
        elif len(self._segments) >= 1024:
            raise ValueError("too many segments")
        else:
            self._segments.append((duration, state))
        self._total = total
        return self

    @property
    def segments(self) -> tuple[tuple[int, int], ...]:
        return tuple(self._segments)


class Outputs:
    """Static D16–D23. STOP holds the bank until release or session loss."""

    def __init__(self, device: ThingDAQ) -> None:
        self._device = device
        self._ticket = 0
        self._fixture = self._pattern_fixture = 0
        self._owned = False
        self._pattern_owned = False

    def _bind_fixture(
        self, serial: str, fixture: int, *, pattern: bool = False
    ) -> None:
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
            if pattern:
                self._pattern_fixture = fixture
            else:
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
            self._owned = self._pattern_owned = False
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

    program = Program

    def _pattern(
        self,
        op: c.PatternOp,
        generation: int = 0,
        state: int = 0,
        index: int = 0,
        arg: int = 0,
        repeat: int = 0,
    ) -> PatternStatus:
        from .client import DeviceCommandError, ThingDAQError, UnexpectedMessageError

        d = self._device
        d._ensure_open()
        session = d._v3
        if (
            not session
            or not session.identity
            or not (d._vendor or session.identity.simulated)
        ):
            raise ThingDAQError("pattern requires a v3 vendor or simulated session")
        query = op == c.PatternOp.STATUS
        payload = struct.pack(
            c.PATTERN_REQUEST_STRUCT_FORMAT,
            op,
            state,
            index,
            0 if query else self._ticket,
            generation,
            arg,
            repeat,
        )
        try:
            reply = session.command(c.CommandKind.PATTERN, payload)
            result = reply.value
            if (
                not isinstance(result, PatternStatus)
                or result.op != op
                or reply.run_id != session.run_id
                or (not query and result.ticket != self._ticket + 1)
                or (
                    op in (c.PatternOp.BEGIN, c.PatternOp.APPEND)
                    and (
                        result.staging != generation
                        or result.received
                        != (index + 1 if op == c.PatternOp.APPEND else 0)
                    )
                )
                or (
                    op in (c.PatternOp.COMMIT, c.PatternOp.ARM)
                    and result.generation != generation
                )
                or (
                    op == c.PatternOp.ARM
                    and (
                        result.phase != c.PatternPhase.ARMED or result.direction != 255
                    )
                )
                or (
                    op == c.PatternOp.CLEAR
                    and (result.direction or result.generation or result.loading)
                )
            ):
                raise UnexpectedMessageError("inconsistent pattern ACK")
        except DeviceCommandError:
            raise
        except Exception:
            self._owned = self._pattern_owned = False
            d.close(stop=False)
            raise
        self._ticket = result.ticket
        if not query:
            self._pattern_owned = op != c.PatternOp.CLEAR
        return result

    def progress(self) -> PatternStatus:
        with self._device._lock:
            return self._pattern(c.PatternOp.STATUS)

    def upload(self, program: Program) -> PatternStatus:
        if not isinstance(program, Program) or not program.segments:
            raise ValueError("nonempty program required")
        with self._device._lock:
            status = self.progress()
            generation = status.ticket
            segments = program.segments
            n = len(segments)
            if n > status.capacity:
                raise ValueError("program exceeds device capacity")
            header = struct.pack(
                "<IBHII", generation, program._idle, n, program._total, program._repeat
            )
            checksum = zlib.adler32(header)
            self._pattern(
                c.PatternOp.BEGIN,
                generation,
                program._idle,
                n,
                program._total,
                program._repeat,
            )
            for i, (duration, state) in enumerate(segments):
                self._pattern(c.PatternOp.APPEND, generation, state, i, duration)
                checksum = zlib.adler32(struct.pack("<IB", duration, state), checksum)
            return self._pattern(c.PatternOp.COMMIT, generation, arg=checksum)

    def arm(self) -> PatternStatus:
        from .client import ThingDAQError

        with self._device._lock:
            status = self.progress()
            fixture = self._pattern_fixture if self._device._vendor else 1
            if (
                not fixture
                or not status.advertised
                or not self._pattern_owned
                or status.phase != c.PatternPhase.COMMITTED
            ):
                raise ThingDAQError("requires committed program and assigned fixture")
            return self._pattern(c.PatternOp.ARM, status.generation, arg=fixture)

    def clear(self) -> PatternStatus:
        with self._device._lock:
            return self._pattern(c.PatternOp.CLEAR, self.progress().generation)
