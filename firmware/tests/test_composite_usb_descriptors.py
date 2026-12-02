"""Inspect descriptor bytes compiled by the pinned ARM toolchain."""

import json
import os
import shutil
import struct
import subprocess
from pathlib import Path
from uuid import UUID

import pytest

from firmware.tools import build_composite_usb as builder


@pytest.fixture(scope="module")
def core_build(tmp_path_factory):
    data = Path(os.environ.get("ARDUINO_DIRECTORIES_DATA", Path.home() / ".arduino15"))
    installed = data / builder.PLATFORM
    tools = (
        data / "packages/teensy/tools/teensy-compile" / builder.base.COMPILER_VERSION
    )
    gcc = tools / "arm/bin/arm-none-eabi-gcc"
    if not (installed.is_dir() and gcc.is_file()):
        pytest.skip("requires the pinned Teensy core and ARM toolchain")

    root = tmp_path_factory.mktemp("descriptors")
    platform = root / "platform"
    core = Path("cores/teensy4")
    shutil.copytree(installed / core, platform / core)
    for file in ("boards.txt", "platform.txt"):
        shutil.copyfile(installed / file, platform / file)
    builder.patch_platform(platform)

    return root, platform, core, installed, gcc


@pytest.fixture(scope="module")
def descriptors(core_build):
    root, platform, core, installed, gcc = core_build

    def compile_unit(platform_root, personality, filename, source="usb_desc.c"):
        obj = root / filename
        subprocess.run(
            [
                gcc,
                "-c",
                "-O2",
                "-mthumb",
                "-mcpu=cortex-m7",
                "-D__IMXRT1062__",
                "-DARDUINO_TEENSY40",
                "-DF_CPU=600000000",
                "-DLAYOUT_US_ENGLISH",
                f"-D{personality}",
                "-I.",
                source,
                "-o",
                obj,
            ],
            cwd=platform_root / core,
            check=True,
        )
        return obj

    # All Serial descriptor data and its relocations should remain byte-identical.
    upstream = compile_unit(installed, "USB_SERIAL", "original.o")
    serial = compile_unit(platform, "USB_SERIAL", "serial.o")
    assert serial.read_bytes() == upstream.read_bytes()

    upstream_ep0 = compile_unit(installed, "USB_SERIAL", "upstream-usb.o", "usb.c")
    serial_ep0 = compile_unit(platform, "USB_SERIAL", "serial-usb.o", "usb.c")
    assert serial_ep0.read_bytes() == upstream_ep0.read_bytes()

    obj = compile_unit(platform, "USB_THINGDAQ_COMPOSITE", "composite.o")
    symbols = builder.base.parse_nm_symbols(
        subprocess.check_output(
            [gcc.with_name("arm-none-eabi-nm"), "-S", obj], text=True
        )
    )
    assert "microsoft_os_compatible_id_desc" not in symbols
    assert "microsoft_os_string_desc" not in symbols
    progmem = root / "progmem.bin"
    subprocess.run(
        [
            gcc.with_name("arm-none-eabi-objcopy"),
            "-O",
            "binary",
            "-j",
            ".progmem",
            obj,
            progmem,
        ],
        check=True,
    )
    flash = progmem.read_bytes()

    def read(name):
        offset, length, _ = symbols[name]
        return flash[offset : offset + length]

    return read


USB = json.loads(
    (
        builder.base.SKETCH_DIRECTORY.parent / "experiments/composite-usb.json"
    ).read_text()
)["usb_descriptors"]


def test_device_qualifier(descriptors):
    assert struct.unpack("<BBH6B", descriptors("qualifier_descriptor")) == (
        10,
        6,
        USB["bcd_usb"],
        USB["device_class"],
        USB["device_subclass"],
        USB["device_protocol"],
        USB["ep0_max_packet_bytes"],
        1,
        0,
    )


def test_bos_and_landing_page(descriptors):
    bos = descriptors("thingdaq_bos")
    assert struct.unpack_from("<BBHB", bos) == (5, 15, len(bos), 2)
    assert bos[5:9] == bytes((24, 16, 5, 0))
    assert UUID(bytes_le=bos[9:25]) == UUID("3408b638-09a9-47a0-8bfd-a0768815b665")
    web = USB["webusb"]
    assert struct.unpack_from("<HBB", bos, 25) == (
        0x0100,
        web["vendor_code"],
        web["landing_page_index"],
    )
    assert bos[29:33] == bytes((28, 16, 5, 0))
    assert UUID(bytes_le=bos[33:49]) == UUID("d8dd60df-4589-4cc7-9cd2-659d9e648a9f")
    assert struct.unpack("<IHBB", bos[49:]) == (
        0x06030000,
        len(descriptors("thingdaq_ms_os_20")),
        USB["ms_os_20"]["vendor_code"],
        0,
    )
    url = descriptors("thingdaq_url")
    assert url[:3] == bytes((len(url), 3, 0))
    assert "http://" + url[3:].decode("utf-8") == web["landing_url"]


