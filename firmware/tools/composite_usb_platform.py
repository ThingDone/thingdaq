#!/usr/bin/env python3
"""Observe host USB binding and exercise both functions of one composite Teensy."""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import re
import struct
import subprocess
import sys
import time
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path

from thingdone_daq import ThingDAQ, V3Info, V3Status, discovery
from thingdone_daq import _usb_contract as usb
from thingdone_daq.client import ThingDAQError
from thingdone_daq.identity import ExpectedDeviceIdentity
from thingdone_daq.reader import ReaderError
from thingdone_daq.transport import (
    SerialPortBusyError,
    TransportDisconnectedError,
    TransportError,
)
from thingdone_daq.usb_bulk import UsbBulkTransport
from thingdone_daq.usb_transport import (
    UsbAccessError,
    UsbBindingUnavailable,
    UsbBusyError,
    UsbLibraryUnavailable,
)

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from firmware.tests.rig_composite_preflight import linux_usb_node
from firmware.tools.dump_usb_descriptors import configuration

CONTRACT = ROOT / "experiments/composite-usb.json"
PNP_SCRIPT = Path(__file__).with_name("composite_usb_pnp.ps1")


class Unavailable(RuntimeError):
    """The host lacks evidence required for this check."""


def windows_pnp(serial, inventory):
    command = [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-File",
        str(PNP_SCRIPT),
        "-Serial",
        serial,
    ]
    if inventory:
        command.append("-Inventory")
    proc = subprocess.run(
        command,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=45,
        check=False,
    )
    if proc.returncode:
        raise Unavailable(
            f"PnP query failed ({proc.returncode}): {proc.stderr.strip()}"
        )
    return json.loads(proc.stdout)


def windows_binding(rows, serial):
    base = rf"USB\VID_{usb.VID:04X}&PID_{usb.PID:04X}"
    parent = base + "\\" + serial
    selected = {}
    for mi, service, infs in (
        ("", "USBCCGP", {"USB.INF", "USBCCGP.INF"}),
        ("&MI_00", "USBSER", {"USBSER.INF"}),
        ("&MI_02", "WINUSB", {"WINUSB.INF"}),
    ):
        instance = base + mi
        matches = [
            d
            for d in rows
            if d["instance_id"].upper().startswith(instance + "\\")
            and (
                d["instance_id"].upper() == parent
                if not mi
                else (d["parent"] or "").upper() == parent
            )
        ]
        if not matches:
            raise Unavailable(f"missing present PnP function {instance} for {serial}")
        if len(matches) != 1:
            raise ValueError(f"ambiguous PnP function {instance}")
        d = matches[0]
        if not all(d.get(k) for k in ("inf", "service", "status", "hardware_ids")):
            raise Unavailable(f"incomplete PnP driver properties for {instance}")
        if (
            (d["service"].upper(), d["status"].upper()) != (service, "OK")
            or d["inf"].upper() not in infs
            or instance not in [str(i).upper() for i in d["hardware_ids"]]
        ):
            raise ValueError(f"unexpected hardware ID, driver or status on {instance}")
        selected[mi] = d
    guid = json.loads(CONTRACT.read_bytes())["usb_descriptors"]["ms_os_20"][
        "device_interface_guid"
    ]
    vendor = selected["&MI_02"]
    if (vendor["matching_id"] or "").upper() != r"USB\MS_COMP_WINUSB" or guid not in [
        str(g).upper() for g in vendor["guids"]
    ]:
        raise ValueError(
            "MI_02 lacks the inbox compatible-ID match or device-interface GUID"
        )
    port = selected["&MI_00"]["port"]
    if not port or not re.fullmatch(r"COM[0-9]+", port, re.IGNORECASE):
        raise ValueError("CDC function has no COM port")
    return port, selected[""]


