"""Separate capacity, pin stimulus and interruption coverage on the existing SDK."""

import time
from types import SimpleNamespace

import pytest
from test_v3_cross_language import (
    capabilities,
    command,
    compile_peer,
    exchange,
    request,
)
from thingdone_daq import GPIOBlock, ThingDAQ
from thingdone_daq._generated import protocol_v3_constants as v3
from thingdone_daq.models_v3 import V3Settings
from thingdone_daq.protocol_v3 import decode_v3_block

from firmware.tools import collect_composite_benchmark as collect
from firmware.tools import composite_usb_workloads as workloads
from firmware.tools.composite_usb_benchmark import make_plan
from firmware.tools.composite_usb_recovery import check_reopen, pressure


def test_actual_capacity_firmware_frames_match_host_checker(tmp_path):
    # Substitute only the hardware cycle register. Use the real generator, packet
    # pipeline, checksum and protocol-v3 decoder with the harness's finite clock.
    (tmp_path / "imxrt.h").write_text(
        "inline unsigned read_cycles() { static unsigned n = 0; return ++n; }\n"
        "#define ARM_DWT_CYCCNT read_cycles()\n"
    )
    cpp = compile_peer(
        tmp_path, 600, ["-DTHINGDAQ_CAPACITY_DIAGNOSTIC", f"-I{tmp_path}"]
    )
    settings = capabilities(cpp).select_settings(
        adc=False,
        gpio=True,
        source=v3.Source.SYNTHETIC,
        aux_bank_mode=v3.AuxBankMode.INPUT,
        gpio_policy=v3.GpioPolicy.RAW,
        adc_policy=v3.AdcPolicy.RAW,
    )
    frames, _ = exchange(
        cpp,
        [
            request(command(17, settings.to_bytes(), 1)),
            request(command(18, request_id=2)),
            "T 64512",
            request(command(20, request_id=3)),
        ],
    )
    blocks = [
        decode_v3_block(f, settings)
        for f in frames
        if f.header.kind == v3.FrameKind.GPIO_DATA
    ]
    assert len(blocks) >= 2
    for i, block in enumerate(blocks):
        assert block.sequence == i and workloads.check_capacity_block(block, False) == 1
    bad = SimpleNamespace(
        source=block.source,
        sequence=block.sequence,
        payload=bytes(block.payload[:-1]) + bytes([block.payload[-1] ^ 1]),
    )
    with pytest.raises(ValueError, match="PRBS"):
        workloads.check_capacity_block(bad, False)


@pytest.mark.parametrize(
    "name", ["capacity", "read-pause", "lease-expiry", "reset-reconnect"]
)
@pytest.mark.parametrize("transport", ["serial", "usb"])
def test_workload_collector_path(tmp_path, monkeypatch, name, transport):
    cells = make_plan()["workload_cells"]
    host = "native-serial" if transport == "serial" else "native-vendor"
    matches = [
        (k, v)
        for k, v in cells.items()
        if (v["workload"], v["condition"], v["required_mbps"]) == (name, host, 480)
    ]
    if name in workloads.RECOVERY[1:] and transport == "serial":
        assert not matches
        return
    ((cell, spec),) = matches
    assert (
        V3Settings.from_bytes(bytes.fromhex(spec["v3_settings_hex"])).source
        == v3.Source.SYNTHETIC
    )
    assert spec["physical_coverage"] == "UNVERIFIED"
    monkeypatch.setattr(
        collect,
        "read_frozen_build",
        lambda *_: (b'{"usb_profile":{"platform":{}}}', b""),
    )
    monkeypatch.setattr(
        collect, "capacity_build", lambda *args, **kwargs: {"build_id": "diagnostic"}
    )
    target = tmp_path / "run"
    code = collect.main(
        [
            "collect",
            "--cell",
            cell,
            "--transport",
            transport,
            "--hardware-serial",
            "SIM-TEENSY40-V3",
            "--build-manifest",
            str(tmp_path / "build-manifest.json"),
            "--output",
            str(target),
            "--duration",
            "0.15",
            "--warmup",
            "0.1",
            "--simulate",
            "--run-id",
            cell,
            "--repetition",
            "0",
        ]
    )
    row = collect.evidence.load_json_object(target / "results.json")["runs"][0]
    assert row["evidence_kind"] == "simulation"
    if name in workloads.RECOVERY[1:]:
        assert code == 2 and row["result"] == "UNVERIFIED"
    else:
        assert code == 0, row["errors"]
        if name == "capacity":
            assert row["metrics"]["verified_capacity_frames"] > 0
            assert (
                row["metrics"]["generator_cycles"]
                is row["metrics"]["gpio_device_items_s"]
                is None
            )
        else:
            r = row["recovery"]
            reader = r["reader"]
            # The application reads one RAW block. STOP can discard a later
            # block even after the application consumed its last loss report.
            boundary_blocks = (
                reader["gpio_boundary_blocks_discarded"]
                + reader["gpio_stale_blocks_discarded"]
            )
            assert r["status"]["gpio_items_dropped"] == 0
            assert r["status"]["gpio_items_produced"] == (
                (1 + boundary_blocks) * r["delivered_items"]
                + reader["gpio_item_queue_drops"]
            )
            assert (
                0 < r["consumed_loss_report_items"] <= reader["gpio_item_queue_drops"]
                and r["restart_status"]["run_id"] == r["run_id"] + 1
            )


