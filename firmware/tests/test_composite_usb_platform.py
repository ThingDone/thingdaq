"""Platform binding evidence with fixture PnP/sysfs and SDK sessions."""

import json
import os
import shutil
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace as NS

import pytest
from thingdone_daq.simulator_v3 import SimulatedV3Device
from thingdone_daq.usb_bulk import UsbTransferStats

from firmware.tools import composite_usb_platform as probe

SERIAL = "12345"
BUILD = "test-build"
BASE = r"USB\VID_16C0&PID_04F2"
PARENT = BASE + "\\" + SERIAL


@pytest.fixture
def pnp():
    def node(suffix, name, inf, **fields):
        hardware_id = BASE + suffix
        return dict(
            instance_id=hardware_id
            + ("\\" + SERIAL if not suffix else r"\7&abcd&0&0000"),
            hardware_ids=[hardware_id],
            parent=PARENT if suffix else r"USB\ROOT_HUB30\1",
            service=name,
            inf=inf,
            status="OK",
            **fields,
        )

    return [
        node(
            "",
            "usbccgp",
            "usb.inf",
            arrival_utc="2026-12-02T09:00:00.0000000Z",
            first_install_ms=1796202001000,
            last_removal_utc=None,
        ),
        node("&MI_00", "usbser", "usbser.inf", port="COM9"),
        node(
            "&MI_02",
            "WinUSB",
            "winusb.inf",
            matching_id=r"USB\MS_COMP_WINUSB",
            guids=["{2846f860-6a3e-49b8-a6c1-467c785224b6}"],
        ),
    ]


def windows_host(monkeypatch, pnp):
    monkeypatch.setattr(probe.platform, "system", lambda: "Windows")
    monkeypatch.setattr(probe, "windows_pnp", lambda *args: {"devices": pnp})
    monkeypatch.setattr(
        probe.discovery,
        "enumerate_candidates",
        lambda **kw: [NS(port="COM9"), NS(port="COM12")],
    )


@pytest.mark.parametrize(
    ("index", "update", "result"),
    [
        (1, {"service": "WinUSB", "inf": "winusb.inf"}, "FAIL"),
        (2, {"inf": "oem42.inf"}, "FAIL"),
        (2, {"matching_id": r"USB\VID_16C0&PID_04F2&MI_02"}, "FAIL"),
        (2, {"guids": ["OTHER"]}, "FAIL"),
        (2, {"hardware_ids": [BASE + "&MI_00"]}, "FAIL"),
        (2, {"parent": BASE + r"\67890"}, "UNVERIFIED"),
        (1, {"port": None}, "FAIL"),
    ],
)
def test_pnp_rejected_before_claim(monkeypatch, pnp, index, update, result):
    pnp[index].update(update)
    windows_host(monkeypatch, pnp)
    monkeypatch.setattr(
        probe, "native_io", lambda *args: pytest.fail("unverified PnP reached I/O")
    )
    row = probe.qualify(SERIAL, BUILD)
    assert row["result"] == result and row["pnp"] == pnp and row["reason"]


@pytest.mark.parametrize(
    "mode",
    [
        "success",
        "no-libusb",
        "simulated-vendor",
        "simulated-cdc",
        "no-out",
        "no-status",
        "release-error",
    ],
)
def test_sdk_sessions_overlap_and_release(monkeypatch, pnp, mode):
    windows_host(monkeypatch, pnp)
    device = SimulatedV3Device(build_id=BUILD)
    info = replace(device.info(), hardware_serial=SERIAL, simulated=False)
    events = []

    def status(name):
        events.append(name)
        return None if mode == "no-status" and name == "cdc-status" else device.status()

    @contextmanager
    def cdc():
        events.append("open-cdc")
        try:
            yield NS(
                device_info=replace(info, simulated=mode == "simulated-cdc"),
                status=lambda: status("cdc-status"),
            )
        finally:
            events.append("close-cdc")

    def bulk(**kw):
        assert kw == {"hardware_serial": SERIAL} and events == ["open-cdc"]
        if mode == "no-libusb":
            raise probe.UsbBindingUnavailable("missing")
        events.append("claim")
        return NS(
            transfer_stats=UsbTransferStats(
                7, 4, 16384, 2, 2, 2048, 0 if mode == "no-out" else 80, 0, 0, 2, 0
            ),
            generation=7,
            device=NS(packet_bytes=512),
        )

    def close(*, stop):
        assert stop is False
        events.append("release")
        if mode == "release-error":
            raise probe.TransportError("release failed")

    def sdk(selection, *, expected_identity, transport=None):
        assert (expected_identity.hardware_serial, expected_identity.build_id) == (
            int(SERIAL),
            BUILD,
        )
        if transport == "composite-cdc":
            assert selection.port == "COM9"
            return cdc()
        return NS(
            device_info=replace(info, simulated=mode == "simulated-vendor"),
            status=lambda: status("vendor-status"),
            close=close,
        )

    monkeypatch.setattr(probe, "UsbBulkTransport", bulk)
    monkeypatch.setattr(probe.ThingDAQ, "open", sdk)
    row = probe.qualify(SERIAL, BUILD)
    assert events[-1] == "close-cdc"
    if mode == "success":
        assert events == [
            "open-cdc",
            "claim",
            "vendor-status",
            "cdc-status",
            "release",
            "cdc-status",
            "close-cdc",
        ]
        assert (
            row["result"] == "PASS"
            and row["vendor_claim_released"]
            and row["bulk"]["generation"] == 7
        )
    else:
        assert row["result"] == ("UNVERIFIED" if mode == "no-libusb" else "FAIL")
        assert "vendor_claim_released" not in row


