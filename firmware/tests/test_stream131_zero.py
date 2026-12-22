"""Raw GPIO integrity, bounded framing and cross-language research fixtures."""

import subprocess
import zlib
from dataclasses import replace

import pytest
from thingdone_daq import ThingDAQ, UnexpectedMessageError
from thingdone_daq.models import StreamGap
from thingdone_daq.models_v3 import V3Settings
from thingdone_daq.protocol_v3 import (
    V3FrameParser,
    decode_v3_block,
    decode_v3_frame,
    encode_v3_frame,
)

from firmware.tools import stream131 as lab
from firmware.tools import stream131_zero as paired
from firmware.tools.stream131_cases import DEFAULT_CELL, FLAGS, ROOT, settings_for

c = lab.v3
ZERO = V3Settings.from_bytes(c.ZERO_INDEXED[2])


@pytest.mark.parametrize("enabled", [0, 1])
def test_cpp_recycled_page_and_checksum_probe(tmp_path, enabled):
    exe = tmp_path / "probe"
    subprocess.run(
        [
            "g++",
            "-std=c++17",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-Ifirmware/src",
            "-DTHINGDAQ_EXPERIMENTAL_COMPOSITE_RATES=1",
            "-DTHINGDAQ_GPIO8_INDEX=1",
            f"-DTHINGDAQ_GPIO8_ZERO={enabled}",
            "firmware/tests/stream131_zero_test.cpp",
            "firmware/src/protocol.cpp",
            "-o",
            exe,
        ],
        cwd=ROOT,
        check=True,
    )
    raw = subprocess.check_output([exe])
    for count in (4032, 37):
        for zero in [False, True, False] if enabled else [False, False]:
            wire, raw = raw[: count + 60], raw[count + 60 :]
            assert wire[11] == (90 if zero else 0)
            assert wire[56 + count :] == (
                bytes(4) if zero else zlib.adler32(wire[:-4]).to_bytes(4, "little")
            )
            kw = {"zero_run": 13 if zero else None}
            frame = decode_v3_frame(wire, **kw)
            block = decode_v3_block(frame, ZERO.with_zero_gpio(zero), **kw)
            assert block.payload == bytes(i % 256 for i in range(count))
            assert block.integrity_checked is not zero
            if zero:
                for other in (None, 12):
                    with pytest.raises(ValueError):
                        decode_v3_frame(wire, zero_run=other)
                    with pytest.raises(ValueError):
                        decode_v3_block(frame, ZERO, zero_run=other)
                for pos in range(1, 5):
                    bad = bytearray(wire)
                    bad[-pos] = 1
                    with pytest.raises(ValueError):
                        decode_v3_frame(bad, **kw)
    assert not raw


@pytest.mark.parametrize("zero", [False, True])
def test_loss_and_control(zero):
    kw = {"zero_run": lab.RUN_ID if zero else None}
    settings = lab.SETTINGS.with_zero_gpio(zero)
    parser = V3FrameParser(**kw)
    a, b, c2, d = [lab.wire_frame(i, zero_gpio=zero) for i in range(4)]
    frames = parser.feed(a + c2 + d)
    first, last, tail = [decode_v3_block(frame, settings, **kw) for frame in frames]
    assert StreamGap.between(first, last) and not StreamGap.between(last, tail)
    assert (
        last.sequence - first.sequence == 2
        and last.first_position - first.first_position == 8064
    )
    assert tail.payload == lab.source_bytes(3)
    assert not parser.feed(b[:-1]) and parser.counters.buffered_bytes == len(b) - 1
    with pytest.raises(ValueError):
        decode_v3_frame(b[:-1], **kw)
    control = bytearray(encode_v3_frame(c.FrameKind.STOP_REQUEST, request_id=1))
    control[-1] ^= 1
    with pytest.raises(ValueError):
        decode_v3_frame(control, **kw)
    parser.reset_session()
    assert bool(parser.feed(a)) is not zero


def test_corruption_and_wrong_peer():
    assert paired.corruption()["changed_sample"] == 17
    for changes in ({"gpio_width_bits": 16}, {"gpio_policy": 1}, {"stream_mask": 3}):
        with pytest.raises(ValueError):
            replace(ZERO, **changes)
    opts = {"protocol_version": 3, "experimental_rates": True, "gpio8_index": True}
    with ThingDAQ.simulated(**opts) as other:
        other.get_capabilities(ZERO.rate_profile)
        with pytest.raises(ValueError):
            other.configure(ZERO)
    with ThingDAQ.simulated(**opts, gpio8_zero=True) as daq:
        daq.get_capabilities(ZERO.rate_profile)
        for zero in (True, True, False):
            daq.configure(ZERO.with_zero_gpio(zero))
            run = daq.start()
            daq.transport.request_stream_frame()
            block = daq.read_block(timeout=1)
            assert block.run_id == run and block.integrity_checked is not zero
            daq.stop()
            if zero:
                with pytest.raises(UnexpectedMessageError, match="fresh CONFIGURE"):
                    daq.start()
        assert daq.parser_counters.corruption_events == 0
    assert daq._reader._parser.zero_run is None


def test_pairing():
    def row(mode):
        cell = dict(DEFAULT_CELL, checksum_mode=mode)
        settings = paired.case_settings(cell)
        return {
            "case": {
                "cell": cell,
                "branch_sha": "a",
                "settings_hex": settings.to_bytes().hex(),
                "build_flags": FLAGS
                + ["--gpio8-index"]
                + (["--gpio8-zero"] if mode == "zero" else []),
                "build": {
                    "git_commit": "a",
                    "build_id": mode,
                    "hex_sha256": mode,
                    "manifest_sha256": mode,
                },
                "duration": 10,
                "repetition": 1,
            },
            "kind": "physical",
            "rankable": True,
            "metrics": {
                "cpu_percent": 15 if mode == "zero" else 17,
                "gpio_items_s": 8e6,
                "wire_MB_s": 8.1,
            },
        }

    a, b = map(row, paired.MODES)
    assert paired.comparisons([a, b])[0]["delta"]["cpu_percent"] == -2
    assert paired.comparisons([a, b, b])[0]["status"] == "unmatched"
    b["case"]["cpus"] = 4
    assert paired.comparisons([a, b])[0]["status"] == "unmatched"
    with pytest.raises(ValueError):
        settings_for(b["case"]["cell"], {"usb_profile": {}})


