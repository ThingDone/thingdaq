"""Synchronous public API built on the shared transport and reader layers."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from enum import Enum
from math import isfinite
from threading import RLock
from time import sleep
from types import TracebackType
from typing import Literal, TypeAlias

from . import _usb_contract
from ._generated import protocol_constants as constants
from ._generated import protocol_v2_constants as v2_constants
from ._generated import protocol_v3_constants as v3_constants
from .checksum import HOST_SUPPORTED_CHECKSUM_ALGORITHMS
from .diagnostics import snapshot_firmware_faults
from .discovery import (
    DEFAULT_DISCOVERY_TIMEOUT,
    DeviceNotFoundError,
    DiscoveredDevice,
    HardwareSerial,
    SerialPortCandidate,
    enumerate_candidates,
    select_device,
)
from .discovery import (
    discover as discover_devices,
)
from .identity import (
    DeviceIdentitySnapshot,
    ExpectedDeviceIdentity,
    IdentityValidationError,
    validate_device_identity,
)
from .models import (
    AdcAcquisitionStatus,
    ADCBlock,
    AdcBlockMetadata,
    AuxBankMode,
    CommandResponse,
    DAQConfiguration,
    DeviceCapabilities,
    DeviceInfo,
    FirmwareCounters,
    FirmwareLossEvidence,
    GPIOBlock,
    GpioCaptureDiagnosticResult,
    GpioClockDiagnosticRequest,
    GpioClockDiagnosticResult,
    HostCounters,
    HostQueueLoss,
    LossCounters,
    RateProfile,
    RateProfileTiming,
    ResponseValue,
    Status,
    StreamAnomaly,
    StreamAnomalyReason,
    StreamGap,
    analyze_stream_continuity,
)
from .models_v3 import (
    V3AppliedSettings,
    V3Capabilities,
    V3Carrier,
    V3GpioCapture,
    V3Info,
    V3Settings,
    V3Status,
)
from .negotiation import InfoNegotiation
from .outputs import Outputs
from .protocol import ParserCounters
from .protocol_v2 import (
    IncrementalCompatibleFrameParser,
    RuntimeHealth,
    TemperatureReading,
)
from .protocol_v3 import V3FrameValidationError
from .reader import (
    DEFAULT_MAX_QUEUED_BLOCKS,
    BackgroundReader,
    DeviceDisconnectedError,
    QueueWaitTimeoutError,
    ReaderClosedError,
    ReaderCounters,
    ReaderProtocolError,
    RequestTimeoutError,
    StreamStoppedError,
)
from .session_v3 import V3Session
from .simulator import SimulatedDevice
from .simulator_v3 import SimulatedV3Device
from .synthetic import (
    SyntheticGPIOPattern,
    SyntheticPatternError,
    validate_synthetic_block,
)
from .transport import ByteTransport, InMemoryTransport, SerialTransport
from .usb_bulk import DEFAULT_IN_TRANSFERS, DEFAULT_TRANSFER_BYTES, UsbBulkTransport
from .usb_transport import UsbBackend, VendorDevice

DataBlock: TypeAlias = ADCBlock | GPIOBlock
LossReport: TypeAlias = StreamGap | HostQueueLoss | StreamAnomaly
StreamItem: TypeAlias = DataBlock | LossReport
SerialTransportFactory: TypeAlias = Callable[[str], ByteTransport]


class SessionRecoveryPolicy(str, Enum):
    """How a newly opened host session handles existing device state."""

    ADOPT = "adopt"
    STOP = "stop"


@dataclass(frozen=True, slots=True)
class RecoveryEvidence:
    """Last trustworthy host/firmware evidence retained on recovery errors."""

    identity: DeviceIdentitySnapshot | None
    state: constants.DeviceState | None
    configuration: DAQConfiguration | None
    run_id: int
    last_status: Status | None
    host_counters: HostCounters
    reader_counters: ReaderCounters
    parser_counters: ParserCounters
    observed_stream_gaps: int
    observed_host_queue_losses: int
    observed_stream_anomalies: int
    protocol_telemetry_errors: int
    telemetry_errors: tuple[str, ...]


def _decimal_hardware_serial(value: str | None) -> int | None:
    if value is None or not value.isascii() or not value.isdecimal():
        return None
    parsed = int(value, 10)
    return parsed if parsed <= constants.UINT32_MAX else None


class ThingDAQError(RuntimeError):
    """Base error raised by the synchronous ThingDAQ facade."""


class DAQClosedError(ThingDAQError):
    """An operation was attempted after :meth:`ThingDAQ.close`."""


class CommandTimeoutError(ThingDAQError):
    """A bounded command exchange ended without its correlated response."""

    def __init__(
        self,
        error: RequestTimeoutError,
        evidence: RecoveryEvidence | None = None,
    ) -> None:
        super().__init__(str(error))
        self.command = error.kind
        self.request_id = error.request_id
        self.timeout = error.timeout
        self.evidence = evidence


class DAQShutdownError(ThingDAQError):
    """Bounded STOP or reader/transport shutdown failed during close."""

    def __init__(
        self,
        *,
        stop_error: BaseException | None,
        reader_error: BaseException | None,
        evidence: RecoveryEvidence,
    ) -> None:
        failures = []
        if stop_error is not None:
            failures.append(f"STOP failed: {stop_error}")
        if reader_error is not None:
            failures.append(f"reader shutdown failed: {reader_error}")
        super().__init__("; ".join(failures) or "DAQ shutdown failed")
        self.stop_error = stop_error
        self.reader_error = reader_error
        self.evidence = evidence


class BlockTimeoutError(ThingDAQError):
    """No decoded stream item arrived before the requested deadline."""

    def __init__(self, timeout: float) -> None:
        super().__init__(f"block wait exceeded {timeout:g} seconds")
        self.timeout = timeout


class DeviceCommandError(ThingDAQError):
    """The device returned a typed protocol error for a command."""

    def __init__(
        self,
        command: constants.FrameKind | v2_constants.FrameKind | v3_constants.FrameKind,
        error_code: constants.ErrorCode | v3_constants.ErrorCode,
        request_id: int,
    ) -> None:
        super().__init__(
            f"{command.name} request {request_id} failed with {error_code.name}"
        )
        self.command = command
        self.error_code = error_code
        self.request_id = request_id


class DAQStateError(DeviceCommandError):
    """A public operation is illegal in the current protocol state."""

    def __init__(
        self,
        operation: str,
        state: constants.DeviceState | None,
        allowed: frozenset[constants.DeviceState],
    ) -> None:
        state_name = "UNKNOWN" if state is None else state.name
        legal = ", ".join(item.name for item in sorted(allowed, key=int))
        ThingDAQError.__init__(
            self,
            f"{operation} is not valid in {state_name}; expected {legal}",
        )
        self.command = {
            "configure": constants.FrameKind.CONFIGURE_REQUEST,
            "gpio_clock_diagnostic": (
                constants.FrameKind.GPIO_CLOCK_DIAGNOSTIC_REQUEST
            ),
            "gpio_capture_diagnostic": (
                constants.FrameKind.GPIO_CAPTURE_DIAGNOSTIC_REQUEST
            ),
            "start": constants.FrameKind.START_REQUEST,
            "reset_stats": constants.FrameKind.RESET_STATS_REQUEST,
            "stop": constants.FrameKind.STOP_REQUEST,
        }.get(operation, constants.FrameKind.GET_STATUS_REQUEST)
        self.error_code = constants.ErrorCode.INVALID_STATE
        self.request_id = 0
        self.operation = operation
        self.state = state
        self.allowed = allowed


class DeviceCapabilityError(DeviceCommandError):
    """The requested configuration is absent from the advertised capabilities."""

    def __init__(
        self,
        message: str,
        *,
        command: constants.FrameKind = constants.FrameKind.CONFIGURE_REQUEST,
        error_code: constants.ErrorCode = constants.ErrorCode.UNSUPPORTED_CONFIGURATION,
    ) -> None:
        ThingDAQError.__init__(self, message)
        self.command = command
        self.error_code = error_code
        self.request_id = 0


class MultipleDevicesFoundError(ThingDAQError):
    """Automatic open found more than one DAQ and needs a hardware serial."""


class DeviceIdentityMismatchError(ThingDAQError):
    """INFO does not match the selected target or expected firmware image."""


class DeviceSynchronizationError(ThingDAQError):
    """A bounded open did not produce two stable INFO responses."""


class UnexpectedMessageError(ThingDAQError):
    """A valid decoded message violates the active public-API operation."""


class UnexpectedStreamGapError(ThingDAQError):
    """Strict mode observed a stream gap instead of silently continuing."""

    def __init__(self, gap: StreamGap, block: DataBlock) -> None:
        super().__init__(
            f"unexpected {gap.kind.name} gap before sequence "
            f"{gap.observed_sequence}: {gap.missing_frames} frame(s), "
            f"{gap.missing_items} item(s), origin={gap.origin.value}"
        )
        self.gap = gap
        self.block = block


class UnexpectedHostQueueLossError(ThingDAQError):
    """Strict mode observed decoded application-queue eviction."""

    def __init__(self, loss: HostQueueLoss) -> None:
        super().__init__(
            f"unexpected host {loss.kind.name} queue loss in run {loss.run_id}: "
            f"{loss.dropped_blocks} block(s), {loss.dropped_items} item(s), "
            f"policy={loss.policy.value}"
        )
        self.loss = loss


class UnexpectedStreamAnomalyError(ThingDAQError):
    """Strict mode observed duplicate, reordered, stale, or bad-time data."""

    def __init__(
        self,
        anomaly: StreamAnomaly,
        block: DataBlock | None = None,
    ) -> None:
        super().__init__(
            f"unexpected {anomaly.kind.name} {anomaly.reason.value} frame "
            f"in run {anomaly.observed_run_id} at sequence "
            f"{anomaly.observed_sequence}"
        )
        self.anomaly = anomaly
        self.block = block


class UnexpectedStreamValidationError(UnexpectedMessageError):
    """Strict validation found corrupt data or a nonzero health counter."""

    def __init__(self, category: str, message: str) -> None:
        super().__init__(f"strict stream validation failed ({category}): {message}")
        self.category = category


class HostBufferFullError(ThingDAQError):
    """The compatibility injection queue has no remaining bounded capacity."""


class ThingDAQ:
    """State-aware synchronous DAQ API over one :class:`BackgroundReader`.

    ``strict=False`` is the production policy: :meth:`blocks` emits typed
    stream gaps, anomalies, and host queue losses while keeping the live stream
    moving. ``strict=True`` raises the corresponding typed exception. Host
    queue eviction never supplies firmware attribution, and firmware flags and
    cumulative counters remain independent evidence on each stream gap.
    """

    def __init__(
        self,
        transport: ByteTransport,
        *,
        strict: bool = False,
        read_size: int = 64 * 1024,
        max_buffered_blocks: int = DEFAULT_MAX_QUEUED_BLOCKS,
        max_buffered_events: int = 32,
        max_pending_requests: int = 32,
        command_timeout: float = 1.0,
        block_timeout: float = 1.0,
        shutdown_timeout: float = 1.0,
        idle_sleep: float = 0.001,
        operation_byte_budget: int | None = None,
        expected_identity: ExpectedDeviceIdentity | None = None,
        reopened_identity: DeviceIdentitySnapshot | None = None,
        _composite_cdc: bool = False,
        _expected_usb_serial: str | None = None,
        session_policy: SessionRecoveryPolicy | str = SessionRecoveryPolicy.ADOPT,
        synthetic_gpio_pattern: SyntheticGPIOPattern | str = (
            SyntheticGPIOPattern.COUNTER
        ),
    ) -> None:
        if not isinstance(strict, bool):
            raise TypeError("strict must be a boolean")
        if operation_byte_budget is not None and (
            not isinstance(operation_byte_budget, int)
            or isinstance(operation_byte_budget, bool)
            or operation_byte_budget < constants.DATA_FRAME_BYTES
        ):
            raise ValueError("operation_byte_budget must hold a complete data frame")
        if expected_identity is not None and not isinstance(
            expected_identity, ExpectedDeviceIdentity
        ):
            raise TypeError("expected_identity must be ExpectedDeviceIdentity")
        if reopened_identity is not None and not isinstance(
            reopened_identity, DeviceIdentitySnapshot
        ):
            raise TypeError("reopened_identity must be DeviceIdentitySnapshot")
        try:
            selected_session_policy = SessionRecoveryPolicy(session_policy)
        except (TypeError, ValueError) as error:
            raise ValueError("session_policy must be 'adopt' or 'stop'") from error
        try:
            selected_gpio_pattern = SyntheticGPIOPattern(synthetic_gpio_pattern)
        except (TypeError, ValueError) as error:
            raise ValueError("unknown synthetic GPIO pattern") from error

        self._v3: V3Session | None = None
        self._transport = transport
        self._composite_cdc = _composite_cdc
        self._vendor = isinstance(transport, UsbBulkTransport)
        self._vendor_configured = False
        self._strict = strict
        self._max_buffered_blocks = max_buffered_blocks
        self._command_timeout = float(command_timeout)
        self._block_timeout = float(block_timeout)
        self._expected_identity = expected_identity
        self._reopened_identity = reopened_identity
        self._expected_usb_serial = (
            transport.device.hardware_serial
            if isinstance(transport, UsbBulkTransport)
            else _expected_usb_serial
        )
        self._session_policy = selected_session_policy
        self._session_policy_applied = False
        self._synthetic_gpio_pattern = selected_gpio_pattern
        self._negotiation = InfoNegotiation(v3_only=self._vendor or self._composite_cdc)
        self._wire_protocol_version = constants.PROTOCOL_VERSION
        self._verified_identity: DeviceIdentitySnapshot | None = None
        self._reader = BackgroundReader(
            transport,
            read_size=read_size,
            max_pending_requests=max_pending_requests,
            max_queued_blocks=max_buffered_blocks,
            max_queued_events=max_buffered_events,
            request_timeout=command_timeout,
            queue_timeout=block_timeout,
            shutdown_timeout=shutdown_timeout,
            idle_sleep=idle_sleep,
            parser=IncrementalCompatibleFrameParser(include_v3=True),
            randomize_request_ids=True,
        )
        self._lock = RLock()
        self.outputs = Outputs(self)
        self._pending_items: deque[StreamItem] = deque()
        self._state: constants.DeviceState | None = None
        self._configuration: DAQConfiguration | None = None
        self._device_info: DeviceInfo | None = None
        self._last_status: Status | None = None
        self._run_id = 0
        self._expected_sequence: dict[constants.FrameKind, int] = {}
        self._expected_ticks: dict[constants.FrameKind, int] = {}
        self._previous_sequence: dict[constants.FrameKind, int] = {}
        self._unanchored_streams: set[constants.FrameKind] = set()
        self._inferred_missing_frames: dict[constants.FrameKind, int] = {}
        self._inferred_missing_items: dict[constants.FrameKind, int] = {}
        self._loss_stats_generation: int | None = None
        self._observed_stream_gaps = 0
        self._observed_host_queue_losses = 0
        self._observed_stream_anomalies = 0
        self._protocol_telemetry_errors = 0
        self._telemetry_error_messages: set[str] = set()
        self._host_loss_baseline = HostCounters()
        self._stream_parser_error_baseline = 0
        self._stream_host_drop_baseline = 0
        self._stream_loss_report_drop_baseline = 0
        self._closed = False
        self._adc_metadata_cache: (
            tuple[DeviceInfo, Status | None, constants.Source, AdcBlockMetadata] | None
        ) = None
        self._reader.start()

    @classmethod
    def open(
        cls,
        device: ByteTransport
        | VendorDevice
        | DiscoveredDevice
        | SerialPortCandidate
        | str
        | None = None,
        *,
        transport: Literal["serial", "composite-cdc", "usb"] | None = None,
        usb_backend: UsbBackend | None = None,
        usb_locator: str | None = None,
        usb_in_transfers: int = DEFAULT_IN_TRANSFERS,
        usb_transfer_bytes: int = DEFAULT_TRANSFER_BYTES,
        hardware_serial: HardwareSerial | None = None,
        discovery_timeout: float = DEFAULT_DISCOVERY_TIMEOUT,
        serial_transport_factory: SerialTransportFactory | None = None,
        serial_open_timeout: float = 1.0,
        serial_read_timeout: float = 0.05,
        serial_write_timeout: float = 0.25,
        serial_flush_timeout: float = 0.5,
        serial_close_timeout: float = 0.5,
        strict: bool = False,
        read_size: int = 64 * 1024,
        max_buffered_blocks: int = DEFAULT_MAX_QUEUED_BLOCKS,
        max_buffered_events: int = 32,
        max_pending_requests: int = 32,
        command_timeout: float = 1.0,
        block_timeout: float = 1.0,
        shutdown_timeout: float = 1.0,
        idle_sleep: float = 0.001,
        operation_byte_budget: int | None = None,
        expected_identity: ExpectedDeviceIdentity | None = None,
        session_policy: SessionRecoveryPolicy | str = SessionRecoveryPolicy.ADOPT,
        synchronization_attempts: int = 4,
        synchronization_retry_delay: float = 0.05,
        synthetic_gpio_pattern: SyntheticGPIOPattern | str = (
            SyntheticGPIOPattern.COUNTER
        ),
    ) -> ThingDAQ:
        """Open a transport, discovered device, port, or selected serial number.

        With no ``device``, discovery is performed once. A lone result opens
        directly; multiple results require ``hardware_serial`` so a transient
        COM or ``/dev`` path is never treated as device identity. Every open
        performs INFO through the same reader used for subsequent operations.
        Select transport="usb" for vendor acquisition or "composite-cdc" for
        read-only status. A VendorDevice returned by discover(transport="usb")
        selects its vendor interface directly. Configure each new USB session
        before START, including after lease loss or disconnect.
        """

        if device is not None and hardware_serial is not None:
            raise ValueError("pass either device or hardware_serial, not both")

        selected: DiscoveredDevice | SerialPortCandidate | str | None = None
        expected_serial: int | str | None = None
        reopened_identity: DeviceIdentitySnapshot | None = None
        if transport is None:
            transport = "usb" if isinstance(device, VendorDevice) else "serial"
        composite_cdc = transport == "composite-cdc"
        connection: ByteTransport
        usb_serial: str | None = None
        if transport not in ("usb", "serial", "composite-cdc"):
            raise ValueError("unknown transport")
        if transport == "usb":
            if (
                device is not None and not isinstance(device, VendorDevice)
            ) or serial_transport_factory:
                raise ValueError(
                    "USB requires a vendor device, hardware serial or USB locator"
                )
            if isinstance(device, VendorDevice):
                if usb_locator is not None:
                    raise ValueError("pass either a vendor device or USB locator")
                hardware_serial, usb_locator = device.hardware_serial, device.locator
                if hardware_serial is None and not usb_locator:
                    raise ValueError("vendor device lacks a stable selector")
            connection = UsbBulkTransport(
                hardware_serial=hardware_serial,
                locator=usb_locator,
                backend=usb_backend,
                in_transfers=usb_in_transfers,
                transfer_bytes=usb_transfer_bytes,
                close_timeout=shutdown_timeout,
            )
        elif (
            usb_backend is not None
            or usb_locator is not None
            or (usb_in_transfers, usb_transfer_bytes)
            != (DEFAULT_IN_TRANSFERS, DEFAULT_TRANSFER_BYTES)
        ):
            raise ValueError("USB options require USB transport selection")
        elif device is None:
            devices = (
                discover_devices(timeout=discovery_timeout, transport="composite-cdc")
                if composite_cdc
                else discover_devices(timeout=discovery_timeout)
            )
            if hardware_serial is not None:
                chosen = select_device(devices, hardware_serial=hardware_serial)
            elif not devices:
                raise DeviceNotFoundError(
                    "no compatible ThingDAQ was discovered; check USB/serial "
                    "permissions and call discover() again"
                )
            elif len(devices) > 1:
                available_serials = ", ".join(
                    str(item.hardware_serial)
                    for item in sorted(
                        devices, key=lambda item: str(item.hardware_serial)
                    )
                )
                raise MultipleDevicesFoundError(
                    "multiple ThingDAQs were discovered; pass "
                    f"hardware_serial=<serial> (available: {available_serials})"
                )
            else:
                chosen = devices[0]
            selected = chosen
            expected_serial = chosen.hardware_serial
            reopened_identity = DeviceIdentitySnapshot.from_info(chosen.info)
        elif isinstance(device, DiscoveredDevice):
            selected = device
            expected_serial = device.hardware_serial
            reopened_identity = DeviceIdentitySnapshot.from_info(device.info)
        elif isinstance(device, SerialPortCandidate):
            selected = device
            expected_serial = _decimal_hardware_serial(device.serial_number)
        elif isinstance(device, str):
            # A raw path may identify the composite read-only CDC function.
            selected = next(
                (
                    p
                    for p in enumerate_candidates(composite_cdc=True)
                    if p.port == device
                ),
                device,
            )
        elif isinstance(device, ByteTransport):
            connection = device
        else:
            raise TypeError(
                "device must be a byte transport, discovered device, candidate, "
                "port path, or None"
            )

        if expected_serial is not None:
            if (
                expected_identity is not None
                and expected_identity.hardware_serial is not None
                and expected_identity.hardware_serial != expected_serial
            ):
                raise DeviceIdentityMismatchError(
                    "selected hardware serial conflicts with expected_identity"
                )
            expected_identity = replace(
                expected_identity or ExpectedDeviceIdentity(),
                hardware_serial=expected_serial,
            )

        if selected is not None:
            if not isinstance(selected, str):
                is_composite = (selected.vid, selected.pid) == (
                    _usb_contract.VID,
                    _usb_contract.PID,
                )
                if composite_cdc and not is_composite:
                    raise ValueError("selected port is not a composite CDC function")
                composite_cdc = is_composite
                usb_serial = selected.serial_number
            port = selected.port if not isinstance(selected, str) else selected
            if serial_transport_factory is None:
                connection = SerialTransport(
                    port,
                    open_timeout=serial_open_timeout,
                    read_timeout=serial_read_timeout,
                    write_timeout=serial_write_timeout,
                    flush_timeout=serial_flush_timeout,
                    close_timeout=serial_close_timeout,
                )
            else:
                connection = serial_transport_factory(port)

        try:
            daq = cls(
                connection,
                strict=strict,
                read_size=read_size,
                max_buffered_blocks=max_buffered_blocks,
                max_buffered_events=max_buffered_events,
                max_pending_requests=max_pending_requests,
                command_timeout=command_timeout,
                block_timeout=block_timeout,
                shutdown_timeout=shutdown_timeout,
                idle_sleep=idle_sleep,
                operation_byte_budget=operation_byte_budget,
                expected_identity=expected_identity,
                reopened_identity=reopened_identity,
                _expected_usb_serial=usb_serial,
                _composite_cdc=composite_cdc,
                session_policy=session_policy,
                synthetic_gpio_pattern=synthetic_gpio_pattern,
            )
        except BaseException:
            try:
                connection.close()
            except Exception:  # noqa: BLE001, S110 - preserve construction failure
                pass
            raise
        try:
            daq.synchronize(
                attempts=synchronization_attempts,
                retry_delay=synchronization_retry_delay,
            )
            return daq
        except BaseException:
            try:
                daq.close(stop=False)
            except Exception:  # noqa: BLE001, S110 - preserve opening failure
                pass
            raise

    @classmethod
    def simulated(
        cls,
        *,
        protocol_version: int = 1,
        experimental_rates: bool = False,
        gpio8_index: bool = False,
        gpio8_rle: bool = False,
        gpio12_rle: bool = False,
        static_bank: bool = False,
        gpio4_packed: bool = False,
        flexio4: bool = False,
        control_only: bool = False,
        read_chunk_size: int | None = None,
        write_chunk_size: int | None = None,
        stream_interval: float | None = None,
        strict: bool = False,
        read_size: int = 64 * 1024,
        max_buffered_blocks: int = DEFAULT_MAX_QUEUED_BLOCKS,
        max_buffered_events: int = 32,
        max_pending_requests: int = 32,
        command_timeout: float = 1.0,
        block_timeout: float = 1.0,
        shutdown_timeout: float = 1.0,
        idle_sleep: float = 0.001,
        expected_identity: ExpectedDeviceIdentity | None = None,
        session_policy: SessionRecoveryPolicy | str = SessionRecoveryPolicy.ADOPT,
        synchronization_attempts: int = 4,
        synchronization_retry_delay: float = 0.05,
        gpio_pattern: SyntheticGPIOPattern | str = SyntheticGPIOPattern.COUNTER,
    ) -> ThingDAQ:
        """Open the historical simulator or explicitly select public v3.

        ``protocol_version=3`` uses advertised board defaults and v3 control
        models. ``protocol_version=2`` selects the v2-only release persona.
        The default persona retains historical v1/v2 behavior; all personas
        use automatic wire-version negotiation through ``open()``.
        """

        if isinstance(protocol_version, bool) or protocol_version not in (1, 2, 3):
            raise ValueError(
                "simulator protocol_version must be 1 (legacy v1/v2), 2 (v2-only), or 3"
            )
        if protocol_version == 3 and (
            control_only
            or expected_identity is not None
            or SyntheticGPIOPattern(gpio_pattern) != SyntheticGPIOPattern.COUNTER
        ):
            raise ValueError(
                "v3 simulator uses its advertised streams, identity and patterns"
            )
        if flexio4 and not gpio4_packed:
            raise ValueError("FlexIO2 requires packed GPIO4")
        if (
            gpio4_packed or gpio8_index or gpio8_rle or gpio12_rle
        ) and not experimental_rates:
            raise ValueError("indexed GPIO8 requires experimental rates")
        if static_bank and protocol_version != 3:
            raise ValueError("static bank requires v3")
        if experimental_rates and protocol_version != 3:
            raise ValueError("experimental rate pages require the v3 simulator")
        transport = InMemoryTransport(
            device=SimulatedV3Device(
                experimental_rates=experimental_rates,
                gpio4_packed=gpio4_packed,
                flexio4=flexio4,
                static_bank=static_bank,
                gpio8_index=gpio8_index,
                gpio8_rle=gpio8_rle,
                gpio12_rle=gpio12_rle,
            )
            if experimental_rates or static_bank
            else SimulatedV3Device()
            if protocol_version == 3
            else SimulatedDevice(
                protocol_version=protocol_version,
                build_id="thingdaq-simulator-v2-release"
                if protocol_version == 2
                else "thingdaq-simulator-v1",
                control_only=control_only,
                gpio_pattern=gpio_pattern,
            ),
            read_chunk_size=read_chunk_size,
            write_chunk_size=write_chunk_size,
            stream_interval=stream_interval,
        )
        return cls.open(
            transport,
            strict=strict,
            read_size=read_size,
            max_buffered_blocks=max_buffered_blocks,
            max_buffered_events=max_buffered_events,
            max_pending_requests=max_pending_requests,
            command_timeout=command_timeout,
            block_timeout=block_timeout,
            shutdown_timeout=shutdown_timeout,
            idle_sleep=idle_sleep,
            expected_identity=expected_identity,
            session_policy=session_policy,
            synchronization_attempts=synchronization_attempts,
            synchronization_retry_delay=synchronization_retry_delay,
            synthetic_gpio_pattern=gpio_pattern,
        )

    @property
    def transport(self) -> ByteTransport:
        return self._transport

    @property
    def reader(self) -> BackgroundReader:
        return self._reader

    @property
    def is_open(self) -> bool:
        return not self._closed and self._transport.is_open and self._reader.is_running

    @property
    def strict(self) -> bool:
        return self._strict

    @property
    def session_policy(self) -> SessionRecoveryPolicy:
        return self._session_policy

    @property
    def state(self) -> constants.DeviceState | v3_constants.DeviceState | None:
        return self._v3.state if self._v3 is not None else self._state

    @property
    def configuration(self) -> DAQConfiguration | V3Settings | None:
        if self._v3 is not None:
            return None if self._v3.applied is None else self._v3.applied.settings
        return self._configuration

    @property
    def device_info(self) -> DeviceInfo | V3Info | None:
        return self._v3.identity if self._v3 is not None else self._device_info

    @property
    def verified_identity(self) -> DeviceIdentitySnapshot | None:
        """Stable identity established by two valid synchronized INFO replies."""

        return self._verified_identity

    @property
    def capabilities(self) -> DeviceCapabilities | V3Capabilities | None:
        if self._v3 is not None:
            return self._v3.capabilities
        info = self._device_info
        return None if info is None else info.capabilities

    @property
    def run_id(self) -> int:
        return self._run_id

    @property
    def reader_counters(self) -> ReaderCounters:
        return self._reader.counters

    @property
    def parser_counters(self) -> ParserCounters:
        return self._reader.parser_counters

    @property
    def host_counters(self) -> HostCounters:
        reader = self._reader.counters
        parser = self._reader.parser_counters
        return HostCounters(
            parser_corruption_events=parser.corruption_events,
            parser_resynchronizations=parser.resynchronizations,
            host_block_queue_drops=reader.host_block_queue_drops,
            host_event_queue_drops=reader.host_event_queue_drops,
            stale_blocks_discarded=reader.stale_blocks_discarded,
            boundary_blocks_discarded=reader.boundary_blocks_discarded,
            late_responses=reader.late_responses,
            request_timeouts=reader.request_timeouts,
            protocol_failures=reader.protocol_failures,
            disconnects=reader.disconnects,
            adc_block_queue_drops=reader.adc_block_queue_drops,
            gpio_block_queue_drops=reader.gpio_block_queue_drops,
            adc_item_queue_drops=reader.adc_item_queue_drops,
            gpio_item_queue_drops=reader.gpio_item_queue_drops,
            loss_report_queue_drops=reader.loss_report_queue_drops,
        )

    def _host_counters_since_loss_baseline(self) -> HostCounters:
        current = self.host_counters
        baseline = self._host_loss_baseline

        def delta(name: str) -> int:
            value = getattr(current, name)
            previous = getattr(baseline, name)
            if value < previous:
                raise ReaderProtocolError(f"host counter {name} moved backwards")
            return value - previous

        return HostCounters(
            parser_corruption_events=delta("parser_corruption_events"),
            parser_resynchronizations=delta("parser_resynchronizations"),
            host_block_queue_drops=delta("host_block_queue_drops"),
            host_event_queue_drops=delta("host_event_queue_drops"),
            stale_blocks_discarded=delta("stale_blocks_discarded"),
            boundary_blocks_discarded=delta("boundary_blocks_discarded"),
            late_responses=delta("late_responses"),
            request_timeouts=delta("request_timeouts"),
            protocol_failures=delta("protocol_failures"),
            disconnects=delta("disconnects"),
            adc_block_queue_drops=delta("adc_block_queue_drops"),
            gpio_block_queue_drops=delta("gpio_block_queue_drops"),
            adc_item_queue_drops=delta("adc_item_queue_drops"),
            gpio_item_queue_drops=delta("gpio_item_queue_drops"),
            loss_report_queue_drops=delta("loss_report_queue_drops"),
        )

    def _reset_loss_observations(self) -> None:
        self._observed_stream_gaps = 0
        self._observed_host_queue_losses = 0
        self._observed_stream_anomalies = 0
        self._protocol_telemetry_errors = 0
        self._telemetry_error_messages.clear()
        self._host_loss_baseline = self.host_counters
        self._stream_host_drop_baseline = (
            self._host_loss_baseline.host_block_queue_drops
        )
        self._stream_loss_report_drop_baseline = (
            self._host_loss_baseline.loss_report_queue_drops
        )

    def synchronize(
        self,
        *,
        attempts: int = 4,
        retry_delay: float = 0.05,
    ) -> DeviceInfo | V3Info:
        """Discard one valid INFO, then require a stable authoritative INFO.

        Reset/startup noise is handled by the incremental parser. A timeout,
        BOOT-state rejection, or BUSY response may be retried only within the
        explicit attempt count. Two identity-equal successes are required so a
        late response or hot re-enumeration cannot authorize device mutation.
        """

        if not isinstance(attempts, int) or isinstance(attempts, bool) or attempts < 2:
            raise ValueError("synchronization attempts must be an integer at least two")
        if (
            not isinstance(retry_delay, (int, float))
            or isinstance(retry_delay, bool)
            or not isfinite(retry_delay)
            or retry_delay < 0
        ):
            raise ValueError("synchronization retry delay must be nonnegative")

        with self._lock:
            first_identity: DeviceIdentitySnapshot | None = None
            last_retryable: ThingDAQError | None = None
            for attempt in range(attempts):
                try:
                    info, identity = self._probe_info()
                except CommandTimeoutError as error:
                    last_retryable = error
                except DeviceCommandError as error:
                    if error.error_code not in {
                        constants.ErrorCode.BUSY,
                        constants.ErrorCode.INVALID_STATE,
                    }:
                        raise
                    last_retryable = error
                else:
                    if first_identity is None:
                        first_identity = identity
                        last_retryable = None
                    elif identity != first_identity:
                        raise DeviceIdentityMismatchError(
                            "firmware identity changed between synchronization probes"
                        )
                    else:
                        self._verified_identity = identity
                        if isinstance(info, V3Info):
                            assert self._v3 is not None
                            self._v3.get_capabilities()
                            self._v3.get_settings()
                            snapshot = self._v3.status()
                            self._run_id = snapshot.run_id
                            self._state = constants.DeviceState.CONFIGURED
                            if (
                                self._vendor
                                and not self._session_policy_applied
                                and snapshot.state != v3_constants.DeviceState.STOPPED
                            ):
                                raise DeviceSynchronizationError(
                                    "Fresh USB session requires stopped firmware"
                                )
                            if (
                                not self._composite_cdc
                                and snapshot.state != v3_constants.DeviceState.STOPPED
                            ):
                                if self._session_policy is SessionRecoveryPolicy.STOP:
                                    self.stop()
                                elif snapshot.state == v3_constants.DeviceState.RUNNING:
                                    assert self._v3.applied is not None
                                    self._reader.activate_v3_run(
                                        snapshot.run_id, self._v3.applied.settings
                                    )
                                    self._configuration = self._v3_stream_configuration(
                                        self._v3.applied.settings
                                    )
                                    self._initialize_stream_expectations(
                                        self._configuration, epoch_start=False
                                    )
                                    self._reset_loss_observations()
                                    self._state = constants.DeviceState.RUNNING
                            self._session_policy_applied = True
                            return info
                        return self._apply_session_policy(info)

                if attempt + 1 < attempts and retry_delay:
                    sleep(float(retry_delay))

            if last_retryable is not None:
                raise last_retryable
            raise DeviceSynchronizationError(
                f"only one valid INFO response arrived in {attempts} attempts"
            )

    def _apply_session_policy(self, info: DeviceInfo) -> DeviceInfo:
        """Resolve pre-existing CONFIGURED/RUNNING state exactly once."""

        if self._session_policy_applied:
            return info

        if info.device_state is constants.DeviceState.IDLE:
            self._session_policy_applied = True
            return info

        if self._session_policy is SessionRecoveryPolicy.STOP:
            self.stop()
            refreshed, _ = self._read_info()
            self._session_policy_applied = True
            return refreshed

        if info.device_state is constants.DeviceState.RUNNING:
            status = self.status()
            assert isinstance(status, Status)
            if status.device_state is constants.DeviceState.RUNNING:
                configuration = self._configuration
                if configuration is None or self._run_id == 0:
                    raise DeviceSynchronizationError(
                        "RUNNING session probe omitted configuration or run identity"
                    )
                self._reader.activate_run(
                    self._run_id,
                    configuration.data_checksum_algorithm,
                    configuration,
                    protocol_version=self._wire_protocol_version,
                )
                self._initialize_stream_expectations(
                    configuration,
                    epoch_start=False,
                )
                self._loss_stats_generation = status.stats_generation
                self._reset_loss_observations()

        self._session_policy_applied = True
        return info

    def info(self) -> DeviceInfo | V3Info:
        """Return validated identity/capabilities in every post-boot state."""

        with self._lock:
            self._ensure_open()
            if self._v3 is not None:
                value = self._v3.info()
                self._validate_info_identity(value)
                return value
            info, _ = self._read_info()
            return info

    def get_capabilities(
        self, rate_profile: v3_constants.RateProfile | None = None
    ) -> V3Capabilities:
        """Read v3 defaults, clocks, rates, and exact encoding/configuration tuples."""
        with self._lock:
            self._ensure_open()
            if self._v3 is None:
                raise ThingDAQError(
                    "GET_CAPABILITIES requires protocol v3; use info().capabilities on legacy devices"
                )
            if rate_profile is not None:
                return self._v3.get_rate_page(rate_profile)
            return self._v3.get_capabilities()

    def get_gpio_capture(self) -> V3GpioCapture:
        """Read the packed backend and hardware diagnostics without touching ADC status."""
        with self._lock:
            self._ensure_open()
            if self._v3 is None:
                raise ThingDAQError("GET_GPIO_CAPTURE requires v3")
            return self._v3.get_gpio_capture()

    def get_carrier(self) -> V3Carrier | None:
        """Read the boot path and latched fault, or None on unsupported firmware.

        On acquisition channels call once while stopped before reading live.
        Unknown live support raises ThingDAQError without sending a command.
        """
        with self._lock:
            self._ensure_open()
            return self._v3.get_carrier() if self._v3 is not None else None

    def get_settings(self) -> V3AppliedSettings:
        """Read exact v3 applied settings and clocks over the wire."""
        with self._lock:
            self._ensure_open()
            if self._v3 is None:
                raise ThingDAQError(
                    "GET_SETTINGS requires protocol v3; use status() on legacy devices"
                )
            return self._v3.get_settings()

    def _require_acquisition_transport(self) -> None:
        if self._composite_cdc:
            raise DeviceCapabilityError(
                "Composite CDC is read-only. Select transport='usb' for acquisition."
            )

    def configure(
        self,
        configuration: DAQConfiguration | V3Settings | None = None,
        *,
        adc: bool | None = None,
        gpio: bool | None = None,
        source: constants.Source | int | None = None,
        checksum_algorithm: constants.ChecksumAlgorithm | int | None = None,
        adc_pair_rate_hz: int | None = None,
        gpio_sample_rate_hz: int | None = None,
        adc_resolution_bits: int | None = None,
        aux_bank_mode: AuxBankMode | int | None = None,
        rate_profile: RateProfile | v3_constants.RateProfile | int | None = None,
        cpu_profile: v3_constants.CpuProfile | int | None = None,
        gpio_width_bits: int | None = None,
        gpio_policy: v3_constants.GpioPolicy | int | None = None,
        adc_policy: v3_constants.AdcPolicy | int | None = None,
    ) -> DAQConfiguration | V3AppliedSettings:
        """Apply an advertised configuration without starting acquisition.

        V3 omissions use advertised defaults. ``cpu_profile``, ``gpio_policy``
        and ``adc_policy`` select an exact advertised tuple; a clock change
        does not substitute another encoding. CONFIGURE, GET_SETTINGS and INFO
        must agree on settings and active clocks before this returns.

        Protocol v1 has fixed acquisition rates and ADC resolution rather than
        carrying those fields in the eight-byte CONFIGURE body.  The optional
        rate/resolution arguments are therefore exact host requirements: they
        are checked against the synchronized INFO response before CONFIGURE is
        sent.  The returned value is the exact configuration echoed by the
        device, and a response that differs from the request is rejected.
        """

        with self._lock:
            self._require_acquisition_transport()
            self._ensure_open()
            if self._v3 is not None:
                assert self._v3.capabilities is not None
                if configuration is not None and not isinstance(
                    configuration, V3Settings
                ):
                    raise TypeError("v3 configuration must be V3Settings")
                options = (
                    adc,
                    gpio,
                    source,
                    checksum_algorithm,
                    adc_pair_rate_hz,
                    gpio_sample_rate_hz,
                    adc_resolution_bits,
                    aux_bank_mode,
                    rate_profile,
                    cpu_profile,
                    gpio_width_bits,
                    gpio_policy,
                    adc_policy,
                )
                if configuration is not None and any(
                    value is not None for value in options
                ):
                    raise ValueError(
                        "do not combine V3Settings with configuration options"
                    )
                settings = configuration
                if settings is None:
                    try:
                        page = self._v3.selection_page(
                            rate_profile, gpio_sample_rate_hz
                        )
                        settings = page.select_settings(
                            adc=adc,
                            gpio=gpio,
                            source=source,
                            checksum_algorithm=checksum_algorithm,
                            adc_pair_rate_hz=adc_pair_rate_hz,
                            gpio_sample_rate_hz=gpio_sample_rate_hz,
                            adc_resolution_bits=adc_resolution_bits,
                            aux_bank_mode=aux_bank_mode,
                            rate_profile=rate_profile,
                            cpu_profile=cpu_profile,
                            gpio_width_bits=gpio_width_bits,
                            gpio_policy=gpio_policy,
                            adc_policy=adc_policy,
                        )
                    except V3FrameValidationError as error:
                        raise DeviceCapabilityError(str(error)) from error
                self._vendor_configured = False
                applied = self._v3.configure(settings)
                self._vendor_configured = True
                self._state = constants.DeviceState.CONFIGURED
                self._run_id = self._v3.run_id
                return applied
            if isinstance(configuration, V3Settings):
                raise TypeError("V3Settings requires a protocol v3 session")
            if any(
                value is not None
                for value in (cpu_profile, gpio_policy, adc_policy, gpio_width_bits)
            ):
                raise DeviceCapabilityError(
                    "cpu_profile, gpio_policy, and adc_policy selection requires "
                    "protocol v3; legacy firmware uses fixed clocks and RAW samples"
                )
            adc = True if adc is None else adc
            gpio = True if gpio is None else gpio
            checksum_algorithm = (
                constants.DEFAULT_CHECKSUM_ALGORITHM
                if checksum_algorithm is None
                else checksum_algorithm
            )
            self._require_verified_identity()
            self._require_state(
                "configure",
                constants.DeviceState.IDLE,
                constants.DeviceState.CONFIGURED,
            )
            if configuration is None:
                capabilities = (
                    None
                    if self._device_info is None
                    else self._device_info.capabilities
                )
                auxiliary = capabilities.auxiliary if capabilities is not None else None
                if not isinstance(adc, bool) or not isinstance(gpio, bool):
                    raise TypeError("adc and gpio selectors must be booleans")
                if isinstance(source, bool):
                    raise TypeError("source must be HARDWARE, SYNTHETIC, or None")
                if isinstance(checksum_algorithm, bool):
                    raise TypeError("checksum_algorithm must be a checksum enum or ID")
                if isinstance(aux_bank_mode, bool) or isinstance(rate_profile, bool):
                    raise TypeError("aux_bank_mode/rate_profile cannot be booleans")
                selected_mode = (
                    AuxBankMode.DISABLED
                    if aux_bank_mode is None
                    else AuxBankMode(aux_bank_mode)
                )
                if rate_profile is not None:
                    selected_profile = RateProfile(rate_profile)
                elif adc_pair_rate_hz is not None or gpio_sample_rate_hz is not None:
                    matching_profiles = tuple(
                        timing.profile
                        for timing in (
                            RateProfileTiming.from_profile(profile)
                            for profile in RateProfile
                        )
                        if (
                            auxiliary is None
                            or auxiliary.supported_rate_profile_mask
                            & (1 << int(timing.profile))
                        )
                        and (
                            adc_pair_rate_hz is None
                            or timing.adc_pair_rate_hz == adc_pair_rate_hz
                        )
                        and (
                            gpio_sample_rate_hz is None
                            or timing.gpio_sample_rate_hz == gpio_sample_rate_hz
                        )
                    )
                    selected_profile = (
                        RateProfile(matching_profiles[0])
                        if len(matching_profiles) == 1
                        else v2_constants.DEFAULT_RATE_PROFILE
                    )
                else:
                    selected_profile = (
                        auxiliary.selected_rate_profile
                        if auxiliary is not None
                        else v2_constants.DEFAULT_RATE_PROFILE
                    )
                timing = RateProfileTiming.from_profile(selected_profile)
                if rate_profile is not None and (
                    (
                        adc_pair_rate_hz is not None
                        and adc_pair_rate_hz != timing.adc_pair_rate_hz
                    )
                    or (
                        gpio_sample_rate_hz is not None
                        and gpio_sample_rate_hz != timing.gpio_sample_rate_hz
                    )
                ):
                    raise ValueError(
                        "rate requirements disagree with the selected exact profile"
                    )
                stream_mask = constants.StreamMask.NONE
                if adc:
                    stream_mask |= constants.StreamMask.ADC
                if gpio:
                    stream_mask |= constants.StreamMask.GPIO
                requires_v2 = (
                    selected_mode is not AuxBankMode.DISABLED
                    or selected_profile is not v2_constants.DEFAULT_RATE_PROFILE
                )
                if requires_v2:
                    self._read_info(protocol_version=v2_constants.PROTOCOL_VERSION)
                capabilities = (
                    None
                    if self._device_info is None
                    else self._device_info.capabilities
                )
                selected_checksum = constants.ChecksumAlgorithm(checksum_algorithm)
                if source is None:
                    if stream_mask is constants.StreamMask.NONE:
                        source = constants.Source.HARDWARE
                    else:
                        candidates = (
                            constants.Source.HARDWARE,
                            constants.Source.SYNTHETIC,
                        )
                        source = constants.Source.SYNTHETIC
                    if capabilities is not None and stream_mask:
                        for candidate in candidates:
                            candidate_configuration = DAQConfiguration(
                                stream_mask=stream_mask,
                                source=candidate,
                                data_checksum_algorithm=selected_checksum,
                                aux_bank_mode=selected_mode,
                                rate_profile=selected_profile,
                            )
                            if capabilities.supports_configuration(
                                candidate_configuration
                            ):
                                source = candidate
                                break
                configuration = DAQConfiguration(
                    stream_mask=stream_mask,
                    source=constants.Source(source),
                    data_checksum_algorithm=selected_checksum,
                    aux_bank_mode=selected_mode,
                    rate_profile=selected_profile,
                )
            elif not isinstance(configuration, DAQConfiguration):
                raise TypeError("configuration must be DAQConfiguration")
            else:
                if aux_bank_mode is not None and AuxBankMode(aux_bank_mode) is not (
                    configuration.aux_bank_mode
                ):
                    raise ValueError(
                        "aux_bank_mode disagrees with the supplied configuration"
                    )
                if rate_profile is not None and RateProfile(rate_profile) is not (
                    configuration.rate_profile
                ):
                    raise ValueError(
                        "rate_profile disagrees with the supplied configuration"
                    )
                if configuration.uses_protocol_v2:
                    self._read_info(protocol_version=v2_constants.PROTOCOL_VERSION)
            self._validate_configuration_capabilities(
                configuration,
                adc_pair_rate_hz=adc_pair_rate_hz,
                gpio_sample_rate_hz=gpio_sample_rate_hz,
                adc_resolution_bits=adc_resolution_bits,
            )

            selected_version = max(
                self._wire_protocol_version, configuration.protocol_version
            )
            response = self._command(
                constants.FrameKind.CONFIGURE_REQUEST,
                configuration.to_payload(protocol_version=selected_version),
                protocol_version=selected_version,
            )
            if not isinstance(response.value, DAQConfiguration):
                raise UnexpectedMessageError(
                    "CONFIGURE response has no DAQConfiguration value"
                )
            self._state = constants.DeviceState.CONFIGURED
            self._configuration = response.value
            self._wire_protocol_version = selected_version
            self._run_id = response.run_id
            self._last_status = None
            if response.value != configuration:
                raise UnexpectedMessageError(
                    "CONFIGURE applied configuration differs from the request: "
                    f"requested={configuration!r}, applied={response.value!r}"
                )
            return response.value

    def configure_control_only(self) -> DAQConfiguration:
        """Apply the exact zero-stream profile advertised by Phase 03 firmware."""

        result = self.configure(DAQConfiguration.control_only())
        assert isinstance(result, DAQConfiguration)
        return result

    @staticmethod
    def _v3_stream_configuration(settings: V3Settings) -> DAQConfiguration:
        """Project selected streams/rates into the existing continuity tracker."""
        return DAQConfiguration(
            constants.StreamMask(settings.stream_mask),
            constants.Source(settings.source),
            aux_bank_mode=AuxBankMode(settings.aux_bank_mode)
            if settings.stream_mask & v3_constants.StreamMask.GPIO
            else AuxBankMode.DISABLED,
            rate_profile=settings.rate_profile,
        )

    def start(self) -> int:
        """Start a configured acquisition and return its nonzero run ID."""

        with self._lock:
            self._require_acquisition_transport()
            self._ensure_open()
            if self._v3 is not None:
                if self._vendor and not self._vendor_configured:
                    raise DeviceCapabilityError(
                        "Configure a fresh run in this USB session before START"
                    )
                baseline = self.host_counters
                parser_baseline = self.parser_counters.corruption_events
                try:
                    self._run_id = self._v3.start()
                finally:
                    if self._v3.state == v3_constants.DeviceState.RUNNING:
                        self._state = constants.DeviceState.RUNNING
                assert self._v3.applied is not None
                settings = self._v3.applied.settings
                # Shared continuity code needs only source, stream mask and timing.
                self._configuration = self._v3_stream_configuration(settings)
                self._pending_items.clear()
                self._initialize_stream_expectations(self._configuration)
                self._reset_loss_observations()
                self._loss_stats_generation = None
                self._host_loss_baseline = baseline
                self._stream_host_drop_baseline = baseline.host_block_queue_drops
                self._stream_loss_report_drop_baseline = (
                    baseline.loss_report_queue_drops
                )
                self._stream_parser_error_baseline = parser_baseline
                return self._run_id
            self._require_verified_identity()
            self._require_state("start", constants.DeviceState.CONFIGURED)
            requested_configuration = self._configuration
            if requested_configuration is None:  # pragma: no cover - state guard
                raise UnexpectedMessageError("START has no requested configuration")
            if requested_configuration.uses_protocol_v2:
                applied_info, _ = self._read_info(
                    protocol_version=v2_constants.PROTOCOL_VERSION
                )
                if applied_info.applied_configuration != requested_configuration:
                    raise UnexpectedMessageError(
                        "INFO applied configuration differs from CONFIGURE before "
                        f"START: configured={requested_configuration!r}, "
                        f"INFO={applied_info.applied_configuration!r}"
                    )
                if not applied_info.capabilities.supports_configuration(
                    requested_configuration
                ):
                    raise DeviceCapabilityError(
                        "INFO no longer advertises the configured auxiliary/rate profile",
                        error_code=constants.ErrorCode.UNSUPPORTED_CONFIGURATION,
                    )
            host_baseline = self.host_counters
            parser_error_baseline = self._reader.parser_counters.corruption_events
            response = self._command(constants.FrameKind.START_REQUEST)
            if not isinstance(response.value, DAQConfiguration):
                raise UnexpectedMessageError(
                    "START response has no DAQConfiguration value"
                )
            if response.run_id == 0:
                raise UnexpectedMessageError("START response has run ID zero")
            self._state = constants.DeviceState.RUNNING
            self._configuration = response.value
            self._run_id = response.run_id
            if response.value != requested_configuration:
                raise UnexpectedMessageError(
                    "START applied configuration differs from CONFIGURE: "
                    f"configured={requested_configuration!r}, "
                    f"applied={response.value!r}"
                )
            self._pending_items.clear()
            self._initialize_stream_expectations(response.value)
            self._host_loss_baseline = host_baseline
            self._stream_host_drop_baseline = host_baseline.host_block_queue_drops
            self._stream_loss_report_drop_baseline = (
                host_baseline.loss_report_queue_drops
            )
            self._stream_parser_error_baseline = parser_error_baseline
            self._observed_stream_gaps = 0
            self._observed_host_queue_losses = 0
            self._observed_stream_anomalies = 0
            self._protocol_telemetry_errors = 0
            self._telemetry_error_messages.clear()
            self._loss_stats_generation = None
            self._last_status = None
            return self._run_id

    def get_runtime_health(self) -> RuntimeHealth:
        """Read boot-lifetime stack usage and watchdog/reset status during acquisition."""
        with self._lock:
            self._require_verified_identity()
            response = self._command(
                v2_constants.FrameKind.GET_RUNTIME_HEALTH_REQUEST,
                protocol_version=v2_constants.PROTOCOL_VERSION,
            )
            if not isinstance(response.value, RuntimeHealth):
                raise UnexpectedMessageError(
                    "runtime health response has no health record"
                )
            return response.value

    def get_temperature(self) -> TemperatureReading:
        """Read calibrated die temperature and sensor status without changing acquisition."""
        with self._lock:
            self._require_verified_identity()
            response = self._command(
                v2_constants.FrameKind.GET_TEMPERATURE_REQUEST,
                protocol_version=v2_constants.PROTOCOL_VERSION,
            )
            if not isinstance(response.value, TemperatureReading):
                raise UnexpectedMessageError(
                    "temperature response has no sensor reading"
                )
            return response.value

    def status(self) -> Status | V3Status:
        """Return current state, active configuration, and firmware counters."""

        with self._lock:
            self._ensure_open()
            if self._v3 is not None:
                snapshot = self._v3.status()
                self._run_id = snapshot.run_id
                self._state = (
                    constants.DeviceState.RUNNING
                    if snapshot.state == v3_constants.DeviceState.RUNNING
                    else constants.DeviceState.CONFIGURED
                )
                return snapshot
            response = self._command(constants.FrameKind.GET_STATUS_REQUEST)
            if not isinstance(response.value, Status):
                raise UnexpectedMessageError("STATUS response has no Status value")
            status = response.value
            self._state = status.device_state
            self._run_id = response.run_id
            if status.device_state is constants.DeviceState.IDLE:
                self._configuration = None
            else:
                configuration = self._configuration
                if configuration is None and self._device_info is not None:
                    configuration = self._device_info.applied_configuration
                if configuration is None:
                    configuration = DAQConfiguration(
                        stream_mask=status.stream_mask,
                        source=status.source,
                        data_checksum_algorithm=status.data_checksum_algorithm,
                        data_frame_bytes=status.data_frame_bytes,
                    )
                status = replace(status, configuration=configuration)
                self._configuration = configuration
            self._last_status = status
            return status

    def reset_stats(self) -> int:
        """Reset firmware counters in IDLE/CONFIGURED and return the generation."""

        with self._lock:
            self._require_acquisition_transport()
            self._require_verified_identity()
            self._require_state(
                "reset_stats",
                constants.DeviceState.IDLE,
                constants.DeviceState.CONFIGURED,
            )
            capabilities = (
                None if self._device_info is None else self._device_info.capabilities
            )
            if capabilities is not None and not capabilities.supports(
                constants.Capability.RESET_STATS
            ):
                raise DeviceCapabilityError(
                    "device does not advertise RESET_STATS",
                    command=constants.FrameKind.RESET_STATS_REQUEST,
                )
            response = self._command(constants.FrameKind.RESET_STATS_REQUEST)
            if (
                not isinstance(response.value, int)
                or isinstance(response.value, bool)
                or response.value == 0
            ):
                raise UnexpectedMessageError(
                    "RESET_STATS response has no nonzero generation"
                )
            self._clear_stream_expectations()
            self._loss_stats_generation = response.value
            self._reset_loss_observations()
            self._last_status = None
            return response.value

    def gpio_clock_diagnostic(
        self,
        *,
        rate_hz: int | None = None,
        event_count: int = constants.GPIO_CLOCK_MAX_EVENT_COUNT,
    ) -> GpioClockDiagnosticResult:
        """Measure the isolated PIT/XBARA/eDMA trigger path while IDLE."""

        if rate_hz is None:
            rate_hz = (
                self._device_info.gpio_sample_rate_hz
                if self._device_info is not None
                else constants.GPIO_CLOCK_PRODUCTION_RATE_HZ
            )
        request = GpioClockDiagnosticRequest(rate_hz=rate_hz, event_count=event_count)
        with self._lock:
            self._require_verified_identity()
            self._require_state("gpio_clock_diagnostic", constants.DeviceState.IDLE)
            capabilities = (
                None if self._device_info is None else self._device_info.capabilities
            )
            if capabilities is not None and not capabilities.supports(
                constants.Capability.GPIO_CLOCK_DIAGNOSTIC
            ):
                raise DeviceCapabilityError(
                    "device does not advertise GPIO clock diagnostics",
                    command=constants.FrameKind.GPIO_CLOCK_DIAGNOSTIC_REQUEST,
                )
            response = self._command(
                constants.FrameKind.GPIO_CLOCK_DIAGNOSTIC_REQUEST,
                request.to_payload(),
            )
            if not isinstance(response.value, GpioClockDiagnosticResult):
                raise UnexpectedMessageError(
                    "GPIO clock diagnostic response has no snapshot value"
                )
            if response.value.request != request:
                raise UnexpectedMessageError(
                    "GPIO clock diagnostic response changed the requested window"
                )
            return response.value

    def gpio_capture_diagnostic(self) -> GpioCaptureDiagnosticResult:
        """Run the build-authorized, safe GPIO capture diagnostic while IDLE."""

        with self._lock:
            self._require_verified_identity()
            self._require_state("gpio_capture_diagnostic", constants.DeviceState.IDLE)
            capabilities = (
                None if self._device_info is None else self._device_info.capabilities
            )
            if capabilities is not None and not capabilities.supports(
                constants.Capability.GPIO_CAPTURE_DIAGNOSTIC
            ):
                raise DeviceCapabilityError(
                    "device does not advertise GPIO capture diagnostics",
                    command=constants.FrameKind.GPIO_CAPTURE_DIAGNOSTIC_REQUEST,
                )
            response = self._command(
                constants.FrameKind.GPIO_CAPTURE_DIAGNOSTIC_REQUEST
            )
            if not isinstance(response.value, GpioCaptureDiagnosticResult):
                raise UnexpectedMessageError(
                    "GPIO capture diagnostic response has no snapshot value"
                )
            return response.value

    def stop(self) -> constants.DeviceState | v3_constants.DeviceState:
        """Stop to legacy IDLE or v3 STOPPED after bounded drain."""

        with self._lock:
            self._require_acquisition_transport()
            self._ensure_open()
            if self._v3 is not None:
                result = self._v3.stop()
                self._state = constants.DeviceState.CONFIGURED
                self._clear_stream_expectations(preserve_inferred=True)
                self._pending_items.clear()
                return result
            self._require_verified_identity()
            self._require_state(
                "stop",
                constants.DeviceState.IDLE,
                constants.DeviceState.CONFIGURED,
                constants.DeviceState.RUNNING,
            )
            response = self._command(constants.FrameKind.STOP_REQUEST)
            if response.value is not constants.DeviceState.IDLE:
                raise UnexpectedMessageError("STOP response did not enter IDLE")
            self._state = constants.DeviceState.IDLE
            self._configuration = None
            assert self._verified_identity is not None
            self._run_id = response.run_id
            self._clear_stream_expectations(preserve_inferred=True)
            self._pending_items.clear()
            self._last_status = None
            return constants.DeviceState.IDLE

    def read_block(self, *, timeout: float | None = None) -> StreamItem:
        """Return one block or, in production mode, its preceding gap event."""

        selected_timeout = self._block_timeout if timeout is None else timeout
        if (
            not isinstance(selected_timeout, (int, float))
            or isinstance(selected_timeout, bool)
            or selected_timeout <= 0
        ):
            raise ValueError("timeout must be positive")
        selected_timeout = float(selected_timeout)

        with self._lock:
            self._require_acquisition_transport()
            self._require_state("read_block", constants.DeviceState.RUNNING)
            if self._reader.active_run_id != self._run_id:
                raise UnexpectedMessageError(
                    "block reads require a RUNNING epoch established by this "
                    "ThingDAQ instance"
                )
            if self._pending_items:
                return self._pending_items.popleft()

        try:
            reader_item = self._reader.get_stream_item(timeout=selected_timeout)
        except QueueWaitTimeoutError as error:
            raise BlockTimeoutError(error.timeout) from error
        except StreamStoppedError as error:
            raise UnexpectedMessageError(
                "the active stream stopped while waiting for a block"
            ) from error
        except (DeviceDisconnectedError, ReaderProtocolError) as error:
            error.evidence = self._recovery_evidence()
            raise

        with self._lock:
            self._ensure_open()
            if isinstance(reader_item, HostQueueLoss):
                return self._process_host_queue_loss(reader_item)
            if isinstance(reader_item, StreamAnomaly):
                return self._process_reader_anomaly(reader_item)
            return self._process_block(reader_item)

    def blocks(
        self,
        count: int | None = None,
        *,
        timeout: float | None = None,
    ) -> Iterator[StreamItem]:
        """Yield blocks plus visible gap events; ``count`` counts only blocks."""

        if count is not None and (
            not isinstance(count, int) or isinstance(count, bool) or count < 0
        ):
            raise ValueError("block count must be a nonnegative integer or None")
        emitted_blocks = 0
        while count is None or emitted_blocks < count:
            with self._lock:
                if self._state is not constants.DeviceState.RUNNING:
                    return
            item = self.read_block(timeout=timeout)
            yield item
            if isinstance(item, (ADCBlock, GPIOBlock)):
                emitted_blocks += 1

    def _v3_counters(self, status: V3Status) -> FirmwareCounters:
        assert self._v3 is not None and self._v3.applied is not None
        # STOP/CONFIGURE preserve the previous run's counters, even if the
        # next configuration selects a different GPIO width.
        width = (
            self._configuration.gpio_layout.item_bytes
            if self._configuration is not None
            else (self._v3.applied.settings.gpio_width_bits + 7) // 8
        )
        return FirmwareCounters(
            stats_generation=status.run_id or 1,
            adc_frames_dropped=status.adc_frames_dropped,
            adc_items_dropped=status.adc_items_dropped,
            adc_payload_bytes_dropped=status.adc_items_dropped * 4,
            gpio_frames_dropped=status.gpio_frames_dropped,
            gpio_items_dropped=status.gpio_items_dropped,
            gpio_payload_bytes_dropped=status.gpio_items_dropped * width,
        )

    def loss_counters(self, *, refresh: bool = True) -> LossCounters:
        """Return loss domains separately, optionally refreshing GET_STATUS."""

        if refresh:
            snapshot = self.status()
            firmware = (
                self._v3_counters(snapshot)
                if isinstance(snapshot, V3Status)
                else snapshot.counters
            )
            firmware_observed = True
        elif self._v3 is not None:
            cached = self._v3.last_status
            firmware = (
                self._v3_counters(cached) if cached is not None else FirmwareCounters()
            )
            firmware_observed = cached is not None
        else:
            status = self._last_status
            firmware = status.counters if status is not None else FirmwareCounters()
            firmware_observed = status is not None
        counter_errors = (
            self._counter_reconciliation_errors(firmware) if firmware_observed else ()
        )
        new_errors = tuple(
            error
            for error in counter_errors
            if error not in self._telemetry_error_messages
        )
        if new_errors:
            self._telemetry_error_messages.update(new_errors)
            self._protocol_telemetry_errors += len(new_errors)
        if self._strict and counter_errors:
            raise UnexpectedStreamValidationError(
                "protocol_telemetry",
                "; ".join(counter_errors),
            )
        return LossCounters(
            firmware=firmware,
            host=self._host_counters_since_loss_baseline(),
            observed_stream_gaps=self._observed_stream_gaps,
            observed_host_queue_losses=self._observed_host_queue_losses,
            observed_stream_anomalies=self._observed_stream_anomalies,
            protocol_telemetry_errors=self._protocol_telemetry_errors,
            telemetry_errors=tuple(sorted(self._telemetry_error_messages)),
        )

    def validate_stream_health(
        self, status: Status | V3Status | None = None
    ) -> Status | V3Status:
        """Strictly reject parser, host-queue, and firmware health failures.

        Passing an already retrieved status avoids another command round trip.
        This check is explicit so production callers may continue to use
        :meth:`loss_counters` for observe-and-report behavior even when the
        facade's block policy is strict.
        """

        with self._lock:
            self._ensure_open()
            snapshot = self.status() if status is None else status
            if isinstance(snapshot, V3Status):
                if self._v3 is None:
                    raise TypeError("V3Status requires a v3 session")
                errors = self._counter_reconciliation_errors(
                    self._v3_counters(snapshot)
                )
                if errors:
                    raise UnexpectedStreamValidationError(
                        "protocol_telemetry", "; ".join(errors)
                    )
                for category, count in (
                    (
                        "parser_errors",
                        self.parser_counters.corruption_events
                        - self._stream_parser_error_baseline,
                    ),
                    (
                        "host_queue_drops",
                        self.reader_counters.host_block_queue_drops
                        - self._stream_host_drop_baseline,
                    ),
                    (
                        "loss_report_queue_drops",
                        self.reader_counters.loss_report_queue_drops
                        - self._stream_loss_report_drop_baseline,
                    ),
                    ("protocol_telemetry", self._protocol_telemetry_errors),
                    (
                        "firmware_drops",
                        snapshot.adc_items_dropped + snapshot.gpio_items_dropped,
                    ),
                ):
                    if count:
                        raise UnexpectedStreamValidationError(
                            category, f"observed {count} {category}"
                        )
                for fault in snapshot_firmware_faults(snapshot).faults:
                    raise UnexpectedStreamValidationError(
                        fault.counter, f"observed {fault.value} {fault.unit}"
                    )
                return snapshot
            if not isinstance(snapshot, Status):
                raise TypeError("status must be a Status snapshot")
            counter_errors = self._counter_reconciliation_errors(snapshot.counters)
            if counter_errors:
                raise UnexpectedStreamValidationError(
                    "protocol_telemetry",
                    "; ".join(counter_errors),
                )
            parser_errors = (
                self._reader.parser_counters.corruption_events
                - self._stream_parser_error_baseline
            )
            if parser_errors:
                raise UnexpectedStreamValidationError(
                    "parser_errors",
                    f"observed {parser_errors} new rejected frame candidate(s)",
                )
            host_drops = (
                self._reader.counters.host_block_queue_drops
                - self._stream_host_drop_baseline
            )
            if host_drops:
                raise UnexpectedStreamValidationError(
                    "host_queue_drops",
                    f"dropped {host_drops} decoded block(s)",
                )
            loss_report_drops = (
                self._reader.counters.loss_report_queue_drops
                - self._stream_loss_report_drop_baseline
            )
            if loss_report_drops:
                raise UnexpectedStreamValidationError(
                    "loss_report_queue_drops",
                    "bounded host loss-report storage discarded "
                    f"{loss_report_drops} report(s)",
                )
            if self._protocol_telemetry_errors:
                raise UnexpectedStreamValidationError(
                    "protocol_telemetry",
                    "observed "
                    f"{self._protocol_telemetry_errors} continuity/evidence "
                    "disagreement(s)",
                )
            if snapshot.adc_items_dropped or snapshot.gpio_items_dropped:
                raise UnexpectedStreamValidationError(
                    "firmware_drops",
                    "firmware reported "
                    f"{snapshot.adc_items_dropped} ADC pair(s) and "
                    f"{snapshot.gpio_items_dropped} GPIO sample(s) dropped",
                )
            if snapshot.has_adc_errors:
                acquisition_errors = ", ".join(
                    f"{name}={value}"
                    for name, value in snapshot.adc_acquisition.nonzero_error_fields
                )
                raise UnexpectedStreamValidationError(
                    "firmware_adc_errors",
                    "firmware reported ADC initialization="
                    f"{int(snapshot.adc_initialization_error_flags)}, trigger="
                    f"{int(snapshot.adc_trigger.error_flags)}, trigger_events="
                    f"{snapshot.adc_trigger.trigger_error_count}"
                    + (f", {acquisition_errors}" if acquisition_errors else ""),
                )
            if snapshot.parser_errors:
                raise UnexpectedStreamValidationError(
                    "firmware_parser_errors",
                    f"firmware reported {snapshot.parser_errors} parser error(s)",
                )
            if snapshot.transport_errors:
                raise UnexpectedStreamValidationError(
                    "firmware_transport_errors",
                    f"firmware reported {snapshot.transport_errors} transport error(s)",
                )
            return snapshot

    def close(self, *, stop: bool = True) -> None:
        """Close idempotently, normally STOPping configured/running firmware.

        ``stop=False`` is intended for one-shot control-plane tools that must
        release the serial handle while deliberately preserving device state.
        Context-manager cleanup retains the safe default and always requests
        STOP before closing.
        """

        if not isinstance(stop, bool):
            raise TypeError("stop must be a boolean")

        with self._lock:
            if self._closed:
                return
            last_status_before_shutdown = self._last_status
            stop_error: BaseException | None = None
            if (
                stop
                and not self._composite_cdc
                and self._reader.is_running
                and self._state
                in {
                    constants.DeviceState.CONFIGURED,
                    constants.DeviceState.RUNNING,
                }
            ):
                try:
                    self.stop()
                except BaseException as error:  # noqa: BLE001 - close regardless
                    stop_error = error
            if self.outputs._owned and self._reader.is_running:
                try:
                    self.outputs.release()
                except BaseException as error:  # noqa: BLE001 - always drop the lease
                    stop_error = stop_error or error
            reader_error: BaseException | None = None
            try:
                self._reader.close()
            except BaseException as error:  # noqa: BLE001 - preserve both failures
                reader_error = error
            finally:
                self._closed = True
                self._pending_items.clear()
                self._clear_stream_expectations()
            if stop_error is not None or reader_error is not None:
                evidence = self._recovery_evidence()
                if (
                    evidence.last_status is None
                    and last_status_before_shutdown is not None
                ):
                    evidence = replace(
                        evidence,
                        last_status=last_status_before_shutdown,
                    )
                if stop_error is not None and not isinstance(stop_error, Exception):
                    raise stop_error
                if reader_error is not None and not isinstance(reader_error, Exception):
                    raise reader_error
                raise DAQShutdownError(
                    stop_error=stop_error,
                    reader_error=reader_error,
                    evidence=evidence,
                )

    def __enter__(self) -> ThingDAQ:  # noqa: PYI034
        self._ensure_open()
        return self

    def __exit__(
        self,
        exception_type: type[BaseException] | None,
        exception: BaseException | None,
        traceback: TracebackType | None,
    ) -> Literal[False]:
        if exception_type is None:
            self.close()
        else:
            try:
                self.close()
            except Exception:  # noqa: BLE001, S110 - preserve block exception
                pass
        return False

    def _command(
        self,
        kind: constants.FrameKind | v2_constants.FrameKind,
        payload: bytes = b"",
        *,
        timeout: float | None = None,
        protocol_version: int | None = None,
    ) -> CommandResponse[ResponseValue]:
        self._ensure_open()
        if self._v3 is not None:
            raise ThingDAQError("this legacy command is unavailable in v3 sessions")
        selected_version = (
            self._wire_protocol_version
            if protocol_version is None
            else protocol_version
        )
        try:
            response = self._reader.request(
                kind,
                payload,
                timeout=self._command_timeout if timeout is None else timeout,
                protocol_version=selected_version,
            )
        except RequestTimeoutError as error:
            raise CommandTimeoutError(error, self._recovery_evidence()) from error
        except ReaderClosedError as error:
            raise DAQClosedError("ThingDAQ is closed") from error
        except (DeviceDisconnectedError, ReaderProtocolError) as error:
            error.evidence = self._recovery_evidence()
            raise
        assert isinstance(response, CommandResponse)
        if not response.ok:
            raise DeviceCommandError(kind, response.error_code, response.request_id)
        expected_kind = (
            v2_constants.REQUEST_RESPONSE_KIND[v2_constants.FrameKind(int(kind))]
            if int(kind) not in constants.REQUEST_RESPONSE_KIND
            else constants.REQUEST_RESPONSE_KIND[constants.FrameKind(int(kind))]
        )
        if response.kind is not expected_kind:
            raise UnexpectedMessageError(
                f"expected {expected_kind.name}, received {response.kind.name}"
            )
        return response

    def _read_info(
        self,
        *,
        protocol_version: int | None = None,
    ) -> tuple[DeviceInfo, DeviceIdentitySnapshot]:
        if self._v3 is not None:
            raise ThingDAQError("this legacy command is unavailable in v3 sessions")
        selected_version = (
            self._wire_protocol_version
            if protocol_version is None
            else protocol_version
        )
        response = self._command(
            constants.FrameKind.INFO_REQUEST, protocol_version=selected_version
        )
        return self._accept_legacy_info(response, selected_version)

    def _probe_info(self) -> tuple[DeviceInfo | V3Info, DeviceIdentitySnapshot]:
        if self._v3 is not None:
            info = self._v3.info()
            return info, self._validate_info_identity(info)
        if self._verified_identity is not None:
            return self._read_info()
        try:
            response = self._negotiation.probe(self._reader, self._command_timeout)
        except RequestTimeoutError as error:
            raise CommandTimeoutError(error, self._recovery_evidence()) from error
        if not response.ok:
            raise DeviceCommandError(
                response.kind, response.error_code, response.request_id
            )
        if isinstance(response.value, V3Info):
            identity = self._validate_info_identity(response.value)
            self._v3 = V3Session(
                self._reader, self._command_timeout, composite_cdc=self._composite_cdc
            )
            self._v3.identity = response.value
            self._wire_protocol_version = 3
            return response.value, identity
        if self._vendor or self._composite_cdc:
            raise DeviceSynchronizationError("Composite USB requires protocol v3 INFO")
        if not isinstance(response, CommandResponse):
            raise UnexpectedMessageError("INFO response has no identity")
        self._wire_protocol_version = self._negotiation.version
        return self._accept_legacy_info(response, self._negotiation.version)

    def _validate_info_identity(
        self, info: DeviceInfo | V3Info
    ) -> DeviceIdentitySnapshot:
        if (
            isinstance(info, V3Info)
            and self._expected_usb_serial is not None
            and info.hardware_serial != self._expected_usb_serial
        ):
            raise DeviceIdentityMismatchError(
                "USB serial metadata differs from v3 INFO"
            )
        try:
            identity = validate_device_identity(info, self._expected_identity)
        except IdentityValidationError as error:
            raise DeviceIdentityMismatchError(str(error)) from error
        if self._reopened_identity is not None and identity != self._reopened_identity:
            raise DeviceIdentityMismatchError(
                "reopened firmware identity differs from the discovery probe"
            )
        if self._verified_identity is not None and identity != self._verified_identity:
            raise DeviceIdentityMismatchError(
                "firmware identity changed during the open session"
            )
        return identity

    def _accept_legacy_info(
        self, response: CommandResponse[ResponseValue], selected_version: int
    ) -> tuple[DeviceInfo, DeviceIdentitySnapshot]:
        if not isinstance(response.value, DeviceInfo):
            raise UnexpectedMessageError("INFO response has no DeviceInfo value")
        info = response.value
        if selected_version == constants.PROTOCOL_VERSION:
            try:
                identity = validate_device_identity(info, self._expected_identity)
            except IdentityValidationError as error:
                raise DeviceIdentityMismatchError(str(error)) from error
        else:
            if info.protocol_version != v2_constants.PROTOCOL_VERSION:
                raise DeviceIdentityMismatchError(
                    "extended INFO did not echo protocol version 2"
                )
            try:
                identity = validate_device_identity(info, self._expected_identity)
            except IdentityValidationError as error:
                raise DeviceIdentityMismatchError(str(error)) from error
            if self._verified_identity is not None:
                identity = replace(
                    identity, protocol_version=self._verified_identity.protocol_version
                )
        if self._reopened_identity is not None and identity != self._reopened_identity:
            raise DeviceIdentityMismatchError(
                "reopened firmware identity differs from the discovery probe"
            )
        if self._verified_identity is not None and identity != self._verified_identity:
            raise DeviceIdentityMismatchError(
                "firmware identity changed during the open session"
            )

        previous_run_id = self._run_id
        self._device_info = info
        self._state = info.device_state
        self._run_id = response.run_id
        if previous_run_id != response.run_id:
            self._clear_stream_expectations()
            self._pending_items.clear()
            self._loss_stats_generation = None
            self._reset_loss_observations()
        if info.device_state is constants.DeviceState.IDLE:
            self._configuration = None
        else:
            self._configuration = info.applied_configuration
        return info, identity

    def _require_verified_identity(self) -> None:
        if self._verified_identity is None:
            self.synchronize()

    def _require_state(
        self,
        operation: str,
        *allowed: constants.DeviceState,
    ) -> None:
        self._ensure_open()
        if self._state is None:
            self.info()
        legal = frozenset(allowed)
        if self._state not in legal:
            raise DAQStateError(operation, self._state, legal)

    def _validate_configuration_capabilities(
        self,
        configuration: DAQConfiguration,
        *,
        adc_pair_rate_hz: int | None,
        gpio_sample_rate_hz: int | None,
        adc_resolution_bits: int | None,
    ) -> None:
        requirements = (
            ("adc_pair_rate_hz", adc_pair_rate_hz),
            ("gpio_sample_rate_hz", gpio_sample_rate_hz),
            ("adc_resolution_bits", adc_resolution_bits),
        )
        for name, value in requirements:
            if value is not None and (
                not isinstance(value, int) or isinstance(value, bool)
            ):
                raise TypeError(f"{name} must be a positive integer or None")
            if value is not None and value <= 0:
                raise ValueError(f"{name} must be a positive integer or None")

        has_adc = bool(configuration.stream_mask & constants.StreamMask.ADC)
        has_gpio = bool(configuration.stream_mask & constants.StreamMask.GPIO)
        if not has_adc and (
            adc_pair_rate_hz is not None or adc_resolution_bits is not None
        ):
            raise ValueError("ADC rate/resolution requirements need an ADC stream")
        if not has_gpio and gpio_sample_rate_hz is not None:
            raise ValueError("GPIO rate requirements need a GPIO stream")
        if (
            configuration.data_checksum_algorithm
            not in HOST_SUPPORTED_CHECKSUM_ALGORITHMS
        ):
            raise DeviceCapabilityError(
                "host has no implementation for requested checksum "
                f"{configuration.data_checksum_algorithm.name}",
                error_code=constants.ErrorCode.UNSUPPORTED_CHECKSUM,
            )
        capabilities = (
            None if self._device_info is None else self._device_info.capabilities
        )
        if capabilities is None:
            raise DeviceSynchronizationError(
                "CONFIGURE capability validation requires a synchronized INFO"
            )
        unsupported_streams = int(configuration.stream_mask) & ~int(
            capabilities.supported_stream_mask
        )
        if unsupported_streams:
            raise DeviceCapabilityError(
                "device does not advertise requested streams "
                f"{configuration.stream_mask!s}; advertised="
                f"{capabilities.supported_stream_mask!s}"
            )
        if not capabilities.supports_source(configuration.source):
            advertised_sources = ",".join(
                source.name
                for source in constants.Source
                if capabilities.supports_source(source)
            )
            raise DeviceCapabilityError(
                f"device does not advertise requested source "
                f"{configuration.source.name}; advertised={advertised_sources}"
            )
        if not capabilities.supports_checksum(configuration.data_checksum_algorithm):
            advertised_checksums = ",".join(
                algorithm.name
                for algorithm in capabilities.supported_checksum_algorithms
            )
            raise DeviceCapabilityError(
                "device does not advertise requested checksum "
                f"{configuration.data_checksum_algorithm.name}; "
                f"advertised={advertised_checksums}",
                error_code=constants.ErrorCode.UNSUPPORTED_CHECKSUM,
            )
        if not capabilities.supports_configuration(configuration):
            raise DeviceCapabilityError(
                "device does not advertise the exact requested source/stream profile "
                f"{configuration.profile.name}; advertised="
                f"{capabilities.supported_configuration_mask!s}",
                error_code=constants.ErrorCode.UNSUPPORTED_CONFIGURATION,
            )
        if (
            adc_pair_rate_hz is not None
            and adc_pair_rate_hz != configuration.adc_pair_rate_hz
        ):
            raise DeviceCapabilityError(
                f"requested ADC pair rate {adc_pair_rate_hz} Hz is unsupported; "
                f"selected profile requires exactly "
                f"{configuration.adc_pair_rate_hz} Hz"
            )
        if (
            gpio_sample_rate_hz is not None
            and gpio_sample_rate_hz != configuration.gpio_sample_rate_hz
        ):
            raise DeviceCapabilityError(
                f"requested GPIO sample rate {gpio_sample_rate_hz} Hz is "
                f"unsupported; selected profile requires exactly "
                f"{configuration.gpio_sample_rate_hz} Hz"
            )
        if (
            adc_resolution_bits is not None
            and adc_resolution_bits != capabilities.adc_resolution_bits
        ):
            raise DeviceCapabilityError(
                f"requested ADC resolution {adc_resolution_bits} bits is "
                f"unsupported; INFO advertises exactly "
                f"{capabilities.adc_resolution_bits} bits"
            )

    def _initialize_stream_expectations(
        self,
        configuration: DAQConfiguration,
        *,
        epoch_start: bool = True,
    ) -> None:
        self._clear_stream_expectations()
        if configuration.stream_mask & constants.StreamMask.ADC:
            kind = constants.FrameKind.ADC_DATA
            self._expected_sequence[kind] = 0
            self._expected_ticks[kind] = 0
            self._inferred_missing_frames[kind] = 0
            self._inferred_missing_items[kind] = 0
            if not epoch_start:
                self._unanchored_streams.add(kind)
        if configuration.stream_mask & constants.StreamMask.GPIO:
            kind = constants.FrameKind.GPIO_DATA
            self._expected_sequence[kind] = 0
            self._expected_ticks[kind] = 0
            self._inferred_missing_frames[kind] = 0
            self._inferred_missing_items[kind] = 0
            if not epoch_start:
                self._unanchored_streams.add(kind)

    def _clear_stream_expectations(self, *, preserve_inferred: bool = False) -> None:
        self._expected_sequence.clear()
        self._expected_ticks.clear()
        self._previous_sequence.clear()
        self._unanchored_streams.clear()
        if not preserve_inferred:
            self._inferred_missing_frames.clear()
            self._inferred_missing_items.clear()

    def _observe_loss_stats_generation(self, observed: int) -> str | None:
        if self._loss_stats_generation is None:
            self._loss_stats_generation = observed
            return None
        if self._loss_stats_generation == observed:
            return None
        return (
            "firmware statistics generation changed within the active run: "
            f"expected {self._loss_stats_generation}, observed {observed}"
        )

    def _process_block(self, block: DataBlock) -> StreamItem:
        kind = (
            constants.FrameKind.ADC_DATA
            if isinstance(block, ADCBlock)
            else constants.FrameKind.GPIO_DATA
        )
        if kind not in self._expected_sequence:
            raise UnexpectedMessageError(
                f"received disabled {kind.name} stream for the active configuration"
            )

        configuration = self._configuration
        if configuration is None:
            raise UnexpectedMessageError(
                f"{kind.name} arrived without an active configuration"
            )
        if block.source is not configuration.source:
            raise UnexpectedMessageError(
                f"{kind.name} source flag disagrees with the active configuration"
            )

        if isinstance(block, ADCBlock) and self._v3 is None:
            info = self._device_info
            if info is None:
                raise UnexpectedMessageError(
                    "ADC_DATA arrived without active configuration/INFO metadata"
                )
            status = self._last_status
            try:
                cached = self._adc_metadata_cache
                if (
                    cached is None
                    or cached[0] is not info
                    or cached[1] is not status
                    or cached[2] is not configuration.source
                ):
                    acquisition: AdcAcquisitionStatus | None = None
                    if (
                        status is not None
                        and status.device_state is constants.DeviceState.RUNNING
                        and status.source is configuration.source
                        and status.stream_mask & constants.StreamMask.ADC
                    ):
                        acquisition = status.adc_acquisition
                    cached = (
                        info,
                        status,
                        configuration.source,
                        info.adc_block_metadata(
                            configuration.source, acquisition=acquisition
                        ),
                    )
                    self._adc_metadata_cache = cached
                block = replace(
                    block,
                    metadata=cached[3],
                    gap=None,
                )
            except (TypeError, ValueError) as error:
                raise UnexpectedMessageError(
                    f"ADC_DATA contradicts advertised ADC metadata: {error}"
                ) from error

        if kind in self._unanchored_streams:
            # An explicit ADOPT attaches in the middle of an existing run.
            # The first complete frame is the new host's continuity anchor;
            # pre-attachment loss remains visible in the preserved STATUS
            # counters instead of being fabricated as a sequence-zero gap.
            self._unanchored_streams.remove(kind)
            self._advance_expectation(kind, block)
            self._validate_clean_block(block)
            return block

        continuity = analyze_stream_continuity(
            block,
            expected_sequence=self._expected_sequence[kind],
            expected_first_sample_ticks=self._expected_ticks[kind],
            active_run_id=self._run_id,
            previous_sequence=self._previous_sequence.get(kind),
        )
        if continuity is None:
            self._advance_expectation(kind, block)
            self._validate_clean_block(block)
            return block

        if isinstance(continuity, StreamAnomaly):
            anomaly = self._finalize_anomaly_evidence(continuity)
            self._observed_stream_anomalies += anomaly.occurrences
            self._protocol_telemetry_errors += anomaly.occurrences
            self._telemetry_error_messages.add(
                f"{anomaly.kind.name} {anomaly.reason.value} at run/sequence "
                f"{anomaly.observed_run_id}/{anomaly.observed_sequence}"
            )
            retain_block = anomaly.reason not in {
                StreamAnomalyReason.DUPLICATE,
                StreamAnomalyReason.REORDERED,
                StreamAnomalyReason.STALE_RUN,
            }
            if retain_block:
                self._advance_expectation(kind, block)
            if self._strict:
                raise UnexpectedStreamAnomalyError(anomaly, block)
            if retain_block:
                self._pending_items.append(block)
            return anomaly

        self._inferred_missing_frames[kind] += continuity.missing_frames
        self._inferred_missing_items[kind] += continuity.missing_items
        gap = self._finalize_gap_evidence(continuity)
        self._advance_expectation(kind, block)
        if isinstance(block, ADCBlock):
            block = replace(block, gap=gap)
        self._observed_stream_gaps += 1
        evidence = gap.firmware_evidence
        if evidence is not None and not evidence.consistent:
            self._protocol_telemetry_errors += 1
            self._telemetry_error_messages.update(evidence.errors)
        if self._strict:
            raise UnexpectedStreamGapError(gap, block)
        self._pending_items.append(block)
        return gap

    def _advance_expectation(
        self,
        kind: constants.FrameKind,
        block: DataBlock,
    ) -> None:
        self._previous_sequence[kind] = block.sequence
        self._expected_sequence[kind] = (block.sequence + 1) & constants.UINT32_MAX
        self._expected_ticks[kind] = block.end_position

    def _validate_clean_block(self, block: DataBlock) -> None:
        if not self._strict:
            return
        parser_errors = (
            self._reader.parser_counters.corruption_events
            - self._stream_parser_error_baseline
        )
        if parser_errors:
            raise UnexpectedStreamValidationError(
                "parser_errors",
                f"observed {parser_errors} new rejected frame candidate(s)",
            )
        if (
            self._configuration is not None
            and self._configuration.source is constants.Source.SYNTHETIC
        ):
            try:
                validate_synthetic_block(
                    block,
                    gpio_pattern=self._synthetic_gpio_pattern,
                )
            except SyntheticPatternError as error:
                raise UnexpectedStreamValidationError(
                    "synthetic_pattern",
                    str(error),
                ) from error

    def _finalize_gap_evidence(self, gap: StreamGap) -> StreamGap:
        evidence = self._firmware_evidence(
            gap.kind,
            gap.source,
            gap.firmware_evidence,
        )
        return replace(gap, firmware_evidence=evidence)

    def _finalize_anomaly_evidence(
        self,
        anomaly: StreamAnomaly,
    ) -> StreamAnomaly:
        evidence = self._firmware_evidence(
            anomaly.kind,
            anomaly.source,
            anomaly.firmware_evidence,
        )
        return replace(anomaly, firmware_evidence=evidence)

    def _firmware_evidence(
        self,
        kind: constants.FrameKind,
        source: constants.Source,
        base: FirmwareLossEvidence | None,
    ) -> FirmwareLossEvidence:
        inferred_frames = self._inferred_missing_frames.get(kind, 0)
        inferred_items = self._inferred_missing_items.get(kind, 0)
        gap_before = False if base is None else base.gap_before
        overrun_before = False if base is None else base.overrun_before
        flags_match = True if base is None else base.flags_match
        errors = [] if base is None else list(base.errors)
        stats_generation: int | None = None
        dropped_frames: int | None = None
        dropped_items: int | None = None
        dropped_bytes: int | None = None
        counters_match: bool | None = None
        try:
            status = self.status()
        except (
            CommandTimeoutError,
            DeviceCommandError,
            UnexpectedMessageError,
        ) as error:
            errors.append(f"firmware loss counters unavailable: {error}")
        else:
            counters = (
                self._v3_counters(status)
                if isinstance(status, V3Status)
                else status.counters
            )
            stats_generation = counters.stats_generation
            generation_error = self._observe_loss_stats_generation(stats_generation)
            if generation_error is not None:
                errors.append(generation_error)
            if kind is constants.FrameKind.ADC_DATA:
                dropped_frames = counters.adc_frames_dropped
                dropped_items = counters.adc_items_dropped
                dropped_bytes = counters.adc_payload_bytes_dropped
                expected_bytes = inferred_items * constants.ADC_BYTES_PER_PAIR
            else:
                dropped_frames = counters.gpio_frames_dropped
                dropped_items = counters.gpio_items_dropped
                dropped_bytes = counters.gpio_payload_bytes_dropped
                gpio_item_bytes = (
                    self._configuration.gpio_layout.item_bytes
                    if self._configuration is not None
                    else 1
                )
                expected_bytes = inferred_items * gpio_item_bytes
            layout = (
                self._configuration.gpio_layout
                if self._configuration is not None
                else None
            )
            items_per_frame = (
                (
                    constants.ADC_PAIRS_PER_FRAME
                    if layout is None
                    else layout.adc_items_per_frame
                )
                if kind is constants.FrameKind.ADC_DATA
                else (
                    constants.GPIO_SAMPLES_PER_FRAME
                    if layout is None
                    else layout.items_per_frame
                )
            )
            bytes_per_item = (
                constants.ADC_BYTES_PER_PAIR
                if kind is constants.FrameKind.ADC_DATA
                else (1 if layout is None else layout.item_bytes)
            )
            counter_units_match = (
                self._v3 is not None
                or dropped_items == dropped_frames * items_per_frame
            ) and dropped_bytes == dropped_items * bytes_per_item
            if (
                dropped_frames == inferred_frames
                and dropped_items == inferred_items
                and dropped_bytes == expected_bytes
                and counter_units_match
            ):
                counters_match = True
            elif (
                dropped_frames >= inferred_frames
                and dropped_items >= inferred_items
                and dropped_bytes >= expected_bytes
                and counter_units_match
            ):
                # STATUS may cover later frames already drained by the reader
                # but not yet consumed by the application. Preserve the
                # ahead-of-consumer evidence without declaring a false error;
                # loss_counters() requires exact equality at reconciliation.
                counters_match = None
            else:
                counters_match = False
                errors.append(
                    f"{kind.name} cumulative loss counters disagree: "
                    f"host inferred frames/items/bytes="
                    f"{inferred_frames}/{inferred_items}/{expected_bytes}, "
                    f"firmware reported {dropped_frames}/{dropped_items}/"
                    f"{dropped_bytes}"
                )

        return FirmwareLossEvidence(
            source=source,
            gap_before=gap_before,
            overrun_before=overrun_before,
            stats_generation=stats_generation,
            cumulative_dropped_frames=dropped_frames,
            cumulative_dropped_items=dropped_items,
            cumulative_dropped_bytes=dropped_bytes,
            expected_cumulative_frames=inferred_frames,
            expected_cumulative_items=inferred_items,
            flags_match=flags_match,
            counters_match=counters_match,
            errors=tuple(errors),
        )

    def _counter_reconciliation_errors(
        self,
        firmware: FirmwareCounters,
    ) -> tuple[str, ...]:
        errors: list[str] = []
        generation_error = self._observe_loss_stats_generation(
            firmware.stats_generation
        )
        if generation_error is not None:
            errors.append(generation_error)
        for kind, inferred_items in self._inferred_missing_items.items():
            inferred_frames = self._inferred_missing_frames[kind]
            if kind is constants.FrameKind.ADC_DATA:
                actual_frames = firmware.adc_frames_dropped
                actual_items = firmware.adc_items_dropped
                actual_bytes = firmware.adc_payload_bytes_dropped
                expected_bytes = inferred_items * constants.ADC_BYTES_PER_PAIR
            else:
                actual_frames = firmware.gpio_frames_dropped
                actual_items = firmware.gpio_items_dropped
                actual_bytes = firmware.gpio_payload_bytes_dropped
                expected_bytes = inferred_items * (
                    self._configuration.gpio_layout.item_bytes
                    if self._configuration is not None
                    else 1
                )
            if (
                actual_frames != inferred_frames
                or actual_items != inferred_items
                or actual_bytes != expected_bytes
            ):
                errors.append(
                    f"{kind.name} cumulative loss counters disagree: host "
                    f"inferred frames/items/bytes={inferred_frames}/"
                    f"{inferred_items}/{expected_bytes}, firmware reported "
                    f"{actual_frames}/{actual_items}/{actual_bytes}"
                )
        return tuple(errors)

    def _process_host_queue_loss(self, loss: HostQueueLoss) -> StreamItem:
        kind = loss.kind
        configuration = self._configuration
        range_valid = (
            configuration is not None
            and kind in self._expected_sequence
            and loss.run_id == self._run_id
            and loss.source is configuration.source
            and loss.contiguous
            and loss.first_sequence == self._expected_sequence[kind]
            and loss.first_position == self._expected_ticks[kind]
        )
        if not range_valid:
            anomaly = StreamAnomaly(
                reason=StreamAnomalyReason.HOST_QUEUE_RANGE_INCONSISTENT,
                kind=kind,
                source=loss.source,
                active_run_id=self._run_id,
                observed_run_id=loss.run_id,
                expected_sequence=self._expected_sequence.get(kind),
                observed_sequence=loss.first_sequence,
                expected_first_sample_ticks=self._expected_ticks.get(kind),
                observed_first_sample_ticks=loss.first_position,
            )
            self._observed_stream_anomalies += 1
            self._protocol_telemetry_errors += 1
            self._telemetry_error_messages.add(
                f"{kind.name} host queue range is inconsistent with the "
                "application continuity baseline"
            )
            self._observed_host_queue_losses += 1
            if kind in self._expected_sequence and loss.run_id == self._run_id:
                self._previous_sequence[kind] = loss.last_sequence
                self._expected_sequence[kind] = (
                    loss.last_sequence + 1
                ) & constants.UINT32_MAX
                self._expected_ticks[kind] = loss.end_position
            if self._strict:
                raise UnexpectedStreamAnomalyError(anomaly)
            self._pending_items.append(loss)
            return anomaly

        self._previous_sequence[kind] = loss.last_sequence
        self._expected_sequence[kind] = (loss.last_sequence + 1) & constants.UINT32_MAX
        self._expected_ticks[kind] = loss.end_position
        self._observed_host_queue_losses += 1
        if self._strict:
            raise UnexpectedHostQueueLossError(loss)
        return loss

    def _process_reader_anomaly(self, anomaly: StreamAnomaly) -> StreamAnomaly:
        self._observed_stream_anomalies += anomaly.occurrences
        self._protocol_telemetry_errors += anomaly.occurrences
        self._telemetry_error_messages.add(
            f"{anomaly.kind.name} {anomaly.reason.value} at run/sequence "
            f"{anomaly.observed_run_id}/{anomaly.observed_sequence}"
        )
        if self._strict:
            raise UnexpectedStreamAnomalyError(anomaly)
        return anomaly

    def _queue_block(self, block: DataBlock) -> None:
        """Compatibility hook for tests that inject an already decoded block."""

        with self._lock:
            if (
                self._state is constants.DeviceState.RUNNING
                and self._run_id != 0
                and block.run_id != self._run_id
            ):
                raise UnexpectedMessageError(
                    f"stale data run {block.run_id}; active run is {self._run_id}"
                )
            if len(self._pending_items) >= self._max_buffered_blocks:
                raise HostBufferFullError("deferred stream-item queue is full")
            self._pending_items.append(block)

    def _ensure_open(self) -> None:
        if self._closed:
            raise DAQClosedError(
                "ThingDAQ is closed; open a new context-managed session"
            )
        if not self._reader.is_running:
            terminal = self._reader.terminal_error
            if terminal is not None:
                terminal.evidence = self._recovery_evidence()
                raise terminal
            raise DAQClosedError(
                "ThingDAQ reader is not running; close this session and reopen"
            )
        if not self._transport.is_open:
            if isinstance(self._transport, UsbBulkTransport):
                # The event worker may fail just before the reader observes it.
                self._transport.check_open()
            raise DAQClosedError(
                "ThingDAQ transport is closed; rediscover the device and reopen"
            )

    def _recovery_evidence(self) -> RecoveryEvidence:
        return RecoveryEvidence(
            identity=self._verified_identity,
            state=self._state,
            configuration=self._configuration,
            run_id=self._run_id,
            last_status=self._last_status,
            host_counters=self.host_counters,
            reader_counters=self._reader.counters,
            parser_counters=self._reader.parser_counters,
            observed_stream_gaps=self._observed_stream_gaps,
            observed_host_queue_losses=self._observed_host_queue_losses,
            observed_stream_anomalies=self._observed_stream_anomalies,
            protocol_telemetry_errors=self._protocol_telemetry_errors,
            telemetry_errors=tuple(sorted(self._telemetry_error_messages)),
        )


__all__ = [
    "BlockTimeoutError",
    "CommandTimeoutError",
    "DAQClosedError",
    "DAQShutdownError",
    "DAQStateError",
    "DataBlock",
    "DeviceCapabilityError",
    "DeviceCommandError",
    "DeviceIdentityMismatchError",
    "DeviceSynchronizationError",
    "HostBufferFullError",
    "LossReport",
    "MultipleDevicesFoundError",
    "RecoveryEvidence",
    "SessionRecoveryPolicy",
    "StreamItem",
    "ThingDAQ",
    "ThingDAQError",
    "UnexpectedHostQueueLossError",
    "UnexpectedMessageError",
    "UnexpectedStreamAnomalyError",
    "UnexpectedStreamGapError",
    "UnexpectedStreamValidationError",
]
