"""Offline checks for optional native loading and the packaged experiment contract."""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from thingdone_daq import _usb_contract as contract
from thingdone_daq.usb_transport import (
    UsbAccessError,
    UsbBindingUnavailable,
    UsbBusyError,
    UsbLibraryUnavailable,
    usb_context,
)


def test_packaged_contract_matches_experiment():
    source = Path(__file__).resolve().parents[2] / "experiments/composite-usb.json"
    experiment = json.loads(source.read_text())
    usb = experiment["usb_descriptors"]
    assert (contract.VID, contract.PID, contract.CONFIGURATION) == (
        usb["vid"],
        usb["pid"],
        usb["configuration_value"],
    )
    vendor = usb["interfaces"]["vendor_bulk"]
    assert (contract.INTERFACE, contract.ALTERNATE) == (
        vendor["number"],
        vendor["alternate"],
    )
    assert contract.CLASS_CODES == (
        vendor["class"],
        vendor["subclass"],
        vendor["protocol"],
    )
    assert {(item["address"], item["transfer"]) for item in vendor["endpoints"]} == {
        (contract.BULK_IN, "bulk"),
        (contract.BULK_OUT, "bulk"),
    }
    assert usb["max_packet_bytes"]["bulk"] == {
        "full_speed": contract.FULL_SPEED_PACKET,
        "high_speed": contract.HIGH_SPEED_PACKET,
    }
    assert experiment["vendor_session"] == {
        "version": contract.SESSION_VERSION,
        "host_keepalive_ms": contract.KEEPALIVE_MS,
        "lease_ms": contract.LEASE_MS,
    }


def test_missing_python_binding():
    with (
        patch(
            "thingdone_daq.usb_transport.import_module", side_effect=ModuleNotFoundError
        ),
        pytest.raises(UsbBindingUnavailable, match=r"thingdone-daq\[usb\]"),
        usb_context(),
    ):
        pytest.fail("unexpected context")


def test_missing_native_library():
    backend = MagicMock()
    backend.loadLibrary.side_effect = OSError("shared library missing")
    with (
        pytest.raises(UsbLibraryUnavailable, match="native libusb"),
        usb_context(backend),
    ):
        pytest.fail("unexpected context")
    backend.USBContext.assert_not_called()


@pytest.fixture
def backend():
    module = MagicMock()
    module.USBError = type("USBError", (Exception,), {})
    for name in ("Access", "Busy", "NoDevice", "Pipe", "Timeout"):
        setattr(module, "USBError" + name, type(name, (module.USBError,), {}))
    return module


@pytest.mark.parametrize(
    "native,mapped", [("Access", UsbAccessError), ("Busy", UsbBusyError)]
)
def test_context_maps_native_errors_and_releases_resources(backend, native, mapped):
    with pytest.raises(mapped), usb_context(backend):
        raise getattr(backend, "USBError" + native)()
    backend.USBContext.return_value.__exit__.assert_called_once()
