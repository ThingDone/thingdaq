"""Generated v3 bytes through the actual dispatch and fake i.MX RT adapter."""

import signal
import struct
import subprocess
import zlib

import pytest
from thingdone_daq._generated import protocol_v3_constants as c
from thingdone_daq.models_v3 import decode_v3_response
from thingdone_daq.protocol_v3 import decode_v3_frame
from thingdone_daq.simulator_v3 import SimulatedV3Device

from firmware.tests.test_v3_control_contract import command, exchange
from firmware.tools.stream131_pattern import (
    CELL,
    PROGRAMS,
    case_settings,
    check,
    compile_peer,
    oracle,
    registers,
    simulate,
)


@pytest.fixture(scope="module")
def peer(tmp_path_factory):
    return compile_peer(tmp_path_factory.mktemp("pattern") / "peer")


def packet(i, op=0, state=0, index=0, ticket=0, generation=0, arg=0, plays=0):
    return command(
        33, struct.pack("<BBHIIII", op, state, index, ticket, generation, arg, plays), i
    )


def uploaded():
    crc = zlib.adler32(struct.pack("<IBHIIIB", 1, 64, 1, 4, 2, 4, 7))
    return [
        command(17, case_settings(CELL).to_bytes(), 1),
        packet(2, 1, 64, 1, 1, 1, 4, 2),
        packet(3, 2, 7, 0, 2, 1, 4),
        packet(4, 3, 0, 0, 3, 1, crc),
    ]


def test_atomic_replacement_and_ownership(peer):
    wire = uploaded() + [
        packet(5, 1, 0, 1, 4, 4, 20, 1),
        packet(6, 2, 0, 0, 5, 1, 20),
        packet(7, 2, 4, 1, 5, 4, 20),
        packet(8, 3, 0, 0, 5, 4, 42),
        packet(9, 2, 4, 0, 5, 4, 20),
        packet(10, 3, 0, 0, 6, 4, 1),
        packet(11),
        packet(12, 4, 0, 0, 6, 1, 7),
        command(18, request_id=13),
        packet(14, 5, 0, 0, 7, 1),
        packet(15, 1, 0, 1, 7, 7, 1, 1),
        command(20, request_id=16),
        packet(17, 5, 0, 0, 7, 1),
        packet(18, 4, 0, 0, 7, 1, 7),
    ]
    replies = exchange(peer, b"".join(wire))
    assert [i for i, r in enumerate(replies, 1) if not r.ok] == [
        6,
        7,
        8,
        10,
        14,
        15,
        18,
    ]
    assert replies[9].error_code == c.ErrorCode.CHECKSUM_MISMATCH
    assert replies[10].value.generation == 1 and replies[10].value.staging == 4
    assert replies[11].value.latch == 64 and replies[11].value.direction == 255
    assert replies[16].value.direction == 0
    sim = SimulatedV3Device(pattern=True, experimental_rates=True)
    wire[11] = packet(12, 4, 0, 0, 6, 1, 1)
    other = [decode_v3_response(decode_v3_frame(sim.receive(w)[0])) for w in wire]
    assert [r.ok for r in replies] == [r.ok for r in other]
    assert [r.value for r in replies[:12]] == [r.value for r in other[:12]]


@pytest.mark.parametrize(
    "body",
    [
        (1, 0, 0, 1, 1, 1, 1),
        (1, 0, 1025, 1, 1, 1, 1),
        (1, 0, 1, 1, 1, 0, 1),
        (1, 0, 1, 1, 1, 2**32 - 1, 2**32 - 1),
        (1, 0, 1, 1, 2, 1, 1),
        (0, 1),
        (6,),
    ],
)
def test_bad_begin(peer, body):
    result = exchange(peer, packet(1, *body) + packet(2))
    assert not result[0].ok and not result[1].value.staging


def test_lease_and_fixture(peer):
    responses = exchange(
        peer,
        b"".join(
            uploaded()
            + [
                packet(5, 4, 0, 0, 4, 1, 99),
                packet(6),
                packet(7, 4, 0, 0, 4, 1, 7),
                packet(90),
                packet(91),
                packet(92, 4, 0, 0, 4, 1, 7),
            ]
        ),
    )
    assert not responses[4].ok and not responses[5].value.direction
    assert responses[6].value.direction and not responses[7].ok
    assert not responses[8].value.direction and not responses[8].value.generation
    assert not responses[9].ok


@pytest.mark.parametrize(
    "n",
    [0, 1, 2, 31, 32, 33, 1023, 1024, 1025, 2047, 2048, 2049, 3071, 3072, 3073, 10007],
)
def test_stop(peer, n):
    program = (0xA5, 0, [(1, 1), (31, 0), (1, 128), (17, 4)])
    reg = registers(peer, program, n)
    _, expected = oracle(program, n)
    assert all(reg[k] == v for k, v in expected.items())


