"""Real parser, control dispatch and fake Teensy GPIO registers."""

import struct
import subprocess
from dataclasses import replace

import pytest
from thingdone_daq._generated import protocol_v2_constants as v2
from thingdone_daq._generated import protocol_v3_constants as c
from thingdone_daq.models_v3 import V3Settings
from thingdone_daq.protocol_v2 import RuntimeHealth, TemperatureReading

from firmware.tests.test_v3_control_contract import ROOT, SOURCE, command, exchange
from firmware.tools import release140_static as bank
from firmware.tools.release140_grade import BANK_BYTES
from firmware.tools.transition_peer import TransitionPeer


@pytest.fixture(scope="module")
def peer(tmp_path_factory):
    return compile_peer(tmp_path_factory)


def compile_peer(tmp_path_factory, *flags, static_bank=True):
    path = tmp_path_factory.mktemp("static") / "peer"
    subprocess.run(
        [
            "g++",
            *flags,
            "-std=c++17",
            "-Wall",
            "-Wextra",
            "-Werror",
            f"-DTHINGDAQ_STATIC_BANK={int(static_bank)}",
            "-DTHINGDAQ_RELEASE_FIXED_1MHZ=1",
            f"-I{SOURCE}",
            f"-I{ROOT}/firmware/tests/fakes/teensy40",
            ROOT / "firmware/tests/static_bank_test.cpp",
            *(SOURCE / f"{f}.cpp" for f in ("statistics", "protocol", "checksum")),
            "-o",
            path,
        ],
        check=True,
    )
    return path


def request(i, op=0, value=0, mask=0, ticket=0, fixture=0, reserved=0):
    return command(
        32, struct.pack("<BBBBII", op, value, mask, reserved, ticket, fixture), i
    )


def test_registers(peer):
    exchange(peer, b"", mode="registers")


def legacy_requests():
    fixtures = ROOT / "protocol/fixtures-v2"
    wire = b""
    for kind in v2.CommandKind:
        if kind == v2.CommandKind.GPIO_CAPTURE_DIAGNOSTIC:
            continue  # Rejected by the fixed-rate parser, dispatched directly in C++.
        name = kind.name.lower().replace("_", "-")
        if kind == v2.CommandKind.CONFIGURE:
            name = "configure-disabled-adc-1mhz-gpio-1mhz"
        wire += (fixtures / f"{name}-request.bin").read_bytes()
    return wire


def test_free_bank_matches_build_without_static_bank(peer, tmp_path_factory):
    from firmware.tests.test_v3_cross_language import parse_output

    ordinary = compile_peer(tmp_path_factory, static_bank=False)
    wire = legacy_requests()
    expected = subprocess.check_output([ordinary], input=wire)
    assert len(parse_output(expected)) == len(v2.CommandKind) - 1
    assert subprocess.check_output([peer], input=wire) == expected


@pytest.mark.parametrize("running", [False, True])
@pytest.mark.parametrize("simulated", [False, True], ids=["firmware", "simulator"])
def test_reserved_bank_only_allows_health_reads(peer, running, simulated):
    from firmware.tests.test_v3_cross_language import parse_output, replies

    legacy = legacy_requests()
    wire = request(40, 1, 0x5A, 255, 1, 1 if simulated else 7)
    if running:
        wire += command(c.CommandKind.START, request_id=41)
    wire += legacy + request(42) + command(c.CommandKind.GET_STATUS, request_id=43)
    if simulated:
        device = TransitionPeer(static_bank=True)
        output = b"".join(
            reply
            for frame in parse_output(wire)
            for reply in device.receive(frame.to_bytes())
        )
    else:
        output = subprocess.check_output([peer, "reserved"], input=wire)
    result = replies(parse_output(output))
    assert result[40].ok and result[40].value.direction == 255
    if running:
        assert result[41].ok
    assert result[42].value.ticket == 2
    assert result[42].value.direction == 255 and result[42].value.latch == 0x5A
    assert result[43].value.state == (
        c.DeviceState.RUNNING if running else c.DeviceState.STOPPED
    )
    readings = {
        v2.FrameKind.GET_RUNTIME_HEALTH_REQUEST: RuntimeHealth(
            True, True, 34000, 28000, 6000, 16, 4000
        ),
        v2.FrameKind.GET_TEMPERATURE_REQUEST: TemperatureReading(
            v2.TemperatureStatus.VALID, 42500
        ),
    }
    for frame in parse_output(legacy):
        kind = frame.header.kind
        reply = result[frame.header.request_id]
        assert reply.kind == v2.REQUEST_RESPONSE_KIND[kind]
        assert reply.run_id == int(running)
        if kind in readings:
            assert reply.error_code == v2.ErrorCode.OK
            if not simulated:
                assert reply.value == readings[kind]
        else:
            assert reply.error_code == v2.ErrorCode.BUSY