@pytest.mark.skipif(
    sys.platform != "linux",
    reason="requires Linux kernel boot identity and sysfs links",
)
def test_linux_sysfs(tmp_path, monkeypatch):
    dev = tmp_path / "usb1/1-7"
    interface = dev / "1-7:1.0"
    interface.mkdir(parents=True)
    tty = tmp_path / "tty/ttyACM7"
    tty.mkdir(parents=True)
    (tty / "device").symlink_to(interface)
    driver = tmp_path / "drivers/cdc_acm"
    driver.mkdir(parents=True)
    (interface / "driver").symlink_to(driver)
    (interface / "bInterfaceNumber").write_text("00")
    for key, val in {
        "idVendor": "16c0",
        "idProduct": "04f2",
        "serial": SERIAL,
        "busnum": "1",
        "devnum": "37",
        "speed": "480",
    }.items():
        (dev / key).write_text(val)
    # Device and one configuration with three alternate-zero interfaces.
    raw = bytes.fromhex(
        "12011002ef020140c016f204790201020301 090224000301008032"
        "090400000002020100 09040100000a000000 0904020000ff000000"
    )
    (dev / "descriptors").write_bytes(raw)
    bus = tmp_path / "devbus"
    node = bus / "001/037"
    node.parent.mkdir(parents=True)
    candidate = probe.discovery.SerialPortCandidate(
        str(tty), probe.usb.VID, probe.usb.PID, SERIAL
    )
    unresolved = probe.linux_usb_node(candidate, tty.parent, bus, binding=True)
    assert unresolved["descriptors_hex"] == raw.hex()
    with pytest.raises(probe.Unavailable):
        probe.linux_binding(unresolved)
    node.touch()
    # Model an existing node denied to the worker, including when CI runs as root.
    with monkeypatch.context() as patch:

        def deny_open(path, flags):
            assert path == node and flags == os.O_RDWR
            raise PermissionError("worker USB permission denied")

        patch.setattr(os, "open", deny_open)
        denied = probe.linux_usb_node(candidate, tty.parent, bus, binding=True)
    with pytest.raises(probe.Unavailable, match="permission denied"):
        probe.linux_binding(denied)
    data = probe.linux_usb_node(candidate, tty.parent, bus, binding=True)
    probe.linux_binding(data)
    assert data["cdc_driver"] == "cdc_acm" and data["negotiated_mbps"] == 480
    for mismatch in (
        {"cdc_interface": 1},
        {"cdc_driver": "usbfs"},
        {"descriptors_hex": "00"},
    ):
        with pytest.raises(ValueError):
            probe.linux_binding({**data, **mismatch})


def test_prior_observations_require_reenumeration(tmp_path, monkeypatch, pnp):
    windows_host(monkeypatch, pnp)
    monkeypatch.setattr(
        probe,
        "windows_pnp",
        lambda serial, inventory: {"known_ids": []} if inventory else {"devices": pnp},
    )
    monkeypatch.setattr(probe, "native_io", lambda *args: None)
    start = 1796202000 * 10**9  # 09:00 UTC on the fixture date
    ticks = iter(start + offset * 10**9 for offset in (0, 2, 4, 3601))
    monkeypatch.setattr(probe.time, "time_ns", lambda: next(ticks))
    common = ["--hardware-serial", SERIAL, "--build-id", BUILD]
    before, first, same, repeat = [
        tmp_path / k for k in ("inventory", "first", "same", "repeat")
    ]
    assert probe.main(common + ["--inventory", "--output", str(before)]) == 0
    assert probe.main(common + ["--previous", str(before), "--output", str(first)]) == 0
    assert json.loads(first.read_bytes())["enumeration"] == "first-seen"
    assert probe.main(common + ["--previous", str(first), "--output", str(same)]) == 2
    assert json.loads(same.read_bytes())["enumeration"] == "UNVERIFIED"
    pnp[0]["arrival_utc"] = "2026-12-02T10:00:00.0000000Z"
    assert probe.main(common + ["--previous", str(first), "--output", str(repeat)]) == 0
    assert json.loads(repeat.read_bytes())["enumeration"] == "repeat"
    with pytest.raises(FileExistsError):
        probe.main(common + ["--output", str(repeat)])
    row = json.loads(first.read_bytes())
    prior = json.loads(before.read_bytes())
    assert probe.enumeration(row, {**prior, "inventory": [PARENT]}) == "UNVERIFIED"
    assert (
        probe.enumeration({**row, "last_removal_utc": row["arrival_utc"]}, prior)
        == "UNVERIFIED"
    )
    with pytest.raises(ValueError):
        probe.enumeration(row, {**prior, "serial": "54321"})
    assert probe.enumeration({**row, "result": "FAIL"}, prior) == "UNVERIFIED"