@pytest.mark.parametrize(
    "mode,ticks",
    [(1, 3072), (2, 1234), (3, 2029), (4, 0), (5, 0), (6, 0), (7, 1025), (8, 1024)],
)
def test_retirement_and_rejection(peer, mode, ticks):
    program = (0, 1, [(1025, 123)]) if mode == 7 else PROGRAMS["every"]
    result = registers(peer, program, ticks, mode)
    if mode in (4, 5, 6):
        assert result is None
    else:
        assert result["fault"] == (mode if mode <= 3 else 0)
        assert result["emitted"] == ticks
        assert result["completion"] == (8200 if mode == 7 else 0)


class WrongRetirement(AssertionError):
    """The peer observed a different transfer count from the engine."""


@pytest.mark.parametrize(
    "mode,ticks", [(9, 2048), (10, 1536)], ids=["terminal", "dma-error"]
)
@pytest.mark.xfail(
    strict=True, raises=WrongRetirement, reason="P1: pending major at STOP"
)
def test_pending_major_at_stop(peer, capfd, mode, ticks):
    try:
        result = registers(peer, (0, 1, [(3072, 123)]), ticks, mode)
    except subprocess.CalledProcessError as error:
        assert error.returncode == -signal.SIGABRT
        diagnostic = capfd.readouterr().err
        assert (
            "observed=2048 retired=3072" if mode == 9 else "observed=1536 retired=512"
        ) in diagnostic
        raise WrongRetirement(diagnostic) from error
    assert (result["emitted"], result["held"], result["completion"]) == (ticks, 123, 0)
    assert result["fault"] == (1 if mode == 9 else 2)


@pytest.mark.parametrize("name", PROGRAMS)
def test_oracle(peer, name):
    program = PROGRAMS[name]
    n = 2000000
    record = {
        "simulator": simulate(program, n),
        "registers": registers(peer, program, n) if name != "off" else None,
    }
    case = {"pattern": name, "duration": 2, "warmup": 0}
    check(case, record)
    record["simulator"]["held"] ^= 1
    with pytest.raises(ValueError):
        check(case, record)


def test_full_and_maximum_hold(peer):
    assert (
        registers(peer, (0, 3, [(1, i % 256) for i in range(1024)]), 5000)["completion"]
        == 24576
    )
    assert registers(peer, (1, 1, [(2**32 - 1, 7)]), 4000)["held"] == 7


def test_upload_cancellation_and_strict_fields(peer):
    replies = exchange(
        peer,
        b"".join(
            [
                packet(1, 1, 0, 1, 1, 1, 5, 0),
                packet(2, 2, 0, 0, 2, 1, 0),
                packet(3, 2, 0, 0, 2, 1, 6),
                packet(4, 5, 0, 0, 2, 0),
                packet(5, 2, 1, 0, 3, 1, 5),
                packet(6),
            ]
        ),
    )
    assert [r.ok for r in replies] == [True, False, False, True, False, True]
    assert not replies[-1].value.generation and not replies[-1].value.staging


def test_gpio16_rejects_pattern_arm(peer):
    gpio16 = case_settings(dict(CELL, width=16))
    replies = exchange(
        peer,
        b"".join(
            uploaded()
            + [
                command(17, gpio16.to_bytes(), 5),
                packet(6, 4, 0, 0, 4, 1, 7),
                packet(7),
            ]
        ),
    )
    assert replies[4].ok and not replies[5].ok
    assert replies[6].value.direction == 0


def test_probe_regrade_rejects_changed_fault_or_release(peer):
    from firmware.tools.stream131_pattern import check_trace

    program = PROGRAMS["every"]
    record = {
        "simulator": simulate(program, 3072, fault=1),
        "registers": registers(peer, program, 3072, 1),
    }
    assert check_trace(program, 3072, record, 1)["held"] == 0xAA
    record["registers"]["fault"] = 0
    with pytest.raises(ValueError):
        check_trace(program, 3072, record, 1)
    record["registers"]["fault"] = 1
    record["simulator"]["released"] = False
    with pytest.raises(ValueError):
        check_trace(program, 3072, record, 1)


def test_pattern_report_regrades_saved_attempt(tmp_path, peer):
    import json

    from firmware.tools import stream131_cases as cases
    from firmware.tools.stream131_grade import fixture, save_grade
    from firmware.tools.stream131_report import read_attempt

    program = PROGRAMS["finite"]
    case = cases.plan()[0]
    del case["case_id"]
    case.update(
        experiment="pattern",
        pattern="finite",
        cell=CELL,
        settings_hex=case_settings(CELL).to_bytes().hex(),
    )
    case["case_id"] = cases.fingerprint(case)
    path = cases.attempt_dir(tmp_path, case)
    summary = fixture(case, "unassigned")
    record = {
        "simulator": simulate(program, 15000000),
        "registers": registers(peer, program, 15000000),
    }
    summary["evidence"][0]["raw"]["pattern"] = record
    source = path / "fixture.json"
    cases.write_once(source, summary)
    save_grade(path, case, summary)
    row = read_attempt(path, "pattern")
    assert row["fixture_check"] == "PASS" and not row["rankable"]
    assert row["metrics"]["pattern"]["emitted"] == 70
    record["simulator"]["trace"][0][1] ^= 1
    source.write_text(json.dumps(summary))
    with pytest.raises(ValueError, match="grade changed"):
        read_attempt(path, "pattern")