def linux_binding(data):
    if not data["read_write"]:
        raise Unavailable(data["error"])
    if data["cdc_interface"] != 0 or data["cdc_driver"] != "cdc_acm":
        raise ValueError("CDC tty is not bound to cdc_acm on interface 0")
    raw = bytes.fromhex(data["descriptors_hex"])
    if (
        raw[:2] != b"\x12\x01"
        or int.from_bytes(raw[8:10], "little") != usb.VID
        or int.from_bytes(raw[10:12], "little") != usb.PID
        or raw[17:18] != b"\x01"
    ):
        raise ValueError(
            "sysfs device descriptor identity or configuration count differs"
        )
    config = configuration(raw[18:])
    if config["value"] != usb.CONFIGURATION or [
        i["number"] for i in config["interfaces"]
    ] != [0, 1, usb.INTERFACE]:
        raise ValueError("unexpected sysfs interface map")
    if data["negotiated_mbps"] not in (12, 480):
        raise ValueError("unsupported negotiated speed")


def native_io(row, port, serial, build_id):
    expected = ExpectedDeviceIdentity(hardware_serial=int(serial), build_id=build_id)
    with ThingDAQ.open(
        port, transport="composite-cdc", expected_identity=expected
    ) as cdc:
        link = UsbBulkTransport(hardware_serial=serial)
        with ExitStack() as session:
            vendor = ThingDAQ.open(link, expected_identity=expected)
            session.callback(vendor.close, stop=False)
            for name, client in (("vendor", vendor), ("cdc", cdc)):
                info, status = client.device_info, client.status()
                if (
                    not isinstance(info, V3Info)
                    or info.simulated
                    or info.hardware_serial != serial
                    or info.build_id != build_id
                    or not isinstance(status, V3Status)
                ):
                    raise ValueError(
                        f"{name} did not return the expected physical INFO and STATUS"
                    )
                row[name] = {
                    "hardware_serial": info.hardware_serial,
                    "build_id": info.build_id,
                    "state": status.state.name,
                    "run_id": status.run_id,
                }
            row["bulk"] = asdict(link.transfer_stats)
            if (
                min(row["bulk"]["in_bytes"], row["bulk"]["out_bytes"], link.generation)
                <= 0
            ):
                raise ValueError("missing vendor session or bulk completions")
            row["vendor_interface"] = usb.INTERFACE
            row["packet_bytes"] = link.device.packet_bytes
        row["vendor_claim_released"] = True
        row["cdc_after_release"] = cdc.status().state.name


def qualify(serial, build_id, *, inventory=False):
    system = platform.system()
    row = {
        "kind": "composite-usb-platform",
        "os": system,
        "host": platform.node(),
        "observed_ns": time.time_ns(),
        "serial": serial,
        "build_id": build_id,
        "result": "UNVERIFIED",
    }
    try:
        com = None
        if inventory:
            if system != "Windows":
                raise Unavailable("historical PnP inventory requires Windows")
            row["inventory"] = windows_pnp(serial, True)["known_ids"]
            row["result"] = "INVENTORY"
            return row
        if system == "Windows":
            row["pnp"] = windows_pnp(serial, False)["devices"]
            com, parent = windows_binding(row["pnp"], serial)
            row["arrival_utc"] = parent["arrival_utc"]
            row["first_install_ms"] = parent["first_install_ms"]
            row["last_removal_utc"] = parent["last_removal_utc"]
        elif system != "Linux":
            raise Unavailable("supported hosts are Linux and Windows")
        candidates = discovery.enumerate_candidates(composite_cdc=True)
        if com:
            ports = [p for p in candidates if p.port.upper() == com.upper()]
        else:
            ports = [p for p in candidates if p.serial_number == serial]
        if not ports:
            raise Unavailable("selected board has no visible composite CDC port")
        if len(ports) != 1:
            raise ValueError("ambiguous composite CDC matching the selected board")
        port = ports[0]
        row["cdc_port"] = port.port
        if system == "Linux":
            row["linux_usb"] = linux_usb_node(port, binding=True)
            linux_binding(row["linux_usb"])
        native_io(row, port, serial, build_id)
        if (
            system == "Linux"
            and row["packet_bytes"]
            != {12: usb.FULL_SPEED_PACKET, 480: usb.HIGH_SPEED_PACKET}[
                row["linux_usb"]["negotiated_mbps"]
            ]
        ):
            raise ValueError("vendor packet size differs from sysfs negotiated speed")
        row["result"] = "PASS"
    except (
        Unavailable,
        OSError,
        subprocess.TimeoutExpired,
        discovery.DeviceNotFoundError,
        SerialPortBusyError,
        TransportDisconnectedError,
        UsbBusyError,
        UsbAccessError,
        UsbLibraryUnavailable,
        UsbBindingUnavailable,
    ) as exc:
        row["reason"] = f"{type(exc).__name__}: {exc}"
    except (
        ValueError,
        struct.error,
        TransportError,
        ThingDAQError,
        ReaderError,
    ) as exc:
        row.update(result="FAIL", reason=f"{type(exc).__name__}: {exc}")
    return row