def test_winusb_function_subset(descriptors):
    blob = descriptors("thingdaq_ms_os_20")
    ms = USB["ms_os_20"]
    assert struct.unpack_from("<HHIH", blob) == (10, 0, 0x06030000, len(blob))
    assert struct.unpack_from("<HHBBH", blob, 10) == (
        8,
        1,
        ms["configuration_subset_value"],
        0,
        len(blob) - 10,
    )
    assert struct.unpack_from("<HHBBH", blob, 18) == (
        8,
        2,
        ms["first_interface"],
        0,
        len(blob) - 18,
    )
    assert struct.unpack("<HH8s8s", blob[26:46]) == (
        20,
        3,
        ms["compatible_id"].encode().ljust(8, b"\0"),
        bytes(8),
    )
    prop = blob[46:]
    name = "DeviceInterfaceGUIDs\0".encode("utf-16-le")
    value = (ms["device_interface_guid"] + "\0\0").encode("utf-16-le")
    assert struct.unpack_from("<4H", prop) == (len(prop), 4, 7, len(name))
    assert prop[8:] == name + struct.pack("<H", len(value)) + value


@pytest.mark.parametrize(
    ("suffix", "speed"), [("12", "full_speed"), ("480", "high_speed")]
)
def test_configuration_at_bus_speed(descriptors, suffix, speed):
    config = descriptors(f"usb_config_descriptor_{suffix}")
    assert struct.unpack_from("<BBHBB", config) == (
        9,
        2,
        len(config),
        len(USB["interfaces"]),
        USB["configuration_value"],
    )
    interfaces = {}
    endpoints = {}
    associations = []
    pos = 0
    while pos < len(config):
        length, kind = config[pos : pos + 2]
        assert 2 <= length <= len(config) - pos
        fields = config[pos + 2 : pos + length]
        if kind == 11:
            associations.append(tuple(fields))
        elif kind == 4:
            number, alternate, count, cls, subclass, protocol, _ = fields
            assert number not in interfaces
            interfaces[number] = (alternate, count, cls, subclass, protocol)
            endpoints[number] = []
        elif kind == 5:
            address, attr, packet, _ = struct.unpack("<BBHB", fields)
            endpoints[number].append((address, attr, packet))
        pos += length
    assert associations == [(0, 2, 2, 2, 1, 0)]
    for iface in USB["interfaces"].values():
        number = iface["number"]
        assert interfaces[number] == (
            iface["alternate"],
            len(iface["endpoints"]),
            iface["class"],
            iface["subclass"],
            iface["protocol"],
        )
        assert endpoints[number] == [
            (
                ep["address"],
                {"bulk": 2, "interrupt": 3}[ep["transfer"]],
                USB["max_packet_bytes"][ep["transfer"]][speed],
            )
            for ep in iface["endpoints"]
        ]
    assert len(interfaces) == config[4]


def test_ep0_dispatch_and_dma(core_build):
    root, platform, core, _, _ = core_build
    # Non-PIE keeps dTD pointers representable in the controller's 32-bit fields.
    # LTO discards uncalled ARM-only routines when linking this host executable.
    binary = root / "ep0-test"
    subprocess.run(
        [
            "gcc",
            "-O2",
            "-flto",
            "-no-pie",
            "-Wno-pointer-to-int-cast",
            "-Wno-int-to-pointer-cast",
            "-D__IMXRT1062__",
            "-DARDUINO_TEENSY40",
            "-DF_CPU=600000000",
            "-DUSB_THINGDAQ_COMPOSITE",
            "-DLAYOUT_US_ENGLISH",
            "-I",
            platform / core,
            Path(__file__).with_name("composite_usb_ep0_test.c"),
            platform / core / "usb_desc.c",
            "-o",
            binary,
        ],
        check=True,
    )
    subprocess.run([binary], check=True, timeout=5)
