#!/usr/bin/env python3
"""Decode the USB descriptors in an identified firmware ELF to JSON."""

from __future__ import annotations

import argparse
import json
import re
import struct
import sys
from pathlib import Path
from uuid import UUID

if __package__:
    from . import build_firmware as base
else:
    import build_firmware as base


def linked_arrays(elf: Path, objdump: Path) -> dict[str, bytes]:
    """Map object symbols through their own ELF sections (including initialized RAM)."""
    listing = base.run_command([str(objdump), "-h", "-t", str(elf)]).stdout
    sections = {
        name: (int(size, 16), int(vma, 16), int(offset, 16))
        for name, size, vma, offset in re.findall(
            r"^\s*\d+\s+(\S+)\s+(\w+)\s+(\w+)\s+\w+\s+(\w+)\s+2\*\*\d+\n\s+CONTENTS",
            listing,
            flags=re.MULTILINE,
        )
    }
    names = {
        "usb_string_product_name",
        "usb_string_manufacturer_name",
        "usb_string_serial_number",
        "usb_string_serial_number_default",
        "device_descriptor",
        "qualifier_descriptor",
        "usb_config_descriptor_12",
        "usb_config_descriptor_480",
        "thingdaq_bos",
        "thingdaq_ms_os_20",
        "thingdaq_url",
    }
    arrays = {}
    symbols = {}

    with elf.open("rb") as stream:
        for line in listing.splitlines():
            fields = line.split()
            if len(fields) == 6 and fields[5] in (*names, "usb_init_serialnumber"):
                symbols[fields[5]] = fields[0]
            if len(fields) != 6 or fields[2] != "O" or fields[5] not in names:
                continue
            address, _, _, section, length, name = fields
            section_size, start, file_offset = sections[section]
            offset, size = int(address, 16) - start, int(length, 16)
            if name in arrays or size <= 0 or not 0 <= offset <= section_size - size:
                raise ValueError(f"invalid ELF symbol {name}")
            stream.seek(file_offset + offset)
            arrays[name] = stream.read(size)
            if len(arrays[name]) != size:
                raise ValueError(f"truncated ELF symbol {name}")
    if (
        "usb_init_serialnumber" not in symbols
        or "usb_string_serial_number" not in symbols
        or symbols["usb_string_serial_number"]
        != symbols.get("usb_string_serial_number_default")
    ):
        raise ValueError("unexpected USB serial source")
    return arrays


def records(data: bytes):
    pos = 0
    while pos < len(data):
        length = data[pos]
        if length < 2 or pos + length > len(data):
            raise ValueError(f"invalid USB descriptor length {length} at {pos}")
        yield data[pos : pos + length]
        pos += length


def configuration(data: bytes) -> dict:
    header, *children = records(data)
    length, kind, total, count, value, _, _, _ = struct.unpack("<BBH5B", header)
    if (length, kind, total) != (9, 2, len(data)):
        raise ValueError("invalid USB configuration header")
    interfaces = []
    associations = []
    for rec in children:
        if rec[1] == 11:
            first, n, cls, sub, proto, _ = struct.unpack("6B", rec[2:])
            associations.append(
                {
                    "first_interface": first,
                    "interface_count": n,
                    "class": cls,
                    "subclass": sub,
                    "protocol": proto,
                }
            )
        elif rec[1] == 4:
            number, alt, n, cls, sub, proto, _ = struct.unpack("7B", rec[2:])
            interfaces.append(
                {
                    "number": number,
                    "alternate": alt,
                    "endpoint_count": n,
                    "class": cls,
                    "subclass": sub,
                    "protocol": proto,
                    "endpoints": [],
                }
            )
        elif rec[1] == 5:
            address, attributes, packet, interval = struct.unpack("<BBHB", rec[2:])
            if not interfaces:
                raise ValueError("endpoint outside interface")
            interfaces[-1]["endpoints"].append(
                {
                    "address": address,
                    "transfer": ("control", "isochronous", "bulk", "interrupt")[
                        attributes & 3
                    ],
                    "max_packet_bytes": packet,
                    "interval": interval,
                }
            )
    if count != len({i["number"] for i in interfaces}) or any(
        len(i["endpoints"]) != i["endpoint_count"] for i in interfaces
    ):
        raise ValueError("interface or endpoint count mismatch")
    return {
        "total_bytes": total,
        "value": value,
        "associations": associations,
        "interfaces": interfaces,
    }


def bos(data: bytes) -> dict:
    header, *caps = records(data)
    if struct.unpack("<BBHB", header) != (5, 15, len(data), len(caps)):
        raise ValueError("invalid BOS header")
    decoded = []
    for cap in caps:
        if cap[1:4] != bytes((16, 5, 0)):
            raise ValueError("unexpected platform capability header")
        uuid = str(UUID(bytes_le=cap[4:20]))
        fields = {"uuid": uuid}
        if uuid == "3408b638-09a9-47a0-8bfd-a0768815b665":
            version, code, page = struct.unpack("<HBB", cap[20:])
            fields.update(version=version, vendor_code=code, landing_page_index=page)
        elif uuid == "d8dd60df-4589-4cc7-9cd2-659d9e648a9f":
            version, size, code, alt = struct.unpack("<IHBB", cap[20:])
            fields.update(
                windows_version=version,
                descriptor_set_bytes=size,
                vendor_code=code,
                alternate_enumeration=alt,
            )
        decoded.append(fields)
    return {"total_bytes": len(data), "capabilities": decoded}