def enumeration(row, previous):
    if not previous or row["result"] != "PASS":
        return "UNVERIFIED"
    if (
        any(
            row[k] != previous.get(k)
            for k in ("kind", "host", "os", "serial", "build_id")
        )
        or previous["observed_ns"] >= row["observed_ns"]
    ):
        raise ValueError(
            "prior record must precede this observation on the same host, board and build"
        )
    if row["os"] == "Windows":
        if (
            previous["result"] == "INVENTORY"
            and previous.get("inventory") == []
            and row.get("first_install_ms")
            and row.get("arrival_utc")
            and not row.get("last_removal_utc")
        ):
            installed_ns = row["first_install_ms"] * 1_000_000
            if previous["observed_ns"] <= installed_ns <= row["observed_ns"]:
                return "first-seen"
        if (
            previous["result"] == "PASS"
            and previous.get("arrival_utc")
            and row.get("arrival_utc")
            and row["arrival_utc"] > previous["arrival_utc"]
        ):
            return "repeat"
    elif previous["result"] == "PASS":
        before, after = previous["linux_usb"], row["linux_usb"]
        if (
            before["boot_id"] == after["boot_id"]
            and before["port_path"] == after["port_path"]
            and before["node"] != after["node"]
        ):
            return "repeat"
    return "UNVERIFIED"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hardware-serial", required=True)
    parser.add_argument("--build-id", required=True)
    source = parser.add_mutually_exclusive_group()
    source.add_argument(
        "--inventory",
        action="store_true",
        help="snapshot historical Windows VID/PID instances before enumeration",
    )
    source.add_argument(
        "--previous",
        type=Path,
        help="earlier inventory or binding JSON for the same target",
    )
    parser.add_argument("--output", type=Path, required=True, help="new evidence file")
    args = parser.parse_args(argv)
    if (
        not re.fullmatch(r"[1-9][0-9]{0,9}", args.hardware_serial)
        or int(args.hardware_serial) > 0xFFFFFFFF
    ):
        parser.error("expected canonical decimal hardware serial")
    previous = None
    if args.previous:
        prior = args.previous.read_bytes()
        previous = json.loads(prior)
    # Reserve the output before opening hardware. Preserve earlier observations.
    with args.output.open("x", encoding="utf-8") as stream:
        row = qualify(args.hardware_serial, args.build_id, inventory=args.inventory)
        if previous is not None:
            row["previous_sha256"] = hashlib.sha256(prior).hexdigest()
        try:
            row["enumeration"] = enumeration(row, previous)
        except (KeyError, TypeError, ValueError) as exc:
            row.update(
                enumeration="UNVERIFIED",
                result="FAIL",
                reason=f"invalid prior record: {exc}",
            )
        json.dump(row, stream, indent=2)
        stream.write("\n")
    print(f"{row['result']} {args.output} {row.get('reason', '')}".rstrip())
    if args.previous and row["result"] == "PASS" and row["enumeration"] == "UNVERIFIED":
        return 2
    return {"PASS": 0, "INVENTORY": 0, "UNVERIFIED": 2, "FAIL": 1}[row["result"]]


if __name__ == "__main__":
    raise SystemExit(main())