def test_enable_with_pads_high(peer):
    reply = exchange(peer, request(1, 1, 0x5A, 255, 1, 7), mode="pulled-high")[0]
    assert reply.error_code == c.ErrorCode.OK
    assert not reply.value.fault and reply.value.direction == 255
    assert reply.value.latch == reply.value.requested == 0x5A


def test_enable_after_release_with_stale_latch(peer):
    replies = exchange(
        peer,
        request(1, 1, 0, 255, 1, 7)
        + request(2, 2, 0x80, 255, 2)
        + request(3, 2, 5, 15, 3)
        + request(4, 3, ticket=4)
        + request(5)
        + request(6, 1, 0, 255, 5, 7),
    )
    assert all(r.error_code == c.ErrorCode.OK for r in replies)
    for released in replies[3:5]:
        assert released.value.latch == released.value.requested == 0x85
        assert not released.value.direction and not released.value.fault
    enabled = replies[-1].value
    assert not enabled.fault and enabled.direction == 255
    assert enabled.latch == enabled.requested == 0


def test_target(peer):
    ack = exchange(
        peer, (ROOT / "protocol/fixtures-v3/static_bank-request.bin").read_bytes()
    )[0]
    assert ack.value.advertised and ack.value.ticket == 1 and not ack.value.direction
    gpio16 = replace(
        V3Settings.defaults(), gpio_width_bits=16, aux_bank_mode=c.AuxBankMode.INPUT
    )
    wire = b"".join(
        [
            request(1, 1, 0, 255, 1, 9),
            request(2, 1, 128, 255, 1, 7),
            command(17, gpio16.to_bytes(), 3),
            command(18, request_id=4),
            request(5, 2, 5, 15, 2),
            request(6, 2, 0, 0, 3),
            request(7, 2, 0, 255, 2),
            command(20, request_id=8),
            request(9),
            request(10, 3, ticket=3),
            request(11, 3, ticket=4),
            command(17, gpio16.to_bytes(), 12),
            request(13, 1, 0, 255, 5, 7),
        ]
    )
    replies = exchange(peer, wire)
    assert [r.error_code for r in replies] == [
        5,
        0,
        c.ErrorCode.BUSY,
        0,
        0,
        5,
        9,
        0,
        0,
        0,
        0,
        0,
        7,
    ]
    assert replies[4].value.latch == replies[8].value.latch == 133
    assert replies[8].value.direction == 255 and not replies[9].value.direction


def test_close_during_dispatch(peer):
    replies = exchange(
        peer,
        request(1, 1, 1, 255, 1, 7)
        + request(90, 2, 2, 255, 2)
        + request(91, 2, 2, 255, 2)
        + request(92),
    )
    assert [r.error_code for r in replies] == [0, 7, 9, 0]
    assert replies[-1].value.direction == 0 and replies[-1].value.latch == 1


@pytest.mark.parametrize(
    "change",
    [
        {"modes": ["input"]},
        {"loads": "unknown"},
        {"serial": "122"},
        {"other_drivers": True},
        {"observer": None},
        {"pins": [16]},
        {"expires_at": 0},
        {"carrier": "rev-c"},
        {"recovery_sha256": "changed"},
        {"id": True},
        {"extra": True},
        None,
    ],
)
def test_denial_before_any_drive(change):
    import time

    good = {
        "id": 7,
        "serial": "123",
        "carrier": "bare",
        "pins": list(range(16, 24)),
        "other_drivers": False,
        "modes": ["static"],
        "loads": "isolated",
        "observer": "scope",
        "expires_at": time.time() + 3600,
        "recovery_sha256": "a" * 64,
    }
    assert bank.validate_fixture(good, "123", [123, 7], "a" * 64) == 7
    denied = None if change is None else {**good, **change}
    owner = {
        "hardware_serial": "123",
        "static_bank": denied,
        "original_serial": {"hex_sha256": "a" * 64},
        "expires_at": time.time() + 4000,
    }
    with pytest.raises(ValueError):
        bank.authorization(
            owner,
            {"target": {"carrier": "bare"}, "usb_profile": {"static_bank": [123, 7]}},
        )


@pytest.mark.parametrize("mode", ["control", "walk"])
def test_independent_trace(mode):
    record = bank.simulate(dict(bank.CELL, bank=mode))
    result = bank.check(mode, record, True)
    assert result["direction"] == 0 and result["electrical"] == "UNVERIFIED"
    if mode == "walk":
        assert [x[1] for x in record["trace"]] == [
            0,
            1,
            2,
            4,
            8,
            16,
            32,
            64,
            128,
            133,
            133,
        ]
        record["trace"][4][1] = 9
    else:
        record["drive_requests"] = 1
    with pytest.raises(ValueError):
        bank.check(mode, record, True)


def test_reject_malformed_preserves_ticket_and_latch(peer):
    results = exchange(
        peer,
        request(1, 1, 64, 255, 1, 7)
        + request(2, 7)
        + request(3, reserved=7)
        + request(4, 2, 1, 255, 2, 3)
        + request(5, 3, 1, 0, 2)
        + request(6),
    )
    assert [r.error_code for r in results] == [0, 5, 5, 5, 5, 0]
    assert results[-1].value.ticket == 2 and results[-1].value.latch == 64


