"""Optional libusb backend for the experimental composite vendor interface."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager, closing, contextmanager
from dataclasses import dataclass
from enum import IntEnum
from importlib import import_module
from struct import Struct
from typing import Protocol, cast

from . import _usb_contract as usb
from . import discovery
from ._generated.protocol_constants import UINT32_MAX
from .transport import TransportDisconnectedError, TransportOpenError


class UsbBindingUnavailable(TransportOpenError):
    """The optional Python binding could not be imported."""


class UsbLibraryUnavailable(TransportOpenError):
    """The binding could not load the native libusb-1.0 runtime."""


class UsbAccessError(TransportOpenError):
    """The OS denied access to the vendor function."""


class UsbBusyError(TransportOpenError):
    """Another client owns the vendor interface or session."""


class _Endpoint(Protocol):
    def getAddress(self) -> int: ...
    def getAttributes(self) -> int: ...
    def getMaxPacketSize(self) -> int: ...


class _Setting(Protocol):
    def getNumber(self) -> int: ...
    def getAlternateSetting(self) -> int: ...
    def getClass(self) -> int: ...
    def getSubClass(self) -> int: ...
    def getProtocol(self) -> int: ...
    def __iter__(self) -> Iterator[_Endpoint]: ...


class _Configuration(Protocol):
    def getConfigurationValue(self) -> int: ...
    def __iter__(self) -> Iterator[Iterable[_Setting]]: ...


class UsbTransfer(Protocol):
    def setBulk(
        self,
        endpoint: int,
        buffer_or_len: bytearray | memoryview,
        callback: Callable[[UsbTransfer], None],
        *,
        timeout: int,
    ) -> None: ...
    def submit(self) -> None: ...
    def cancel(self) -> None: ...
    def getStatus(self) -> int: ...
    def getActualLength(self) -> int: ...
    def close(self) -> None: ...


class UsbHandle(Protocol):
    def getTransfer(self) -> UsbTransfer: ...
    def getSerialNumber(self) -> str | None: ...
    def getConfiguration(self) -> int: ...
    def setConfiguration(self, configuration: int) -> None: ...
    def claimInterface(self, interface: int) -> AbstractContextManager[None]: ...
    def controlRead(
        self,
        request_type: int,
        request: int,
        value: int,
        index: int,
        length: int,
        *,
        timeout: int,
    ) -> bytes | bytearray: ...
    def close(self) -> None: ...


class _Device(Protocol):
    def getVendorID(self) -> int: ...
    def getProductID(self) -> int: ...
    def getBusNumber(self) -> int: ...
    def getPortNumberList(self) -> list[int]: ...
    def getDeviceSpeed(self) -> int: ...
    def iterConfigurations(self) -> Iterator[_Configuration]: ...
    def open(self) -> UsbHandle: ...


class UsbContext(Protocol):
    def handleEventsTimeout(self, tv: float) -> None: ...
    def getDeviceIterator(self) -> Iterator[_Device]: ...


class UsbBackend(Protocol):
    """Subset of the usb1 module needed to own a context and map native errors."""

    USBError: type[Exception]
    USBErrorAccess: type[Exception]
    USBErrorBusy: type[Exception]
    USBErrorNoDevice: type[Exception]
    USBErrorPipe: type[Exception]
    USBErrorTimeout: type[Exception]
    USBErrorNotSupported: type[Exception]
    USBErrorInterrupted: type[Exception]
    USBErrorNotFound: type[Exception]

    def loadLibrary(self) -> bool: ...

    def USBContext(self) -> AbstractContextManager[UsbContext]: ...


def _resolve_backend(backend: UsbBackend | None) -> UsbBackend:
    if backend is not None:
        return backend
    try:
        return cast(UsbBackend, import_module("usb1"))
    except ImportError as exc:
        raise UsbBindingUnavailable(
            "Install the optional Python binding with pip install 'thingdone-daq[usb]'."
        ) from exc


@contextmanager
def usb_context(backend: UsbBackend | None = None) -> Iterator[UsbContext]:
    """Open a private USB context only on request, and close it on every exit."""
    backend = _resolve_backend(backend)
    try:
        backend.loadLibrary()
    except (OSError, AttributeError) as exc:
        raise UsbLibraryUnavailable(
            "Load failed for native libusb-1.0. Install a matching-architecture "
            "libusb-1.0 runtime or a libusb1 wheel that bundles it."
        ) from exc
    try:
        with backend.USBContext() as context:
            yield context
    except backend.USBErrorAccess as exc:
        raise UsbAccessError(
            "Access denied. Check USB device permissions or the Windows WinUSB "
            "binding for vendor interface 2."
        ) from exc
    except backend.USBErrorBusy as exc:
        raise UsbBusyError("Vendor interface is busy. Close its other owner.") from exc
    except backend.USBErrorNoDevice as exc:
        raise TransportDisconnectedError("USB device disconnected. Rescan.") from exc
    except backend.USBError as exc:
        raise TransportOpenError(
            f"USB operation failed ({exc}). Check the device and vendor-interface binding."
        ) from exc


class UsbDescriptorError(TransportOpenError):
    """The selected device does not implement the experiment's USB contract."""


