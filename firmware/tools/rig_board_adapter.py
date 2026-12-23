"""Owned-rig discovery boundary for the frozen experimental SDK.

Installed only in the benchmark worker, never in the public SDK or local CLI.
The SDK still owns fresh libusb contexts, descriptor checks and all handles.
"""

import importlib
import os
from contextlib import closing, contextmanager
from pathlib import Path


def board():
    """Read each time: environment paths become stale after re-enumeration."""
    return importlib.import_module("rig_job").board()


def candidates(*, port_enumerator=None, composite_cdc=False):
    from thingdone_daq import _usb_contract as usb
    from thingdone_daq import discovery

    state = board()
    if not state.get("present") or state.get("flashing"):
        return ()
    port = state.get("serial_port")
    if not port and state["seq"] == 1:
        port = os.environ.get("SERIAL_PORT")
    if not port:
        return ()
    vid, pid = (int(part, 16) for part in state["usb_id"].split(":"))
    expected = (
        (usb.VID, usb.PID)
        if composite_cdc
        else (discovery.TEENSY_USB_SERIAL_VID, discovery.TEENSY_USB_SERIAL_PID)
    )
    if (vid, pid) != expected:
        return ()
    return (
        discovery.SerialPortCandidate(
            port=port,
            vid=vid,
            pid=pid,
            serial_number=state["usb_serial"],
            location=state["location"],
        ),
    )


def matches(context, backend, hardware_serial, locator, port_enumerator):
    """Select the owned node and serial; personality comes from descriptors/INFO."""
    from thingdone_daq import usb_transport as transport

    state = board()
    if not state.get("present") or state.get("flashing"):
        return
    if state["usb_id"].lower() != f"{transport.usb.VID:04x}:{transport.usb.PID:04x}":
        return
    serial = state["usb_serial"]
    if hardware_serial is not None and serial != hardware_serial:
        return
    if locator is not None and state["location"] != locator:
        return
    if not state.get("usb_device"):
        return
    node = Path(state["usb_device"])
    bus, address = int(node.parent.name), int(node.name)
    for device in context.getDeviceIterator():
        if (device.getBusNumber(), device.getDeviceAddress()) != (bus, address):
            continue
        if (device.getVendorID(), device.getProductID()) != (
            transport.usb.VID,
            transport.usb.PID,
        ):
            continue
        with closing(device.open()) as handle:
            if handle.getSerialNumber() != serial:
                raise ValueError("owned USB node serial changed")
            if handle.getConfiguration() not in (0, transport.usb.CONFIGURATION):
                raise transport.UsbDescriptorError(
                    "A different USB configuration is active."
                )
        speed, packet = transport._packet_size(device)
        # Do not return a device or tty from a superseded enumeration.
        ports = candidates(composite_cdc=True)
        current = board()
        if (
            current["seq"] != state["seq"]
            or not current.get("present")
            or current.get("flashing")
        ):
            return
        yield (
            transport.VendorDevice(serial, state["location"], speed, packet, ports),
            device,
        )


@contextmanager
def discovery_scope(serial):
    """Adapt the frozen SDK's two discovery hooks within one owned worker only."""
    from thingdone_daq import discovery, usb_transport

    state = board()
    if state["usb_serial"] != str(serial):
        raise ValueError("not this job's board")
    old_candidates, old_matches = discovery.enumerate_candidates, usb_transport._matches
    discovery.enumerate_candidates, usb_transport._matches = candidates, matches
    try:
        yield
    finally:
        discovery.enumerate_candidates, usb_transport._matches = (
            old_candidates,
            old_matches,
        )


def flash_serial(serial, image_path):
    """Call only after serial ports and USB sessions have been closed.

    rig_job enforces frozen-image membership, four flashes and deadline limits.
    Never retry an uncertain flash: its request may already have been accepted.
    """
    from thingdone_daq import discovery

    helper = importlib.import_module("rig_job")
    if helper.board()["usb_serial"] != str(serial):
        raise ValueError("not this job's board")
    image = Path(image_path)
    if image.is_absolute() or ".." in image.parts or image.suffix != ".hex":
        raise ValueError("flash image must be a job-relative .hex path")
    state = helper.flash(image.as_posix(), timeout=150)["board"]
    if (
        state["usb_serial"] != str(serial)
        or not state.get("present")
        or state["usb_id"].lower()
        != f"{discovery.TEENSY_USB_SERIAL_VID:04x}:{discovery.TEENSY_USB_SERIAL_PID:04x}"
        or not state.get("serial_port")
    ):
        raise ValueError("flash reply does not identify the returned board")
    return state
