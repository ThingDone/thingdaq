"""V3 pattern simulator. Time advances with the acquisition epoch, never wall time."""

import struct
import zlib
from bisect import bisect_right

from ._generated import protocol_v3_constants as c
from .models_v3 import PatternStatus

Op = c.PatternOp
Phase = c.PatternPhase
Error = c.ErrorCode


class Playback:
    def __init__(self):
        self.phase = Phase.EMPTY
        self.generation = self.staging = self.emitted = self.completion = self.fault = 0
        self.upload = []
        self.trace = []
        self.segment = self.plays = self.scheduled = 0

    @property
    def driving(self):
        return self.phase in (Phase.ARMED, Phase.PLAYING, Phase.HELD, Phase.FAULT)

    def command(self, d, payload, bare):
        op, state, index, ticket, generation, arg, repeat = struct.unpack(
            c.PATTERN_REQUEST_STRUCT_FORMAT, payload
        )
        if op not in tuple(Op):
            return Error.INVALID_PAYLOAD
        if op == Op.STATUS:
            if any(payload[1:]):
                return Error.INVALID_PAYLOAD
        elif (
            ticket != d._ticket
            or ticket >= 0xFFFFFFFF
            or (ticket == 0xFFFFFFFE and op != Op.CLEAR)
        ):
            return Error.INVALID_REQUEST_ID
        elif (
            d.state != c.DeviceState.STOPPED
            or d._pending_data
            or d._rollback_pending
            or (d._direction and not self.driving)
        ):
            return Error.BUSY
        elif op == Op.CLEAR:
            if generation != self.generation or state or index or arg or repeat:
                return Error.INVALID_PAYLOAD
            d._direction = 0
            self.__init__()
        elif self.driving:
            return Error.BUSY
        elif op == Op.BEGIN:
            if (
                generation != ticket
                or not 1 <= index <= 1024
                or not arg
                or arg * repeat * 8 >= 1 << 64
            ):
                return Error.INVALID_PAYLOAD
            self.staging = generation
            self.header = (generation, state, index, arg, repeat)
            self.upload = []
            self.sum = 0
        elif op == Op.ARM:
            s = d.settings
            if (
                not bare
                or s.gpio_width_bits != 8
                or s.source != c.Source.HARDWARE
                or s.rate_profile != 0
                or s.stream_mask != 3
            ):
                return Error.UNSUPPORTED_CONFIGURATION
            if (
                arg != 1
                or generation != self.generation
                or state
                or repeat
                or index
                or self.phase != Phase.COMMITTED
            ):
                return Error.INVALID_PAYLOAD
            d._direction = 255
            d._latch = self.idle
            self.phase = Phase.ARMED
            self.staging = 0
            self.upload = []
        elif not self.staging or generation != self.staging or repeat:
            return Error.INVALID_PAYLOAD
        elif op == Op.APPEND:
            if (
                not arg
                or index != len(self.upload)
                or index >= self.header[2]
                or self.sum + arg > self.header[3]
            ):
                return Error.INVALID_PAYLOAD
            self.sum += arg
            self.upload.append((arg, state))
        else:
            if (
                state
                or index
                or len(self.upload) != self.header[2]
                or self.sum != self.header[3]
            ):
                return Error.INVALID_PAYLOAD
            raw = struct.pack("<IBHII", *self.header) + b"".join(
                struct.pack("<IB", *seg) for seg in self.upload
            )
            if zlib.adler32(raw) != arg:
                return Error.CHECKSUM_MISMATCH
            self.generation, self.idle, _, self.total, self.repeat = self.header
            self.segments = self.upload
            self.ends = []
            end = 0
            for duration, _ in self.segments:
                end += duration
                self.ends.append(end)
            self.upload = []
            self.staging = 0
            self.phase = Phase.COMMITTED
        if op != Op.STATUS:
            d._ticket += 1
        if self.phase == Phase.PLAYING:
            self._schedule()
        lead = self.scheduled - self.emitted
        return PatternStatus(
            Op(op),
            bare and d._ticket < 0xFFFFFFFE,
            self.phase,
            self.fault,
            d._ticket,
            self.generation,
            self.staging,
            len(self.upload),
            1024,
            self.segment,
            max(0, (lead - 1) // 1024) if self.phase == Phase.PLAYING else 0,
            d._latch,
            d._direction,
            bool(self.staging),
            lead,
            self.plays,
            self.emitted + lead,
            self.emitted,
            self.completion,
        )

    def _schedule(self):
        self.scheduled = (self.emitted // 1024 + 3) * 1024
        if self.repeat:
            self.scheduled = min(self.scheduled, self.total * self.repeat)

    def advance(self, d, elapsed):
        if self.phase != Phase.PLAYING:
            return
        n = min(elapsed, self.total * self.repeat) if self.repeat else elapsed
        if n <= self.emitted:
            return
        for t in range(self.emitted, min(4096, n)):
            i = bisect_right(self.ends, t % self.total)
            self.trace.append((8 * t, self.segments[i][1]))
        self.emitted = n
        self._schedule()
        self.plays = n // self.total
        self.segment = bisect_right(self.ends, (n - 1) % self.total)
        d._latch = self.segments[self.segment][1]
        if self.repeat and self.plays == self.repeat:
            self.phase = Phase.HELD
            self.completion = n * 8

    def stop(self, fault=0):
        if self.phase in (Phase.ARMED, Phase.PLAYING):
            self.fault = fault
            self.phase = Phase.FAULT if fault else Phase.HELD
