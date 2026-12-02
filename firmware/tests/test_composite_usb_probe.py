"""Configuration and CLI preflight for the offline composite USB experiment."""

import json
import os
import re
import socket
import subprocess
import sys
import webbrowser
import xml.etree.ElementTree as ET
from itertools import product

import pytest
import serial
import serial.tools.list_ports
from thingdone_daq._generated import protocol_v3_constants as v3
from thingdone_daq.models_v3 import V3Settings
from thingdone_daq.protocol_v3 import decode_v3_frame

from firmware.tools import composite_usb_probe as probe
from firmware.tools.composite_usb_capture import SeededDevice


def test_experimental_descriptor_contract():
    usb = probe.evidence.load_json_object(probe.CONFIG)["usb_descriptors"]
    assert (usb["revision"], usb["vid"], usb["pid"]) == (1, 0x16C0, 0x04F2)
    assert (usb["bcd_usb"], usb["bcd_device"]) == (0x0210, 0x0279)
    assert usb["configuration_value"] == 1
    interfaces = usb["interfaces"]
    iad = usb["cdc_iad"]
    assert (iad["first_interface"], iad["interface_count"]) == (0, 2)
    assert (iad["class"], iad["subclass"], iad["protocol"]) == (2, 2, 1)
    assert (usb["device_class"], usb["device_subclass"], usb["device_protocol"]) == (
        0xEF,
        2,
        1,
    )
    assert {
        name: (iface["number"], iface["class"], iface["subclass"], iface["protocol"])
        for name, iface in interfaces.items()
    } == {
        "cdc_control": (0, 2, 2, 1),
        "cdc_data": (1, 10, 0, 0),
        "vendor_bulk": (2, 255, 0, 0),
    }
    assert usb["ms_os_20"]["first_interface"] == interfaces["vendor_bulk"]["number"]
    assert all(iface["alternate"] == 0 for iface in interfaces.values())
    assert {
        name: [(ep["address"], ep["transfer"]) for ep in iface["endpoints"]]
        for name, iface in interfaces.items()
    } == {
        "cdc_control": [(0x82, "interrupt")],
        "cdc_data": [(0x03, "bulk"), (0x84, "bulk")],
        "vendor_bulk": [(0x05, "bulk"), (0x85, "bulk")],
    }
    assert usb["max_packet_bytes"]["bulk"] == {"full_speed": 64, "high_speed": 512}


def test_experimental_descriptor_discovery():
    usb = probe.evidence.load_json_object(probe.CONFIG)["usb_descriptors"]
    web = usb["webusb"]
    ms = usb["ms_os_20"]
    assert (web["vendor_code"], web["landing_page_index"], web["get_url_index"]) == (
        0x21,
        1,
        2,
    )
    assert (
        ms["vendor_code"],
        ms["descriptor_index"],
        ms["configuration_subset_value"],
    ) == (0x22, 7, 0)
    assert ms["compatible_id"] == "WINUSB"
    assert ms["device_interface_guid"] == "{2846F860-6A3E-49B8-A6C1-467C785224B6}"