class UsbLeaseLostError(TransportDisconnectedError):
    """The vendor generation can no longer authorize bulk I/O."""


class UsbSessionError(TransportOpenError):
    """The firmware session handshake failed."""


@dataclass(frozen=True, slots=True)
class VendorDevice:
    hardware_serial: str | None
    # Bus and physical hub port path, independent of USB device address.
    locator: str | None
    speed: str | None
    packet_bytes: int
    cdc_ports: tuple[discovery.SerialPortCandidate, ...]


@dataclass(frozen=True, slots=True)
class VendorSession:
    """Claimed resources are valid only inside open_vendor_session's with block."""

    device: VendorDevice
    generation: int
    context: UsbContext
    handle: UsbHandle


def _packet_size(device: _Device) -> tuple[str | None, int]:
    configs = [
        c
        for c in device.iterConfigurations()
        if c.getConfigurationValue() == usb.CONFIGURATION
    ]
    if len(configs) != 1:
        raise UsbDescriptorError("Expected exactly one matching USB configuration.")
    settings = [
        alt
        for interface in configs[0]
        for alt in interface
        if alt.getNumber() == usb.INTERFACE
    ]
    if len(settings) != 1:
        raise UsbDescriptorError("Expected a single alternate setting on interface 2.")
    alt = settings[0]
    if (
        alt.getAlternateSetting() != usb.ALTERNATE
        or (alt.getClass(), alt.getSubClass(), alt.getProtocol()) != usb.CLASS_CODES
    ):
        raise UsbDescriptorError(
            "Incompatible interface 2 alternate setting or class codes."
        )
    endpoints = sorted(
        (ep.getAddress(), ep.getAttributes(), ep.getMaxPacketSize()) for ep in alt
    )
    if len(endpoints) != 2:
        raise UsbDescriptorError("Expected exactly two vendor bulk endpoints.")
    packet = endpoints[0][2]
    if endpoints != [(usb.BULK_OUT, 2, packet), (usb.BULK_IN, 2, packet)]:
        raise UsbDescriptorError(
            "Expected matching bulk OUT 0x05 and bulk IN 0x85 endpoints."
        )
    # libusb_speed enum: UNKNOWN=0, FULL=2, HIGH=3. The descriptor still
    # specifies the current packet size on backends that report UNKNOWN.
    speed = device.getDeviceSpeed()
    if packet not in (usb.FULL_SPEED_PACKET, usb.HIGH_SPEED_PACKET) or (
        speed
        and (speed, packet)
        not in ((2, usb.FULL_SPEED_PACKET), (3, usb.HIGH_SPEED_PACKET))
    ):
        raise UsbDescriptorError(
            "Bulk packet size is incompatible with the negotiated speed."
        )
    return {2: "full", 3: "high"}.get(speed), packet


