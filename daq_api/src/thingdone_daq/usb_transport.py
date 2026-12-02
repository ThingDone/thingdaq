"""Optional libusb backend for the experimental composite vendor interface."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from importlib import import_module
from typing import Any, Protocol, cast

from .transport import TransportDisconnectedError, TransportOpenError


class UsbBindingUnavailable(TransportOpenError):
    """The optional Python binding could not be imported."""


class UsbLibraryUnavailable(TransportOpenError):
    """The binding could not load the native libusb-1.0 runtime."""


class UsbAccessError(TransportOpenError):
    """The OS denied access to the vendor function."""


class UsbBusyError(TransportOpenError):
    """Another client owns the vendor interface or session."""


class UsbBackend(Protocol):
    """Subset of the usb1 module needed to own a context and map native errors."""

    USBError: type[Exception]
    USBErrorAccess: type[Exception]
    USBErrorBusy: type[Exception]
    USBErrorNoDevice: type[Exception]
    USBErrorPipe: type[Exception]

    def loadLibrary(self) -> bool: ...

    def USBContext(self) -> AbstractContextManager[Any]: ...


@contextmanager
def usb_context(backend: UsbBackend | None = None) -> Iterator[Any]:
    """Open a private USB context only on request, and close it on every exit."""
    if backend is None:
        try:
            backend = cast(UsbBackend, import_module("usb1"))
        except ImportError as exc:
            raise UsbBindingUnavailable(
                "Install the optional Python binding with pip install 'thingdone-daq[usb]'."
            ) from exc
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
