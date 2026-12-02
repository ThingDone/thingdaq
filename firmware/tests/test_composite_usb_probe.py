"""Configuration and CLI preflight for the offline composite USB experiment."""

import json
import socket
from itertools import product

import pytest
import serial
import serial.tools.list_ports
from thingdone_daq.models_v3 import V3Settings

from firmware.tools import composite_usb_probe as probe


def test_simulation_plan_resolves_matrix_without_external_io(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("offline probe attempted network or serial access")

    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(serial.tools.list_ports, "comports", forbidden)
    monkeypatch.setattr(serial, "Serial", forbidden)
    args = ["--simulate", "--output", str(tmp_path)]
    assert probe.main(args) == 0
    report = json.loads((tmp_path / "acquisition.json").read_text())
    assert report["passed"] and report["evidence_kind"] == "simulation"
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

    overrides = [*args, "--seed", "13", "--frame-count", "4", "--queue-capacity", "512"]
    assert probe.main(overrides) == 0
    first = path.read_bytes()
    updated = json.loads(first)
    assert (
        updated["seed"],
        updated["frame_count"],
        updated["queue_capacity_bytes"],
    ) == (13, 4, 512)
    assert [c["pattern_seed"] for c in updated["cases"]] == [
        c["pattern_seed"] ^ 13 for c in cases
    ]
    assert probe.main(overrides) == 0
    assert path.read_bytes() == first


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