def _matches(
    context: UsbContext,
    backend: UsbBackend,
    hardware_serial: str | None,
    locator: str | None,
    port_enumerator: discovery.PortEnumerator | None,
) -> Iterator[tuple[VendorDevice, _Device]]:
    ports = discovery.enumerate_candidates(
        port_enumerator=port_enumerator, composite_cdc=True
    )
    for device in context.getDeviceIterator():
        if (device.getVendorID(), device.getProductID()) != (usb.VID, usb.PID):
            continue
        try:
            path = ".".join(map(str, device.getPortNumberList()))
        except backend.USBErrorNotSupported:
            path = ""
        location = f"{device.getBusNumber()}-{path}" if path else None
        if locator is not None and location != locator:
            continue
        with closing(device.open()) as handle:
            serial = handle.getSerialNumber()
            if hardware_serial is not None and serial != hardware_serial:
                continue
            if serial is not None and not (
                serial.isascii()
                and serial.isdecimal()
                and len(serial) <= 10
                and int(serial) <= UINT32_MAX
            ):
                raise UsbDescriptorError(
                    "USB serial is incompatible with the firmware's decimal chip ID."
                )
            if handle.getConfiguration() not in (0, usb.CONFIGURATION):
                raise UsbDescriptorError("A different USB configuration is active.")
        if not location and not serial:
            raise UsbDescriptorError(
                "The device exposes neither a serial nor a physical port path."
            )
        speed, packet = _packet_size(device)
        paired = tuple(p for p in ports if serial and p.serial_number == serial)
        yield VendorDevice(serial, location, speed, packet, paired), device


def discover_vendor_devices(
    *,
    backend: UsbBackend | None = None,
    port_enumerator: discovery.PortEnumerator | None = None,
) -> tuple[VendorDevice, ...]:
    """Inspect vendor descriptors and pair CDC metadata by serial without claiming either."""
    backend = _resolve_backend(backend)
    with usb_context(backend) as context:
        return tuple(
            info for info, _ in _matches(context, backend, None, None, port_enumerator)
        )


class _Request(IntEnum):
    QUERY = 0x30
    OPEN = 0x31
    KEEPALIVE = 0x32
    CLOSE = 0x33
    DIAGNOSTICS = 0x35


_STATUS = Struct("<BBHHH")


def _status(handle: UsbHandle, request: _Request, token: int) -> tuple[int, int]:
    reply = handle.controlRead(
        0xC1, request, token, usb.INTERFACE, _STATUS.size, timeout=500
    )
    if len(reply) != _STATUS.size:
        raise UsbSessionError(f"Short {request.name} status ({len(reply)} bytes).")
    version, state, generation, previous, reserved = _STATUS.unpack(reply)
    if version != usb.SESSION_VERSION:
        raise UsbSessionError(f"Unsupported vendor session version {version}.")
    finalized = generation if state == 0 else generation - 1
    if state not in (0, 1, 2) or reserved or previous != finalized:
        raise UsbSessionError(f"Malformed {request.name} session status.")
    return state, generation


def renew_vendor_session(session: VendorSession) -> None:
    if _status(session.handle, _Request.KEEPALIVE, session.generation) != (
        1,
        session.generation,
    ):
        raise UsbLeaseLostError("KEEPALIVE returned a stale or closed USB session")


# Phase 03 diagnostic v1: header, BulkProgress, RunProgress and bulk I/O cycles.
_DIAGNOSTICS = Struct("<BBHHBBQ7Q2H4B2I7Q4IQ")
_DIAGNOSTIC_FIELDS = [
    "version",
    "state",
    "generation",
    "previous_generation",
    "previous_reason",
    "run_valid",
    "usb_irq_cycles",
    "accepted_bytes",
    "completed_bytes",
    "unconfirmed_bytes",
    "accepted_transfers",
    "completed_transfers",
    "short_writes",
    "busy_observations",
    "pending_bytes",
    "peak_pending_bytes",
    "pending_transfers",
    "peak_pending_transfers",
    "peak_ready_rx",
    "reserved",
    "run_id",
    "statistics_generation",
    "adc_captured",
    "gpio_captured",
    "adc_queued",
    "gpio_queued",
    "adc_accepted",
    "gpio_accepted",
    "pressure_evictions",
    "adc_dma_peak",
    "gpio_dma_peak",
    "packet_owned_peak",
    "pool_exhaustions",
    "bulk_io_cycles",
]


def read_vendor_diagnostics(session: VendorSession) -> dict[str, int]:
    data = session.handle.controlRead(
        0xC1, _Request.DIAGNOSTICS, 1, usb.INTERFACE, _DIAGNOSTICS.size, timeout=500
    )
    return decode_vendor_diagnostics(bytes(data), session.generation)