def os_subset(data: bytes) -> dict:
    """Decode the pinned set's configuration, function and two function features."""
    h, kind, version, total = struct.unpack_from("<HHIH", data)
    config = struct.unpack_from("<HHBBH", data, h)
    f = h + config[0]
    function = struct.unpack_from("<HHBBH", data, f)
    if (
        (h, kind, total) != (10, 0, len(data))
        or config != (8, 1, config[2], 0, total - h)
        or function != (8, 2, function[2], 0, total - f)
    ):
        raise ValueError("invalid MS OS 2.0 subset lengths or types")
    pos = f + function[0]
    size, kind, compatible, sub = struct.unpack_from("<HH8s8s", data, pos)
    if (size, kind) != (20, 3):
        raise ValueError("invalid MS OS compatible ID descriptor")
    pos += size
    size, kind, dtype, name_bytes = struct.unpack_from("<4H", data, pos)
    if (size, kind, dtype) != (total - pos, 4, 7):
        raise ValueError("invalid MS OS registry property")
    pos += 8
    name = data[pos : pos + name_bytes].decode("utf-16-le")
    pos += name_bytes
    (value_bytes,) = struct.unpack_from("<H", data, pos)
    value = data[pos + 2 :].decode("utf-16-le")
    if (
        pos + 2 + value_bytes != total
        or not name.endswith("\0")
        or not value.endswith("\0\0")
    ):
        raise ValueError("invalid MS OS MULTI_SZ property")
    return {
        "total_bytes": total,
        "windows_version": version,
        "configuration": {
            "value": config[2],
            "subset_bytes": config[4],
            "function": {
                "first_interface": function[2],
                "subset_bytes": function[4],
                "compatible_id": compatible.rstrip(b"\0").decode("ascii"),
                "sub_compatible_id": sub.rstrip(b"\0").decode("ascii"),
                "registry_property": {
                    "name": name[:-1],
                    "type": dtype,
                    "values": value[:-2].split("\0"),
                },
            },
        },
    }


def inspect(elf: Path, objdump: Path) -> dict:
    arrays = linked_arrays(elf, objdump)
    (
        length,
        kind,
        usb,
        cls,
        sub,
        proto,
        packet,
        vid,
        pid,
        rev,
        manufacturer,
        product,
        serial,
        count,
    ) = struct.unpack("<BBH4B3H4B", arrays["device_descriptor"])
    if (length, kind) != (18, 1):
        raise ValueError("invalid USB device header")
    qlen, qtype, qusb, qc, qs, qp, qm, qn, reserved = struct.unpack(
        "<BBH6B", arrays["qualifier_descriptor"]
    )
    if (qlen, qtype, reserved) != (10, 6, 0):
        raise ValueError("invalid USB device qualifier")
    if (manufacturer, product, serial) != (1, 2, 3):
        raise ValueError("unexpected USB string indexes")
    strings = {"serial_source": "usb_init_serialnumber"}
    for key in ("manufacturer", "product"):
        data = arrays[f"usb_string_{key}_name"]
        if len(data) < 2 or not 2 < data[0] <= len(data) or data[1] != 3:
            raise ValueError("invalid USB string descriptor")
        strings[key] = data[2 : data[0]].decode("utf-16-le")
    result = {
        "strings": strings,
        "device": {
            "vid": vid,
            "pid": pid,
            "bcd_usb": usb,
            "bcd_device": rev,
            "class": cls,
            "subclass": sub,
            "protocol": proto,
            "ep0_max_packet_bytes": packet,
            "serial_string_index": serial,
            "configuration_count": count,
        },
        "qualifier": {
            "bcd_usb": qusb,
            "class": qc,
            "subclass": qs,
            "protocol": qp,
            "ep0_max_packet_bytes": qm,
            "configuration_count": qn,
        },
        "full_speed": configuration(arrays["usb_config_descriptor_12"]),
        "high_speed": configuration(arrays["usb_config_descriptor_480"]),
    }
    if any(name.startswith("thingdaq_") for name in arrays):
        result["bos"] = bos(arrays["thingdaq_bos"])
        result["ms_os_20"] = os_subset(arrays["thingdaq_ms_os_20"])
        url = arrays["thingdaq_url"]
        if len(url) < 3 or url[:2] != bytes((len(url), 3)) or url[2] not in (0, 1):
            raise ValueError("invalid WebUSB URL descriptor")
        result["landing_url"] = ("http://", "https://")[url[2]] + url[3:].decode()
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "manifest", type=Path, help="build-manifest.json from either profile"
    )
    parser.add_argument(
        "--production",
        action="store_true",
        help="require production Composite identity before packaging",
    )
    args = parser.parse_args()
    try:
        manifest = json.loads(args.manifest.read_text())
        [artifact] = [a for a in manifest["artifacts"] if a["path"].endswith(".elf")]
        elf = args.manifest.parent / artifact["path"]
        if base.sha256(elf) != artifact["sha256"]:
            raise ValueError("ELF SHA-256 differs from build manifest")
        objdump = Path(manifest["compiler"]["path"]).with_name("arm-none-eabi-objdump")
        linked = inspect(elf, objdump)
        if args.production:
            if __package__:
                from . import build_composite_usb as builder
            else:
                import build_composite_usb as builder
            builder.require_production(manifest, linked)
            if (
                manifest["source"]["build_id"].encode("ascii") + b"\0"
                not in elf.read_bytes()
            ):
                raise ValueError("HOLD: Composite build ID missing from ELF")
        print(json.dumps(linked, indent=2, sort_keys=True))
    except (OSError, KeyError, ValueError, struct.error, base.BuildError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