def test_linux_repeat_requires_new_usb_address():
    usb = {"boot_id": "boot-a", "port_path": "1-4", "node": "/dev/bus/usb/001/010"}
    first = {
        "host": "host",
        "kind": "composite-usb-platform",
        "serial": SERIAL,
        "os": "Linux",
        "build_id": BUILD,
        "observed_ns": 10,
        "result": "PASS",
        "linux_usb": usb,
    }
    for change, expected in [
        ({}, "UNVERIFIED"),
        ({"boot_id": "boot-b"}, "UNVERIFIED"),
        ({"node": "/dev/bus/usb/001/012"}, "repeat"),
    ]:
        later = {**first, "linux_usb": {**usb, **change}, "observed_ns": 20}
        assert probe.enumeration(later, first) == expected


@pytest.mark.parametrize("inventory", [False, True])
def test_powershell_collector_with_stub_pnp(tmp_path, inventory):
    shell = shutil.which("powershell.exe") or shutil.which("pwsh")
    if not shell:
        pytest.skip("PowerShell unavailable")
    # Exercise the actual script, including filters, native property types and JSON arrays.
    script = tmp_path / "stub.ps1"
    script.write_text(
        r"""
param($Probe, [switch]$Inventory)
$base = 'USB\VID_16C0&PID_04F2'
$target = "$base\12345"
function Get-PnpDevice([switch]$PresentOnly) {
    foreach ($id in @($target, "$base&MI_00\A", "$base&MI_02\B", "$base&MI_02\C", 'USB\OTHER\X')) {
        [pscustomobject]@{InstanceId=$id; Status='OK'}
    }
    if (!$PresentOnly) { [pscustomobject]@{InstanceId="$base\67890"} }
}
function Get-PnpDeviceProperty($InstanceId) {
    $parentId = if ($InstanceId.EndsWith('\C')) { "$base\67890" } else { $target }
    $props = @{
        Parent=$parentId; Service='usbccgp'; DriverInfPath='usb.inf'
        HardwareIds=@($InstanceId.Substring(0,$InstanceId.LastIndexOf('\')))
        FirstInstallDate=[datetime]::Parse('2026-12-02T09:00:01Z')
        LastArrivalDate=[datetime]::Parse('2026-12-02T09:00:00Z')
    }
    if ($InstanceId -like '*&MI_00\*') { $props.Service='usbser'; $props.DriverInfPath='usbser.inf' }
    if ($InstanceId -like '*&MI_02\*') {
        $props.Service='WinUSB'; $props.DriverInfPath='winusb.inf'; $props.MatchingDeviceId='USB\MS_COMP_WINUSB'
    }
    foreach ($key in $props.Keys) {
        [pscustomobject]@{KeyName="DEVPKEY_Device_$key"; Data=$props[$key]}
    }
}
function Test-Path($LiteralPath) { return $true }
function Get-ItemProperty($LiteralPath) {
    if ($LiteralPath -like '*&MI_00\*') { return @{PortName='COM9'} }
    if ($LiteralPath -like '*&MI_02\*') { return @{DeviceInterfaceGUIDs=@('{2846F860-6A3E-49B8-A6C1-467C785224B6}')} }
}
& $Probe -Serial 12345 -Inventory:$Inventory
""",
        encoding="utf-8",
    )
    cmd = [
        shell,
        "-NoProfile",
        "-NonInteractive",
        "-File",
        str(script),
        str(probe.PNP_SCRIPT),
    ]
    if inventory:
        cmd.append("-Inventory")
    output = json.loads(subprocess.check_output(cmd, timeout=20))
    if inventory:
        assert BASE + r"\67890" in output["known_ids"]
        assert r"USB\OTHER\X" not in output["known_ids"]
    else:
        assert len(output["devices"]) == 3
        port, parent = probe.windows_binding(output["devices"], SERIAL)
        assert port == "COM9" and parent["first_install_ms"] == 1796202001000
        assert parent["last_removal_utc"] is None
