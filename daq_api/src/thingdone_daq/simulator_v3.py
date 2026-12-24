"""Opt-in simulated Teensy 4.0 public-v3 peer; clocks are metadata only."""

from __future__ import annotations

import struct
import time
from collections import deque
from dataclasses import dataclass, replace

from ._generated import protocol_v3_constants as c
from ._incremental import BoundedIncrementalParser, BytesLike
from .models_v3 import (
    OutputStatus,
    V3AppliedSettings,
    V3Capabilities,
    V3Carrier,
    V3Clocks,
    V3GpioCapture,
    V3Info,
    V3Rate,
    V3Response,
    V3ResponseValue,
    V3Settings,
    V3Status,
    V3Stop,
)
from .protocol_v3 import (
    V3ChecksumMismatchError,
    V3FrameValidationError,
    compute_v3_checksum,
    encode_adc_payload,
    encode_gpio_payload,
    encode_v3_frame,
)
from .simulator import SimulatorInputError
from .synthetic import (
    SyntheticGPIOPattern,
    synthetic_gpio_payload,
    synthetic_v3_adc_payload,
)

_HEADER = struct.Struct(c.HEADER_STRUCT_FORMAT)
_U64_MAX = (1 << 64) - 1
_REQUEST_KINDS = frozenset(map(int, c.CommandKind))
_DIRECT = V3Carrier(
    c.CarrierMode.AUTO,
    c.CarrierPath.DIRECT,
    c.CarrierProbe.NO_MATCH,
    c.CarrierFault.NONE,
)


@dataclass(frozen=True)
class _Envelope:
    total_length: int


def _request_header(data: bytearray, offset: int) -> _Envelope:
    fields = _HEADER.unpack_from(data, offset)
    magic, version, _, _, size, checksum, _, total, payload = fields[:9]
    # Admit only trusted framing here. Semantic errors need correlated replies,
    # so the stricter host-side V3FrameParser cannot serve as device ingress.
    if (
        magic != c.MAGIC
        or version != c.PROTOCOL_VERSION
        or size != c.HEADER_SIZE
        or checksum != c.ChecksumAlgorithm.ADLER32
        or total != c.MIN_FRAME_BYTES + payload
        or not c.MIN_FRAME_BYTES <= total <= c.MAX_COMMAND_FRAME_BYTES
    ):
        raise V3FrameValidationError("untrusted command framing")
    return _Envelope(total)


def _request_bytes(data: bytearray, offset: int, header: _Envelope) -> bytes:
    wire = bytes(data[offset : offset + header.total_length])
    expected = compute_v3_checksum(wire[:-4])
    observed = struct.unpack_from("<I", wire, len(wire) - 4)[0]
    if expected != observed:
        raise V3ChecksumMismatchError(expected, observed)
    return wire