@pytest.mark.parametrize("fake_libusb", [False, True])
def test_simulation_plan_resolves_matrix_without_external_io(
    tmp_path, monkeypatch, fake_libusb
):
    def forbidden(*args, **kwargs):
        pytest.fail("offline probe attempted browser, network, or serial access")

    monkeypatch.setattr(webbrowser, "open", forbidden)
    monkeypatch.setattr(webbrowser, "get", forbidden)
    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(serial.tools.list_ports, "comports", forbidden)
    monkeypatch.setattr(serial, "Serial", forbidden)
    args = ["--simulate", "--output", str(tmp_path)]
    if fake_libusb:
        args.append("--fake-libusb")
        monkeypatch.setattr("thingdone_daq.usb_transport.import_module", forbidden)
    assert probe.main(args) == 0
    report = json.loads((tmp_path / "acquisition.json").read_text())
    assert report["passed"] and report["evidence_kind"] == "simulation"
    assert report["backend"] == ("fake-libusb" if fake_libusb else "byte-stream")
    if fake_libusb:
        assert "--fake-libusb" in report["reproduction_command"]
        for run in report["cases"]:
            stats = run["usb_transfer_stats"]
            assert stats["generation"] == 1 and stats["in_bytes"] and stats["out_bytes"]
    assert len(report["cases"]) == 18
    for run in report["cases"]:
        assert run["passed"] and run["transport_closed"]
        assert run["final_state"] == "STOPPED" and run["pending_device_frames"] == 0
        assert run["checksum_errors"] == run["sequence_errors"] == 0
        gpio = run["gpio"]
        if run["scenario"] == "slow-consumer":
            assert gpio["declared_lost_frames"] == gpio["queue_dropped_frames"] == 2
            assert gpio["declared_lost_items"] == gpio["queue_dropped_items"] == 8096
            assert gpio["delivered_items"] == 4048
        else:
            assert gpio["declared_lost_items"] == 0
            assert gpio["delivered_items"] == gpio["produced_items"]
            assert run["adc"]["delivered_frames"] == (
                16 if run["streams"] == "combined" else 0
            )
        waveform = run["waveform_samples"]
        assert len(waveform) == 32
        assert waveform[0] ^ waveform[1] == (1 << run["gpio_width_bits"]) - 1
    path = tmp_path / "run-plan.json"
    plan = json.loads(path.read_text())
    assert plan["evidence_kind"] == "simulation"
    assert plan["frame_count"] == 32
    assert plan["queue_capacity_bytes"] == 65536
    cases = plan["cases"]
    tuples = []
    for case in cases:
        settings = V3Settings.from_bytes(bytes.fromhex(case["v3_settings_hex"]))
        assert settings.gpio_sample_rate_hz == 1_000_000
        assert case["gpio_width_bits"] == settings.gpio_width_bits
        tuples.append(
            (
                settings.gpio_width_bits,
                int(settings.stream_mask),
                settings.gpio_policy.name,
                settings.adc_policy.name,
            )
        )
    expected = {
        (w, s, g, a)
        for w, s, (g, a) in product(
            (8, 16), (2, 3), (("RAW", "RAW"), ("RLE_AUTO", "PACK12"))
        )
    }
    assert len(tuples) == len(expected) and set(tuples) == expected


def test_seed_replays_logical_samples_under_both_transfer_policies(tmp_path):
    config = probe.evidence.load_json_object(probe.CONFIG)
    base_seeds = {
        entry["gpio_width_bits"]: entry["pattern_seed"] for entry in config["inputs"]
    }
    path = tmp_path / "run-plan.json"
    args = [
        "--simulate",
        "--output",
        str(tmp_path),
        "--frame-count",
        "4",
        "--queue-capacity",
        "512",
    ]
    overrides = [*args, "--seed", "13"]
    assert probe.main(overrides) == 0
    first = path.read_bytes()
    updated = json.loads(first)
    assert (
        updated["seed"],
        updated["frame_count"],
        updated["queue_capacity_bytes"],
    ) == (13, 4, 512)
    for case in updated["cases"]:
        assert case["pattern_seed"] == base_seeds[case["gpio_width_bits"]] ^ 13

    def logical_samples():
        runs = json.loads((tmp_path / "acquisition.json").read_text())["cases"]
        return [
            (
                r["gpio"]["logical_sha256"],
                r["adc"]["logical_sha256"],
                r["waveform_samples"],
            )
            for r in runs
        ]

    samples = logical_samples()
    assert samples[::2] == samples[1::2]
    assert probe.main(overrides) == 0
    assert path.read_bytes() == first and logical_samples() == samples
    assert probe.main([*args, "--seed", "14"]) == 0
    assert all(
        before[0] != after[0]
        for before, after in zip(samples, logical_samples(), strict=True)
    )


@pytest.mark.parametrize(
    "flags",
    [
        [],
        ["--simulate", "--seed", "-1"],
        ["--simulate", "--frame-count", "0"],
        ["--simulate", "--queue-capacity", "0"],
    ],
)
def test_invalid_invocation_fails_before_output(tmp_path, flags):
    with pytest.raises(SystemExit) as error:
        probe.main(["--output", str(tmp_path), *flags])
    assert error.value.code == 2
    assert not (tmp_path / "run-plan.json").exists()