def test_pattern_stays_offline(tmp_path, monkeypatch):
    from firmware.tools import stream131_campaign as campaign
    from firmware.tools.stream131 import main
    from firmware.tools.stream131_pattern import cases

    monkeypatch.setattr(
        campaign.native, "main", lambda *a, **kw: pytest.fail("submission")
    )
    monkeypatch.delenv("FW_RIG_SERVICE", raising=False)
    with pytest.raises(ValueError, match="simulation-only"):
        main(["run", "--experiment", "pattern", "--live", "--working", str(tmp_path)])
    with pytest.raises(ValueError, match="simulation-only"):
        campaign.live_case(tmp_path, {"experiment": "pattern"}, None, None, None)
    manifest = tmp_path / "manifest.json"
    manifest.write_text('{"usb_profile":{"pattern":true,"static_bank":[123,7]}}')
    with pytest.raises(ValueError, match="no-drive"):
        list(cases(manifest))
    assert not (tmp_path / "runs").exists()


def test_interrupted_pattern_report(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from firmware.tools import stream131_cases as cases
    from firmware.tools import stream131_report as report
    from firmware.tools.stream131_grade import fixture, save_grade
    from firmware.tools.stream131_pattern import TOLERANCE

    case = cases.plan()[0]
    del case["case_id"]
    case.update(
        experiment="pattern",
        pattern="off",
        program=PROGRAMS["off"],
        cell=CELL,
        tolerance=TOLERANCE,
        settings_hex=case_settings(CELL).to_bytes().hex(),
    )
    case["case_id"] = cases.fingerprint(case)
    first = cases.attempt_dir(tmp_path, case)
    job = first / "job"
    job.mkdir()
    cases.write_once(job / "submission.json", {"agent_name": "test-tag"})
    cases.write_once(job / "start.json", {"test_id": "test-id"})
    args = SimpleNamespace(experiment="pattern", working=tmp_path, check=False)
    monkeypatch.setattr(report, "RESULTS", tmp_path / "out")
    report.render(args)
    data = cases.load_json_object(report.RESULTS / "pattern.json")
    (row,) = data["attempts"]
    assert (
        row["kind"] == "incomplete" and not row["rankable"] and not row.get("metrics")
    )
    assert data["missing_windows"] == 19 and data["physical"] == "UNVERIFIED"
    assert data["recommendation"] == "defer"
    text = (report.RESULTS / "pattern.md").read_text()
    assert all(
        token in text
        for token in [
            case["case_id"],
            first.name,
            "test-tag",
            "test-id",
            "Missing completed evidence",
            *row["receipt_sha256"].values(),
        ]
    )
    second = cases.attempt_dir(tmp_path, case)
    summary = fixture(case, "offline")
    summary["evidence"][0]["raw"]["pattern"] = {
        "simulator": simulate(PROGRAMS["off"], 15_000_000),
        "registers": None,
    }
    cases.write_once(second / "fixture.json", summary)
    save_grade(second, case, summary)
    data = report.collect(tmp_path, "pattern")
    assert data["missing_windows"] == 18 and len(data["attempts"]) == 2
    assert not any(row["rankable"] for row in data["attempts"])
    assert second.name in report.markdown(data)
    cases.write_once(tmp_path / "pattern-probes.json", {})
    with pytest.raises(ValueError, match="probe set"):
        report.collect(tmp_path, "pattern")


def test_disconnect_during_indefinite_combined_playback():
    from thingdone_daq import ADCBlock, GPIOBlock, ThingDAQ
    from thingdone_daq.client import ThingDAQError
    from thingdone_daq.transport import InMemoryTransport

    device = SimulatedV3Device(pattern=True, experimental_rates=True)
    link = InMemoryTransport(device=device)
    with ThingDAQ.open(link) as daq:
        settings = case_settings(CELL)
        daq.get_capabilities(settings.rate_profile)
        daq.configure(settings)
        bank = daq.outputs
        bank.upload(bank.program(repeat=0).add(1, 0x55).add(1, 0xAA))
        bank.arm()
        daq.start()
        assert {type(daq.read_block()) for _ in range(2)} == {ADCBlock, GPIOBlock}
        before = bank.progress()
        assert before.direction == 255 and before.emitted > 0
        link.close()  # Drop the lease without STOP or CLEAR.
        assert not device.playback.generation and not device.playback.driving
        daq.reader.close()

    with ThingDAQ.open(InMemoryTransport(device=device)) as reopened:
        state = reopened.outputs.progress()
        assert (
            not state.generation
            and not state.direction
            and state.ticket > before.ticket
        )
        with pytest.raises(ThingDAQError):
            reopened.outputs.arm()