def decode_vendor_diagnostics(data: bytes, generation: int) -> dict[str, int]:
    """Decode a retained EP0 reply and verify its owning session generation."""
    if len(data) != _DIAGNOSTICS.size:
        raise UsbSessionError("Short firmware USB diagnostic snapshot")
    snapshot = dict(zip(_DIAGNOSTIC_FIELDS, _DIAGNOSTICS.unpack(data), strict=True))
    if snapshot["version"] != 1 or snapshot["reserved"] or snapshot["run_valid"] > 1:
        raise UsbSessionError("Invalid USB diagnostic snapshot")
    if (
        snapshot["state"] != 1
        or snapshot["generation"] != generation
        or snapshot["previous_generation"] != generation - 1
    ):
        raise UsbLeaseLostError(
            "Firmware diagnostics reported a closed or stale USB session"
        )
    return snapshot


def _open_generation(handle: UsbHandle, backend: UsbBackend) -> int:
    try:
        state, last = _status(handle, _Request.QUERY, 0)
    except backend.USBErrorPipe as exc:
        raise UsbSessionError(
            "Vendor QUERY stalled. Check the composite firmware version and readiness."
        ) from exc
    if state:
        raise UsbBusyError(f"Vendor session {last} is open or closing.")
    if last == 0xFFFF:
        raise UsbSessionError("Session generations exhausted. Power-cycle the device.")
    generation = last + 1
    try:
        opened = _status(handle, _Request.OPEN, generation)
    except backend.USBErrorPipe as exc:
        raise UsbBusyError(
            "Firmware rejected the compare-and-open session request."
        ) from exc
    except backend.USBErrorTimeout as exc:
        # OPEN may have reached the device. Never adopt or close an
        # unconfirmed owner. Its bounded firmware lease can expire.
        state, reported = _status(handle, _Request.QUERY, 0)
        raise UsbSessionError(
            f"OPEN timed out. QUERY reports state {state}, generation {reported}. "
            "Wait for the lease to expire before reopening."
        ) from exc
    if opened != (1, generation):
        raise UsbSessionError("OPEN did not confirm the requested generation.")
    return generation


@contextmanager
def open_vendor_session(
    *,
    hardware_serial: str | int | None = None,
    locator: str | None = None,
    backend: UsbBackend | None = None,
    port_enumerator: discovery.PortEnumerator | None = None,
) -> Iterator[VendorSession]:
    """Select exactly one device and compare-and-open the next generation on interface 2."""
    backend = _resolve_backend(backend)
    serial = str(hardware_serial) if hardware_serial is not None else None
    with usb_context(backend) as context:
        matches = list(_matches(context, backend, serial, locator, port_enumerator))
        if not matches:
            raise discovery.DeviceNotFoundError(
                "No matching composite USB device. Rescan and verify its identity."
            )
        if len(matches) != 1:
            from .client import MultipleDevicesFoundError

            identities = [(info.hardware_serial, info.locator) for info, _ in matches]
            raise MultipleDevicesFoundError(
                f"Multiple USB matches {identities}. Select by serial or locator."
            )
        info, device = matches[0]
        with closing(device.open()) as handle:
            if handle.getSerialNumber() != info.hardware_serial:
                raise UsbDescriptorError("Device serial changed during selection.")
            config = handle.getConfiguration()
            if config == 0:
                handle.setConfiguration(usb.CONFIGURATION)
            elif config != usb.CONFIGURATION:
                raise UsbDescriptorError("A different USB configuration is active.")
            with handle.claimInterface(usb.INTERFACE):
                if handle.getConfiguration() != usb.CONFIGURATION:
                    raise UsbDescriptorError(
                        "Configuration changed during interface claim."
                    )
                generation = _open_generation(handle, backend)
                try:
                    yield VendorSession(info, generation, context, handle)
                finally:
                    try:
                        state, reported = _status(handle, _Request.CLOSE, generation)
                    except backend.USBErrorPipe as exc:
                        raise UsbSessionError(
                            f"Firmware rejected CLOSE for generation {generation}. Check for lease loss."
                        ) from exc
                    if state == 1 or reported != generation:
                        raise UsbSessionError(
                            "CLOSE did not confirm the owned generation."
                        )