def test_pressure_counts_a_frame_received_between_delivery_and_stop(monkeypatch):
    cell = next(
        c
        for c in make_plan()["workload_cells"].values()
        if c["workload"] == "read-pause"
    )
    read_block = ThingDAQ.read_block

    def read_with_late_frame(daq, **kwargs):
        item = read_block(daq, **kwargs)
        if isinstance(item, GPIOBlock):
            # Inject one late frame on the pressure run only.
            monkeypatch.setattr(ThingDAQ, "read_block", read_block)
            daq.transport.link.grant_burst(1)
            deadline = time.monotonic() + 2
            while daq.reader_counters.gpio_frames_received < 9:
                assert time.monotonic() < deadline, "late frame did not reach reader"
                time.sleep(0.001)
        return item

    monkeypatch.setattr(ThingDAQ, "read_block", read_with_late_frame)
    record = {}
    pressure(
        {"simulate": True, "transport": "serial", "hardware_serial": "SIM-TEENSY40-V3"},
        V3Settings.from_bytes(bytes.fromhex(cell["v3_settings_hex"])),
        record,
    )
    assert record["reader"]["gpio_frames_received"] == 9
    assert record["reader"]["gpio_boundary_blocks_discarded"] == 1
    assert record["status"]["gpio_items_produced"] == (
        2 * record["delivered_items"] + record["reader"]["gpio_item_queue_drops"]
    )


def test_missing_stimulus_and_full_speed_remain_unverified():
    cells = make_plan()["workload_cells"].values()
    assert {c["required_mbps"] for c in cells} == {12, 480}
    cell = next(
        c
        for c in cells
        if c["workload"] == "high-transition"
        and c["gpio_width_bits"] == 16
        and c["streams"] == "combined"
    )
    context = {
        "input_condition": "high-transition",
        "stimulus_id": "rig-fixture",
        "hardware_serial": "42",
        "stimulus_configuration": "recorded generator settings",
        "input_map": {},
    }
    req = {"case": cell, "hardware_serial": "42", "context": context, "simulate": False}
    assert "pin mapping" in workloads.pin_precondition(req)
    context["input_map"].update(
        dict.fromkeys(
            [*(f"D{i}" for i in (*range(6, 14), *range(16, 24))), "A0", "A1"],
            "fixture input",
        )
    )
    assert "reference" in workloads.pin_precondition(req)
    req["reference"] = {"gpio_measured_hz": 1000000, "gpio_transition_hz": 750000}
    assert workloads.pin_precondition(req) is None


def test_reopen_requires_specific_end_reason_generation_and_conservation():
    record = {
        "interrupted_generation": 4,
        "interrupted_run": 7,
        "child_received_items": 16,
        "before_restart": {
            "run_id": 7,
            "gpio_items_produced": 100,
            "gpio_items_dropped": 40,
        },
    }
    diag = {
        "previous_generation": 4,
        "previous_reason": 2,
        "run_valid": 1,
        "run_id": 7,
        "gpio_accepted": 60,
    }
    check_reopen(diag, record, "lease-expiry")
    check_reopen({**diag, "previous_reason": 3}, record, "reset-reconnect")
    for field, value in (
        ("previous_reason", 1),
        ("previous_generation", 3),
        ("gpio_accepted", 59),
        ("run_id", 6),
        ("run_valid", 0),
    ):
        with pytest.raises(ValueError):
            check_reopen({**diag, field: value}, record, "lease-expiry")
