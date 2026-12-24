"""Post-flash worker for the matched composite or Serial rollback image."""

from __future__ import annotations

import json
import os
import platform
import time
from pathlib import Path

from thingdone_daq import _usb_contract as usb
from thingdone_daq import discovery
from thingdone_daq.transport import TransportDisconnectedError, TransportOpenError
from thingdone_daq.usb_transport import (
    UsbAccessError,
    UsbBindingUnavailable,
    UsbBusyError,
    UsbDescriptorError,
    UsbLibraryUnavailable,
    open_vendor_session,
)


def wait_for_board(serial, build_id, composite, deadline):
    """Only open this VID/PID and serial, re-enumerating after each transient failure."""
    reason = "matching USB serial and PID did not appear"
    while True:
        ports = [
            p
            for p in discovery.enumerate_candidates(composite_cdc=composite)
            if p.serial_number == serial
        ]
        if len(ports) > 1:
            raise ValueError("ambiguous CDC ports for the same hardware serial")
        if ports:
            try:
                found = discovery.probe_candidate(ports[0], timeout=1)
            except discovery.DiscoveryProbeError as exc:
                reason = str(exc)
            else:
                info = found.info
                if (
                    info.protocol_version != 3
                    or info.simulated
                    or (str(found.hardware_serial), info.build_id) != (serial, build_id)
                ):
                    raise ValueError(
                        "CDC INFO differs from expected physical board/build"
                    )
                return found
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(reason)
        time.sleep(min(0.5, remaining))


def linux_usb_node(
    port, sys_tty=Path("/sys/class/tty"), dev_bus=Path("/dev/bus/usb"), *, binding=False
):
    """Check the current device node from the verified tty's USB parent, inside the worker."""
    tty = (sys_tty / Path(port.port).name / "device").resolve(strict=True)
    for device in (tty, *tty.parents):
        if not (device / "idVendor").exists():
            continue
        if (
            int((device / "idVendor").read_text(), 16),
            int((device / "idProduct").read_text(), 16),
            (device / "serial").read_text().strip(),
        ) != (port.vid, port.pid, port.serial_number):
            raise ValueError("USB parent identity changed after CDC INFO")
        bus = int((device / "busnum").read_text())
        address = int((device / "devnum").read_text())
        node = dev_bus / f"{bus:03}" / f"{address:03}"
        data = {
            "port_path": device.name,
            "negotiated_mbps": float((device / "speed").read_text()),
            "node": str(node),
        }
        configuration = device / "bConfigurationValue"
        data["configuration_value"] = (
            int(configuration.read_text()) if configuration.is_file() else None
        )
        # USB hubs can be nested. The controller is the parent of the root hub.
        root_hub = next((p for p in device.parents if p.name == f"usb{bus}"), None)
        data["controller"] = root_hub.parent.name if root_hub else None
        try:
            os.close(os.open(node, os.O_RDWR))
        except OSError as exc:
            data.update(read_write=False, error=str(exc))
        else:
            data["read_write"] = True
        if binding:
            interface = next(
                (p for p in (tty, *tty.parents) if (p / "bInterfaceNumber").is_file()),
                None,
            )
            if interface is None:
                raise FileNotFoundError("CDC interface missing in worker sysfs")
            driver = interface / "driver"
            data.update(
                descriptors_hex=(device / "descriptors").read_bytes().hex(),
                cdc_interface=int((interface / "bInterfaceNumber").read_text(), 16),
                cdc_driver=driver.resolve(strict=True).name
                if driver.is_symlink()
                else None,
                boot_id=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            )
        return data
    raise FileNotFoundError("USB parent missing in worker sysfs")


def wait_for_vendor(serial, deadline):
    while True:
        try:
            # The SDK selects this serial, claims only interface 2, and closes
            # the generation before releasing the interface.
            with open_vendor_session(hardware_serial=serial) as session:
                device = session.device
            return device
        except (discovery.DeviceNotFoundError, TransportDisconnectedError):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(0.5, remaining))


def preflight(profile, serial, build_id, wait_seconds):
    composite = profile == "composite"
    system = platform.system()
    row = {
        "kind": "shared-rig-usb-preflight",
        "result": "UNVERIFIED",
        "os": system,
        "os_release": platform.release(),
        "profile": profile,
        "expected_serial": serial,
        "expected_build_id": build_id,
        "vid": usb.VID if composite else discovery.TEENSY_USB_SERIAL_VID,
        "pid": usb.PID if composite else discovery.TEENSY_USB_SERIAL_PID,
    }
    if system not in ("Linux", "Windows"):
        return {**row, "reason": "unsupported worker OS"}
    deadline = time.monotonic() + wait_seconds
    try:
        found = wait_for_board(serial, build_id, composite, deadline)
        row.update(
            cdc_port=found.port,
            hardware_serial=str(found.hardware_serial),
            build_id=found.info.build_id,
        )
        if system == "Linux":
            try:
                row["linux_usb"] = linux_usb_node(found.candidate, binding=composite)
            except OSError as exc:
                if composite:
                    try:
                        row["linux_usb"] = linux_usb_node(found.candidate)
                    except OSError as node_error:
                        row["linux_usb"] = {"error": str(node_error)}
                    row["linux_usb"]["binding_error"] = str(exc)
                else:
                    row["linux_usb"] = {"error": str(exc)}
        if composite:
            device = wait_for_vendor(serial, deadline)
            reported = {"full": 12, "high": 480}.get(device.speed)
            observed = row.get("linux_usb", {}).get("negotiated_mbps")
            row.update(
                libusb="available",
                port_path=device.locator,
                negotiated_mbps=reported if reported is not None else observed,
                packet_bytes=device.packet_bytes,
                vendor_claim_released=True,
            )
            if row.get("linux_usb", {}).get("read_write") is False:
                return {
                    **row,
                    "reason": "worker cannot open the raw USB node read/write",
                }
            if reported and observed and reported != observed:
                raise ValueError("libusb and sysfs report different negotiated speeds")
            if row["negotiated_mbps"] not in (12, 480):
                return {**row, "reason": "supported negotiated USB speed unavailable"}
            if (row["negotiated_mbps"], device.packet_bytes) not in (
                (12, usb.FULL_SPEED_PACKET),
                (480, usb.HIGH_SPEED_PACKET),
            ):
                raise ValueError("vendor packet size differs from observed bus speed")
        return {**row, "result": "PASS"}
    except (UsbDescriptorError, ValueError) as exc:
        return {**row, "result": "FAIL", "reason": str(exc)}
    except (UsbLibraryUnavailable, UsbBindingUnavailable) as exc:
        return {**row, "libusb": type(exc).__name__, "reason": str(exc)}
    except (
        UsbAccessError,
        UsbBusyError,
        discovery.DeviceNotFoundError,
        TransportDisconnectedError,
        TimeoutError,
        OSError,
    ) as exc:
        return {**row, "reason": f"{type(exc).__name__}: {exc}"}
    except TransportOpenError as exc:
        return {**row, "result": "FAIL", "reason": str(exc)}


def main():
    row = preflight(
        os.environ["USB_PROFILE"],
        os.environ["EXPECTED_HARDWARE_SERIAL"],
        os.environ["EXPECTED_BUILD_ID"],
        int(os.environ["ENUMERATION_SECONDS"]),
    )
    row["runner_revision"] = os.environ["PREFLIGHT_REVISION"]
    print("EVIDENCE " + json.dumps(row, sort_keys=True), flush=True)
    return {"PASS": 0, "FAIL": 1, "UNVERIFIED": 2}[row["result"]]