def test_grade_detects_short_window_and_loss():
    evidence = bank.simulate(dict(bank.CELL, bank="walk"), duration=0.15)
    with pytest.raises(ValueError, match="window"):
        bank.check("walk", evidence, True, 60)
    evidence["streams"]["adc"]["decoded"] -= 1
    with pytest.raises(ValueError, match="loss"):
        bank.check("walk", evidence, True)


def test_disconnect_during_combined_capture():
    from thingdone_daq import ADCBlock, GPIOBlock, ThingDAQ
    from thingdone_daq.client import ThingDAQError
    from thingdone_daq.simulator_v3 import SimulatedV3Device
    from thingdone_daq.transport import InMemoryTransport

    device = SimulatedV3Device(static_bank=True, experimental_rates=True)
    link = InMemoryTransport(device=device)
    with ThingDAQ.open(link) as daq:
        settings = bank.case_settings(bank.CELL)
        daq.get_capabilities(settings.rate_profile)
        daq.configure(settings)
        daq.outputs.enable(0x55)
        daq.start()
        assert {type(daq.read_block()) for _ in range(2)} == {ADCBlock, GPIOBlock}
        held = daq.outputs.write(0xAA)
        link.close()  # Drop the lease without STOP or an explicit RELEASE.
        assert device.latch_trace[-1][1:] == (0xAA, 0)
        daq.reader.close()

    with ThingDAQ.open(InMemoryTransport(device=device)) as reopened:
        state = reopened.outputs.status()
        assert not state.direction and state.ticket > held.ticket
        with pytest.raises(ThingDAQError):
            reopened.outputs.write(0x55)


def test_zero_binding(tmp_path_factory):
    peer = compile_peer(tmp_path_factory, "-DTEST_NO_DRIVE")
    replies = exchange(
        peer,
        request(1)
        + request(2, 1, 255, 255, 1, 7)
        + request(3, 2, 255, 255, 1)
        + request(4, 3, ticket=1)
        + request(5),
    )
    assert all(
        r.error_code == c.ErrorCode.UNSUPPORTED_CONFIGURATION for r in replies[1:4]
    )
    assert replies[0].value == replies[-1].value
    assert not replies[0].value.advertised and not replies[0].value.direction


def test_duplicate_id(peer):
    enable = request(1, 1, 1, 255, 1, 7)
    replies = exchange(peer, enable + request(1, 2, 255, 255, 2) + request(2))
    assert replies[1].error_code == c.ErrorCode.INVALID_REQUEST_ID
    assert replies[-1].value.latch == 1


def add_bank_evidence(cell, raw, record=None):
    """Use SDK command replies and account for the extra reader traffic."""
    mode = cell["bank"]
    raw["request"]["bank"] = {"mode": mode}
    if record is None:
        record = bank.simulate(cell)
    raw["bank"] = {k: record[k] for k in ("commands", "drive_requests")}
    writes = 9 if mode == "walk" else 0
    finish = 3 if mode == "walk" else 2
    begin, end, final = (
        raw["begin"]["reader"],
        raw["end"]["reader"],
        raw["final_reader"],
    )
    begin.setdefault("responses_matched", 1)
    end["responses_matched"] = end.get("responses_matched", 2) + writes
    final["responses_matched"] = final.get("responses_matched", 4) + writes + finish
    end["bytes_read"] += writes * BANK_BYTES
    raw["end"]["wire_bytes"] = end["bytes_read"]
    final["bytes_read"] += (writes + finish) * BANK_BYTES
    if mode == "walk":
        raw["end"]["cpu_ns"] += raw["request"]["duration"] * 100_000_000


def scope_observation(request_sha256, run_id):
    return {
        "run_id": run_id,
        "request_sha256": request_sha256,
        "observer": "scope",
        "pins": list(range(16, 24)),
        "levels": [0, *bank.EXPECTED, 133],
        "released_high_z": [True] * 8,
    }


def test_observation_identity():
    m = bank.measurements
    obs = scope_observation("a" * 64, 4)
    ref = {"outputs": obs}
    assert m("walk", ref, "a" * 64, 4) == {"levels": "PASS", "high_impedance": "PASS"}
    assert set(m("walk", ref, "a" * 64, 5).values()) == {"UNVERIFIED"}
    assert set(m("walk", ref, "b" * 64, 4).values()) == {"UNVERIFIED"}
    obs["released_high_z"][2] = False
    assert m("walk", ref, "a" * 64, 4)["high_impedance"] == "FAIL"


@pytest.mark.parametrize("key", ["issue_ns", "ack_ns", "value", "mask", "ticket"])
def test_worker_rejects_corruption(key):
    record = bank.simulate(dict(bank.CELL, bank="walk"))
    record["commands"][10][key] = 0
    with pytest.raises(ValueError):
        bank.check("walk", record, True)