def test_slow_consumer_rejects_missing_loss_declaration(monkeypatch):
    from thingdone_daq import HostQueueLoss, ThingDAQ

    config = probe.evidence.load_json_object(probe.CONFIG)
    plan = probe.make_plan(config, seed=0, frame_count=3, queue_capacity=512)
    case = next(case for case in plan["cases"] if case["streams"] == "digital-only")
    original_blocks = ThingDAQ.blocks

    def omit_loss(daq, count):
        for item in original_blocks(daq, count):
            if not isinstance(item, HostQueueLoss):
                yield item

    monkeypatch.setattr(ThingDAQ, "blocks", omit_loss)
    run = probe.capture(
        case,
        policy=probe.BATCHED,
        frame_count=3,
        capacity=512,
        limits=config["simulation"],
        slow=True,
    )
    assert not run["passed"] and "gpio loss accounting mismatch" in run["errors"]
    assert run["gpio"]["queue_dropped_frames"] == 2
    assert run["gpio"]["declared_lost_frames"] == 0


def test_checksum_fault_rejects_capture_and_drains_retained_frame(monkeypatch):
    original = SeededDevice.next_data_frame

    def corrupt_second_frame(device):
        wire = original(device)
        if wire and decode_v3_frame(wire).header.sequence == 1:
            return wire[:-1] + bytes([wire[-1] ^ 1])
        return wire

    monkeypatch.setattr(SeededDevice, "next_data_frame", corrupt_second_frame)
    config = probe.evidence.load_json_object(probe.CONFIG)
    plan = probe.make_plan(config, seed=7, frame_count=2, queue_capacity=512)
    case = next(case for case in plan["cases"] if case["streams"] == "digital-only")
    run = probe.capture(
        case,
        policy=probe.PACKET_FRAGMENTED,
        frame_count=2,
        capacity=512,
        limits=config["simulation"],
    )
    assert not run["passed"] and run["checksum_errors"] == 1
    assert run["gpio"]["produced_frames"] == 2 and run["gpio"]["delivered_frames"] == 1
    assert run["gpio"]["declared_lost_frames"] == 0
    assert run["final_state"] == "STOPPED" and run["transport_closed"]


def test_cli_sequence_gap_returns_failure_with_evidence(tmp_path, monkeypatch):
    original = SeededDevice.next_data_frame

    def omit_second_gpio_frame(device):
        wire = original(device)
        if (
            wire
            and device.settings.stream_mask == v3.StreamMask.GPIO
            and decode_v3_frame(wire).header.sequence == 1
        ):
            return original(device)
        return wire

    monkeypatch.setattr(SeededDevice, "next_data_frame", omit_second_gpio_frame)
    assert (
        probe.main(["--simulate", "--output", str(tmp_path), "--frame-count", "2"]) == 1
    )
    report = json.loads((tmp_path / "acquisition.json").read_text())
    assert not report["passed"]
    for run in report["cases"]:
        if run["streams"] == "digital-only" and run["scenario"] == "healthy":
            assert not run["passed"] and run["sequence_errors"] == 1
            assert run["checksum_errors"] == 0
            assert run["gpio"]["produced_frames"] == 3
            assert run["gpio"]["delivered_frames"] == 2
        elif run["streams"] == "combined":
            assert run["passed"]
    assert (
        "Simulated composite USB acquisition · FAIL"
        in (tmp_path / "acquisition.html").read_text()
    )


def test_documented_simulation_command_with_empty_user_environment(tmp_path):
    output = tmp_path / "prototype-run"
    result = subprocess.run(
        [
            sys.executable,
            "firmware/tools/composite_usb_probe.py",
            "--simulate",
            "--output",
            str(output),
        ],
        check=False,
        cwd=probe.ROOT,
        env={"HOME": str(tmp_path), "PATH": os.defpath, "PYTHONNOUSERSITE": "1"},
        text=True,
        capture_output=True,
        timeout=90,
    )
    assert result.returncode == 0, result.stderr
    report = json.loads((output / "acquisition.json").read_text())
    assert report["passed"] and report["evidence_kind"] == "simulation"
    html = (output / "acquisition.html").read_text()
    for view in (html, result.stdout):
        assert "Simulated composite USB acquisition · PASS" in view
        assert (
            "Hardware USB speed, device CPU load, and physical timing are unmeasured."
            in view
        )
    svg = ET.fromstring(re.search(r"<svg\b.*?</svg>", html, re.DOTALL)[0])
    assert svg.findall("{http://www.w3.org/2000/svg}path")