def test_disconnect_during_zero_run():
    with ThingDAQ.simulated(
        protocol_version=3, experimental_rates=True, gpio8_index=True, gpio8_zero=True
    ) as daq:
        daq.get_capabilities(ZERO.rate_profile)
        daq.configure(ZERO)
        run = daq.start()
        reader = daq._reader
        assert reader._parser.zero_run == run
        daq.transport.close()
        reader._thread.join(timeout=2)
        assert reader._parser.zero_run is None and reader._active_v3_settings is None


def test_offline_counterbalance_and_regeneration(tmp_path, monkeypatch):
    from firmware.tools import stream131_cases as cases
    from firmware.tools import stream131_report as report

    template = cases.plan()[0]

    def mock_plan(experiment, path, *, cell):
        mode = cell["checksum_mode"]
        assert str(path) == mode
        rows = []
        for duration, repetition in paired.WINDOWS:
            case = {
                **template,
                "geometry": {"samples": 4032},
                "experiment": experiment,
                "cell": cell,
                "settings_hex": paired.case_settings(cell).to_bytes().hex(),
                "duration": duration,
                "repetition": repetition,
                "build_flags": FLAGS
                + ["--gpio8-index"]
                + (["--gpio8-zero"] if mode == "zero" else []),
                "build": {
                    "git_commit": template["branch_sha"],
                    "build_id": mode,
                    "hex_sha256": mode,
                    "manifest_sha256": mode,
                },
            }
            case.pop("case_id")
            case["case_id"] = cases.fingerprint(case)
            rows.append(case)
        return rows

    monkeypatch.setattr(paired, "plan", mock_plan)
    monkeypatch.setattr(report, "RESULTS", tmp_path / "out")
    args = ["--working", str(tmp_path)]
    assert (
        lab.main(["paired", "--manifest", "adler32", "--zero-manifest", "zero", *args])
        == 0
    )
    cmd = ["report", "--experiment", "zero", *args]
    assert lab.main(cmd) == lab.main([*cmd, "--check"]) == 0
    result = cases.load_json_object(report.RESULTS / "zero.json")
    assert len(result["attempts"]) == 16
    for attempt in result["attempts"]:
        case = attempt["case"]
        geometry = case["geometry"]
        geometry["samples"] = geometry.pop("items_per_frame")
        assert case.pop("case_id") == cases.fingerprint(case)
    pairs = result["zero"]["pairs"]
    assert all(p["status"] == "matched" and p["delta"] is None for p in pairs)
    expected_order = [*paired.MODES, *reversed(paired.MODES)] * 4
    assert [
        r["case"]["cell"]["checksum_mode"] for r in result["attempts"]
    ] == expected_order
    assert [arm for pair in pairs for arm in pair["order"]] == expected_order
    partial = tmp_path / "partial"
    partial.mkdir()
    for pair in paired.schedule(dict(zip(paired.MODES, paired.MODES, strict=True))):
        for case in reversed(pair):
            cases.attempt_dir(partial, case)
    interrupted = report.collect(partial, "zero")
    assert [
        r["case"]["cell"]["checksum_mode"] for r in interrupted["attempts"]
    ] == expected_order
    assert all(
        p["status"] == "unmatched" and p["delta"] is None
        for p in interrupted["zero"]["pairs"]
    )
    assert report.markdown(interrupted).count("Missing completed evidence") == 16
    assert all(
        a["delivery"] == "UNVERIFIED" and a["fixture_check"] == "PASS"
        for a in result["attempts"]
    )


def test_coalesced_start_and_drain():
    from thingdone_daq.models_v3 import V3AppliedSettings, V3Clocks, V3Response, V3Stop
    from thingdone_daq.protocol_v2 import IncrementalCompatibleFrameParser

    settings = lab.SETTINGS.with_zero_gpio(True)
    applied = V3AppliedSettings(settings, V3Clocks.for_profile(settings.cpu_profile))

    def reply(kind, value):
        return V3Response(
            kind, 4, lab.RUN_ID, c.ResponseStatus.OK, c.ErrorCode.OK, value
        ).to_bytes()

    start = reply(c.FrameKind.START_RESPONSE, applied)
    draining = reply(
        c.FrameKind.STOP_RESPONSE, V3Stop(c.DeviceState.DRAINING, lab.RUN_ID, 1)
    )
    stopped = reply(
        c.FrameKind.STOP_RESPONSE, V3Stop(c.DeviceState.STOPPED, lab.RUN_ID, 0)
    )
    data = lab.wire_frame(0, zero_gpio=True)
    parser = IncrementalCompatibleFrameParser(include_v3=True)
    parser.pending_zero = (4, replace(applied, settings=lab.SETTINGS))
    assert len(parser.feed(start + data)) == 1 and parser.zero_run is None
    parser.pending_zero = (4, applied)
    assert len(parser.feed(start + data)) == 2
    assert len(parser.feed(draining + data + stopped + data)) == 3
    assert parser.zero_run is None
    direct = V3FrameParser(zero_run=lab.RUN_ID)
    assert (
        len(direct.feed(draining + data + stopped + data)) == 3
        and direct.zero_run is None
    )