class SimulatedV3Device:
    """Explicit v3 persona for the existing :class:`InMemoryTransport`.

    Board defaults include HARDWARE source, meaning emulated board input here;
    INFO always identifies this device as simulated. Like the normal firmware,
    it advertises only fixed 600 MHz configurations. No physical timing claims
    are made. Direct ``next_data_frame`` calls transfer whole
    frames; the transport reports any partial data tail through
    ``set_transport_pending_data`` so STOP cannot prematurely report STOPPED.
    """

    def __init__(
        self,
        *,
        build_id: str = "thingdaq-simulator-v3",
        experimental_rates: bool = False,
        gpio8_index: bool = False,
        gpio8_rle: bool = False,
        gpio12_rle: bool = False,
        static_bank: bool = False,
        gpio4_packed: bool = False,
        flexio4: bool = False,
        carrier: V3Carrier | None = _DIRECT,
        max_receive_bytes: int = c.MAX_CONTROL_FRAME_BYTES,
        max_requests_per_receive: int = 8,
    ) -> None:
        if max_receive_bytes < c.MIN_FRAME_BYTES:
            raise ValueError("max_receive_bytes must hold at least one frame")
        if max_requests_per_receive <= 0:
            raise ValueError("max_requests_per_receive must be positive")
        self._build_id = build_id
        self._request_kinds = _REQUEST_KINDS
        if carrier is None:  # v1.3.0 has no GET_CARRIER.
            self._request_kinds = _REQUEST_KINDS.difference([c.CommandKind.GET_CARRIER])
        if not static_bank:
            self._request_kinds = self._request_kinds.difference(
                [c.CommandKind.STATIC_BANK]
            )
        elif carrier is _DIRECT:
            carrier = V3Carrier(
                c.CarrierMode.BARE,
                c.CarrierPath.DIRECT,
                c.CarrierProbe.SKIPPED,
                c.CarrierFault.NONE,
            )
        self.latch_trace: deque[tuple[int, int, int]] = deque(maxlen=4096)
        self._max_receive_bytes = max_receive_bytes
        self._max_requests_per_receive = max_requests_per_receive
        canonical = V3Capabilities.canonical()
        cpu = canonical.defaults.cpu_profile
        self._capabilities = replace(
            canonical,
            cpu_profiles=tuple(
                p for p in canonical.cpu_profiles if p.cpu_profile == cpu
            ),
            configurations=tuple(
                s for s in canonical.configurations if s.cpu_profile == cpu
            ),
        )
        self._experimental_pages: dict[int, V3Capabilities] = {}
        if gpio4_packed and carrier is _DIRECT:
            carrier = V3Carrier(
                c.CarrierMode.BARE,
                c.CarrierPath.DIRECT,
                c.CarrierProbe.SKIPPED,
                c.CarrierFault.NONE,
            )
        if gpio4_packed and (
            not carrier
            or carrier.mode != c.CarrierMode.BARE
            or carrier.path != c.CarrierPath.DIRECT
        ):
            raise ValueError("packed GPIO4 requires bare direct input")
        if flexio4 and not gpio4_packed:
            raise ValueError("FlexIO2 requires packed GPIO4")
        if (
            gpio4_packed or gpio8_index or gpio8_rle or gpio12_rle
        ) and not experimental_rates:
            raise ValueError("indexed GPIO8 requires experimental rates")
        if experimental_rates:
            candidates = tuple(
                map(
                    V3Settings.from_bytes,
                    c.EXPERIMENTAL_CONFIGURATIONS
                    + tuple(
                        row
                        for row in c.INDEXED_CONFIGURATIONS
                        if (
                            gpio12_rle
                            if row[c.SETTINGS_GPIO_POLICY_OFFSET]
                            else gpio8_index
                        )
                    )
                    + tuple(
                        row
                        for row in c.GPIO8_CONFIGURATIONS
                        if gpio8_rle and row[c.SETTINGS_GPIO_POLICY_OFFSET]
                    )
                    + (c.GPIO4_CONFIGURATIONS if gpio4_packed else ())
                    + (c.FLEXIO4_CONFIGURATIONS if flexio4 else ()),
                )
            )
            for raw in (
                c.EXPERIMENTAL_RATE_PROFILES
                + (
                    c.INDEXED_RATE_PROFILES
                    if gpio8_index or gpio12_rle or gpio4_packed
                    else ()
                )
                + (c.FLEXIO4_RATE_PROFILES if flexio4 else ())
            ):
                rate = V3Rate.from_bytes(raw)
                settings = tuple(
                    s for s in candidates if s.rate_profile == rate.rate_profile
                )
                page = replace(
                    self._capabilities,
                    defaults=settings[0],
                    configurations=settings,
                    gpio_capability=(5 if flexio4 else 4)
                    if any(s.gpio_width_bits == 4 for s in settings)
                    else 0,
                    rate_profiles=(rate,),
                )
                # The opt-in static-bank peer replays pre-release research runs.
                self._experimental_pages[rate.rate_profile] = (
                    page if static_bank else page._for_firmware("1.4.0")
                )
        self._request_parser = BoundedIncrementalParser(
            magic_bytes=c.MAGIC.to_bytes(4, "little"),
            header_size=c.HEADER_SIZE,
            max_frame_bytes=c.MAX_COMMAND_FRAME_BYTES,
            decode_header=_request_header,
            decode_frame=_request_bytes,
            validation_error=V3FrameValidationError,
            checksum_error=V3ChecksumMismatchError,
        )
        self._recent_request_ids: deque[int] = deque(maxlen=16)
        self._carrier = None
        self.reboot()
        self._carrier = carrier
        self.info().to_payload()  # Validate identity at construction.

    @property
    def state(self) -> c.DeviceState:
        return self._state

    @property
    def settings(self) -> V3Settings:
        return self._settings

    @property
    def run_id(self) -> int:
        return self._run_id

    @property
    def max_receive_bytes(self) -> int:
        return self._max_receive_bytes

    def _page(self, profile: int) -> V3Capabilities | None:
        if profile == self._capabilities.defaults.rate_profile:
            return self._capabilities
        return self._experimental_pages.get(profile)

    def _reset_epoch(self) -> None:
        self._backend_seen = False
        self._index_page_seen = 0
        self._index_readback = False
        self._parser_errors = 0
        self._frames = [0, 0]
        self._items = [0, 0]
        self._frames_dropped = [0, 0]
        self._items_dropped = [0, 0]
        self._gap_before = [False, False]
        self._epoch_start = [True, True]
        self._last_epoch_start = False
        self._next_stream_index = 0
        self._last_stream_index = 0
        self._last_item_count = 0

    def reboot(self) -> None:
        """Reset board settings, counters and replay state (use while detached)."""
        if self._carrier is not None:
            self._carrier = replace(self._carrier, fault=c.CarrierFault.NONE)
        self._ticket = 1
        self._direction = self._latch = 0
        self.latch_trace.clear()
        self._settings = self._capabilities.defaults
        self._state = c.DeviceState.STOPPED
        self._run_id = 0
        self._capture: dict[str, int] = {}
        self._pending_data = False
        self._arm_failure = False
        self._rollback_pending = False
        self._transport_errors = 0
        self._reset_epoch()
        self._request_parser.reset()
        self._recent_request_ids.clear()

    def begin_host_session(self) -> None:
        """Reconnect clears parser/replay state, preserving settings and run."""
        self._backend_seen = self._index_page_seen = self._index_readback = False
        self.end_host_session()
        self._request_parser.reset_session()
        self._recent_request_ids.clear()

    def end_host_session(self) -> None:
        if self._direction:
            self._direction = 0
            self.latch_trace.append((time.monotonic_ns(), self._latch, 0))
        self._ticket = min(self._ticket + 1, 0xFFFFFFFF)

    def _bank(self, request_id: int, payload: bytes) -> bytes:
        op, value, mask, reserved, ticket, fixture = struct.unpack(
            c.STATIC_BANK_REQUEST_STRUCT_FORMAT, payload
        )
        kind = c.CommandKind.STATIC_BANK

        def reject(code: c.ErrorCode) -> bytes:
            return self._reply(kind, request_id, error=code)

        bare = self._carrier == V3Carrier(
            c.CarrierMode.BARE,
            c.CarrierPath.DIRECT,
            c.CarrierProbe.SKIPPED,
            c.CarrierFault.NONE,
        )
        if reserved or op not in tuple(c.BankOp):
            return reject(c.ErrorCode.INVALID_PAYLOAD)
        if op == c.BankOp.STATUS:
            if any(payload[1:]):
                return reject(c.ErrorCode.INVALID_PAYLOAD)
        elif ticket != self._ticket or ticket == 0xFFFFFFFF:
            return reject(c.ErrorCode.INVALID_REQUEST_ID)
        elif op == c.BankOp.RELEASE:
            if value or mask or fixture:
                return reject(c.ErrorCode.INVALID_PAYLOAD)
            self.end_host_session()
        else:
            if not bare or ticket >= 0xFFFFFFFE:
                return reject(c.ErrorCode.UNSUPPORTED_CONFIGURATION)
            if self._settings.gpio_width_bits != 8:
                return reject(c.ErrorCode.INVALID_STATE)
            if op == c.BankOp.ENABLE:
                if (
                    self._direction
                    or self._state != c.DeviceState.STOPPED
                    or self._pending_data
                    or self._rollback_pending
                ):
                    return reject(c.ErrorCode.INVALID_STATE)
                if mask != 255 or fixture != 1:
                    return reject(c.ErrorCode.INVALID_PAYLOAD)
            elif not mask or fixture:
                return reject(c.ErrorCode.INVALID_PAYLOAD)
            elif not self._direction:
                return reject(c.ErrorCode.INVALID_STATE)
            self._latch = (self._latch & ~mask) | (value & mask)
            self._direction = 255
            self._ticket += 1
            self.latch_trace.append((time.monotonic_ns(), self._latch, self._direction))
        return self._reply(
            kind,
            request_id,
            OutputStatus(
                c.BankOp(op),
                bare and self._ticket < 0xFFFFFFFE,
                self._latch,
                self._latch,
                self._direction,
                0,
                True,
                self._ticket,
            ),
        )

    def record_transport_error(self) -> None:
        self._transport_errors = min(self._transport_errors + 1, _U64_MAX)

    def set_arm_failure(self, enabled: bool) -> None:
        """Fail hardware START and hold rollback until the injection clears."""
        self._arm_failure = enabled
        if not enabled:
            self._rollback_pending = False

    def set_transport_pending_data(self, pending: bool) -> None:
        """Report the existing transport's single complete-or-partial data frame."""
        self._pending_data = pending
        if not pending and self._state == c.DeviceState.DRAINING:
            self._state = c.DeviceState.STOPPED

    def discard_transport_data(self) -> None:
        """Account for an incomplete frame discarded when a transport closes."""
        if self._pending_data:
            stream = self._last_stream_index
            self._frames_dropped[stream] = min(
                self._frames_dropped[stream] + 1, _U64_MAX
            )
            self._items_dropped[stream] = min(
                self._items_dropped[stream] + self._last_item_count, _U64_MAX
            )
            self._gap_before[stream] = True
            self._epoch_start[stream] = self._last_epoch_start
        self.set_transport_pending_data(False)

    def info(self) -> V3Info:
        return V3Info(
            c.BoardId.TEENSY_40,
            c.McuId.IMXRT1062,
            True,
            "SIM-TEENSY40-V3",
            "0.3.0-sim",
            self._build_id,
            V3Clocks.for_profile(self._settings.cpu_profile),
        )

    def status(self) -> V3Status:
        return V3Status(
            self._state,
            self._run_id,
            int(self._pending_data),
            self._frames[0],
            self._frames_dropped[0],
            self._items[0],
            self._items_dropped[0],
            self._frames[1],
            self._frames_dropped[1],
            self._items[1],
            self._items_dropped[1],
            parser_errors=self._parser_errors if self._carrier is None else None,
        )

    def receive(self, data: BytesLike) -> tuple[bytes, ...]:
        if memoryview(data).nbytes > self._max_receive_bytes:
            raise SimulatorInputError(
                f"receive accepts at most {self._max_receive_bytes} bytes"
            )
        return tuple(
            self._handle_request(wire, busy=index >= self._max_requests_per_receive)
            for index, wire in enumerate(self._request_parser.feed(data))
        )

    def _reply(
        self,
        kind: int,
        request_id: int,
        value: V3ResponseValue | None = None,
        error: c.ErrorCode = c.ErrorCode.OK,
    ) -> bytes:
        known = kind in self._request_kinds
        return V3Response(
            c.COMMAND_RESPONSE_KINDS[c.CommandKind(kind)]
            if known
            else c.FrameKind.ERROR_RESPONSE,
            request_id,
            self._run_id,
            c.ResponseStatus.OK if error == c.ErrorCode.OK else c.ResponseStatus.ERROR,
            error,
            value,
            None if known else kind,
        ).to_bytes()

    def _handle_request(self, wire: bytes, *, busy: bool) -> bytes:
        (
            _,
            _,
            kind,
            flags,
            _,
            _,
            reserved,
            _,
            payload_size,
            run,
            sequence,
            request_id,
            ticks,
            count,
        ) = _HEADER.unpack_from(wire)
        if kind not in self._request_kinds:
            # v1.3.0 counted a rejected candidate even when it sent a reply.
            self._parser_errors = min(self._parser_errors + 1, 0xFFFFFFFF)
            # Unknown kinds precede replay validation; zero IDs are the sole
            # correlation exception and must report INVALID_REQUEST_ID.
            if request_id and request_id not in self._recent_request_ids:
                self._recent_request_ids.append(request_id)
            error = (
                c.ErrorCode.UNKNOWN_FRAME_KIND
                if request_id
                else c.ErrorCode.INVALID_REQUEST_ID
            )
            return self._reply(kind, request_id, error=error)
        if request_id == 0 or request_id in self._recent_request_ids:
            return self._reply(kind, request_id, error=c.ErrorCode.INVALID_REQUEST_ID)
        self._recent_request_ids.append(request_id)
        if flags:
            return self._reply(kind, request_id, error=c.ErrorCode.INVALID_FLAGS)
        expected = c.SETTINGS_PAYLOAD_SIZE if kind == c.CommandKind.CONFIGURE else 0
        if kind == c.CommandKind.STATIC_BANK:
            expected = c.STATIC_BANK_REQUEST_PAYLOAD_SIZE
        if kind == c.CommandKind.GET_CAPABILITIES and payload_size == 1:
            expected = 1
        if payload_size != expected:
            return self._reply(kind, request_id, error=c.ErrorCode.INVALID_LENGTH)
        if reserved or run or sequence or ticks or count:
            return self._reply(kind, request_id, error=c.ErrorCode.INVALID_PAYLOAD)
        candidate = None
        unsupported = False
        if kind == c.CommandKind.CONFIGURE:
            try:
                candidate = V3Settings.from_bytes(wire[c.HEADER_SIZE : -4])
                page = self._page(candidate.rate_profile)
                if (
                    page is None
                    or (candidate.gpio_width_bits == 4 and not self._backend_seen)
                    or (
                        (
                            candidate.gpio_width_bits == 4
                            or candidate.rate_profile == c.RateProfile.GPIO8_INDEX_12MHZ
                        )
                        and self._index_page_seen != candidate.rate_profile
                    )
                ):
                    unsupported = True
                else:
                    page.require_supported(candidate)
            except V3FrameValidationError as exc:
                if exc.error_code != c.ErrorCode.UNSUPPORTED_CONFIGURATION:
                    return self._reply(kind, request_id, error=exc.error_code)
                unsupported = True
        if busy:
            return self._reply(kind, request_id, error=c.ErrorCode.BUSY)
        if kind == c.CommandKind.STATIC_BANK:
            return self._bank(request_id, wire[c.HEADER_SIZE : -4])
        if (
            self._direction
            and kind in (c.CommandKind.CONFIGURE, c.CommandKind.START)
            and (candidate or self._settings).gpio_width_bits != 8
        ):
            return self._reply(kind, request_id, error=c.ErrorCode.BUSY)
        if self._rollback_pending and kind in (
            c.CommandKind.GET_STATUS,
            c.CommandKind.STOP,
        ):
            return self._reply(kind, request_id, error=c.ErrorCode.INTERNAL_ERROR)
        if kind in (c.CommandKind.CONFIGURE, c.CommandKind.START):
            if self._state == c.DeviceState.RUNNING:
                return self._reply(kind, request_id, error=c.ErrorCode.INVALID_STATE)
            if (
                self._rollback_pending
                or self._state == c.DeviceState.DRAINING
                or self._pending_data
            ):
                return self._reply(kind, request_id, error=c.ErrorCode.BUSY)
        if unsupported:
            return self._reply(
                kind, request_id, error=c.ErrorCode.UNSUPPORTED_CONFIGURATION
            )
        value: V3ResponseValue
        if kind == c.CommandKind.INFO:
            value = self.info()
        elif kind == c.CommandKind.GET_GPIO_CAPTURE:
            pages = [
                p
                for p, caps in self._experimental_pages.items()
                if caps.gpio4_supported
            ]
            if not pages:
                return self._reply(
                    kind, request_id, error=c.ErrorCode.UNSUPPORTED_CONFIGURATION
                )
            if self._state == c.DeviceState.STOPPED:
                self._backend_seen = self._index_page_seen in pages
            value = V3GpioCapture(
                self._experimental_pages[pages[0]].gpio_capability,
                sum(1 << (p - 6) for p in pages),
                **self._capture,
            )
        elif kind == c.CommandKind.GET_CAPABILITIES:
            profile = (
                wire[c.HEADER_SIZE]
                if payload_size
                else self._capabilities.defaults.rate_profile
            )
            page = self._page(profile)
            if page is None:
                return self._reply(
                    kind, request_id, error=c.ErrorCode.UNSUPPORTED_CONFIGURATION
                )
            value = page
            if self._state == c.DeviceState.STOPPED:
                self._index_readback = False
                self._backend_seen = False
                self._index_page_seen = int(profile)
        elif kind == c.CommandKind.GET_CARRIER:
            assert self._carrier is not None
            value = self._carrier
        elif kind == c.CommandKind.GET_STATUS:
            value = self.status()
        elif kind == c.CommandKind.STOP:
            self._state = (
                c.DeviceState.DRAINING if self._pending_data else c.DeviceState.STOPPED
            )
            value = V3Stop(self._state, self._run_id, int(self._pending_data))
        else:
            if kind == c.CommandKind.CONFIGURE:
                assert candidate is not None
                self._settings = candidate
                self._index_readback = False
            elif kind == c.CommandKind.GET_SETTINGS:
                self._index_readback = (
                    self._settings.gpio_width_bits != 4 or self._backend_seen
                ) and self._index_page_seen == self._settings.rate_profile
            elif kind == c.CommandKind.START:
                if (
                    self._settings.gpio_width_bits == 4
                    or self._settings.rate_profile == c.RateProfile.GPIO8_INDEX_12MHZ
                ) and not self._index_readback:
                    return self._reply(
                        kind, request_id, error=c.ErrorCode.UNSUPPORTED_CONFIGURATION
                    )
                if (
                    self._carrier is not None
                    and self._settings.source == c.Source.HARDWARE
                    and self._settings.stream_mask & c.StreamMask.GPIO
                    and (
                        self._carrier.path == c.CarrierPath.UNAVAILABLE
                        or self._carrier.fault != c.CarrierFault.NONE
                    )
                ):
                    return self._reply(kind, request_id, error=c.ErrorCode.BUSY)
                if self._arm_failure and self._settings.source == c.Source.HARDWARE:
                    self._rollback_pending = True
                    return self._reply(
                        kind, request_id, error=c.ErrorCode.INTERNAL_ERROR
                    )
                self._index_page_seen = 0
                self._index_readback = False
                self._run_id = (self._run_id + 1) & 0xFFFFFFFF or 1
                self._reset_epoch()
                self._capture = {}
                if (
                    self._settings.gpio_width_bits == 4
                    and self._settings.source == c.Source.HARDWARE
                ):
                    page = self._page(self._settings.rate_profile)
                    assert page is not None
                    root, compare = (
                        24_000_000,
                        24_000_000 // self._settings.gpio_sample_rate_hz - 1,
                    )
                    if page.flexio4:
                        _, _, root, compare = next(
                            struct.unpack("<BIIH", row)
                            for row in c.FLEXIO4_CLOCKS
                            if row[0] == self._settings.rate_profile
                        )
                    self._capture = {
                        "active_page": int(self._settings.rate_profile),
                        "gpio_capture_root_hz": root,
                        "gpio_capture_compare": compare,
                        "gpio_shifter_overflows": 0,
                        "gpio_descriptor_errors": 0,
                    }
                self._state = c.DeviceState.RUNNING
            value = V3AppliedSettings(
                self._settings, V3Clocks.for_profile(self._settings.cpu_profile)
            )
        return self._reply(kind, request_id, value)

    def _gpio_payload(self, first: int, count: int, sequence: int) -> bytes:
        """Supply logical samples before applying the negotiated wire encoding."""
        pattern = (
            SyntheticGPIOPattern.ALL_ZERO
            if sequence % 2 == 0
            else SyntheticGPIOPattern.HIGH_TRANSITION
        )
        return synthetic_gpio_payload(
            first, count, aux_bank_mode=self.settings.aux_bank_mode, pattern=pattern
        )

    def next_data_frame(self) -> bytes | None:
        if self._state != c.DeviceState.RUNNING or self._pending_data:
            return None
        settings = self._settings
        streams = [
            index
            for index, mask in enumerate((c.StreamMask.ADC, c.StreamMask.GPIO))
            if settings.stream_mask & mask
        ]
        rate = V3Rate.for_profile(settings.rate_profile)
        periods = (rate.adc_pair_period_ticks, rate.gpio_position_step)
        if settings.rate_profile == c.RateProfile.ADC_1MHZ_GPIO_1MHZ:
            stream = streams[self._next_stream_index % len(streams)]
        else:
            stream = min(streams, key=lambda i: self._items[i] * periods[i])
        first = self._items[stream]
        sequence = self._frames[stream]
        if stream == 0:
            count = c.MAX_ADC_PAIRS
            # Reuse the legacy ramp with v3 edge pairs and nibble patterns.
            pairs = tuple(
                struct.iter_unpack("<HH", synthetic_v3_adc_payload(first, count))
            )
            payload = encode_adc_payload(pairs, policy=settings.adc_policy)
            kind = c.FrameKind.ADC_DATA
        else:
            count = c.MAX_LOGICAL_PAYLOAD_BYTES // ((settings.gpio_width_bits + 7) // 8)
            if (
                settings.gpio_width_bits == 4
                or rate.gpio_indexed
                or (settings.rate_profile == 6 and settings.gpio_policy)
            ):
                count = c.FIRMWARE_PAGE_BYTES
            raw = self._gpio_payload(first, count, sequence)
            samples = (
                tuple(x >> 4 for x in raw)
                if settings.gpio_width_bits == 4
                else tuple(raw)
                if settings.gpio_width_bits == 8
                else tuple(value for (value,) in struct.iter_unpack("<H", raw))
            )
            payload = encode_gpio_payload(
                samples,
                width_bits=settings.gpio_width_bits,
                policy=settings.gpio_policy,
            )
            kind = c.FrameKind.GPIO_DATA
        period = periods[stream]
        if (first + count) * period > _U64_MAX:
            self._state = c.DeviceState.STOPPED
            return None
        flags = c.FrameFlag.EPOCH_START if self._epoch_start[stream] else c.FrameFlag(0)
        if self._gap_before[stream]:
            flags |= c.FrameFlag.GAP_BEFORE
        if settings.source == c.Source.SYNTHETIC:
            flags |= c.FrameFlag.SYNTHETIC
        wire = encode_v3_frame(
            kind,
            payload,
            flags=flags,
            run_id=self._run_id,
            sequence=sequence & 0xFFFFFFFF,
            first_sample_ticks=first * period,
            item_count=count,
        )
        self._frames[stream] = min(sequence + 1, _U64_MAX)
        self._items[stream] = min(first + count, _U64_MAX)
        self._gap_before[stream] = False
        self._last_epoch_start = self._epoch_start[stream]
        self._epoch_start[stream] = False
        self._last_stream_index = stream
        self._last_item_count = count
        self._next_stream_index = (self._next_stream_index + 1) % len(streams)
        return wire
