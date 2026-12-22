"""The opt-in GPIO8 pages must match the build, worker and SDK."""

from dataclasses import replace

import pytest
from thingdone_daq import ThingDAQ
from thingdone_daq._generated import protocol_v3_constants as c

from firmware.tools import build_firmware
from firmware.tools import stream131_cases as cases


@pytest.mark.parametrize("page,hz", [(6, 8_000_000), (7, 12_000_000)])
@pytest.mark.parametrize("source", ["synthetic", "hardware"])
def test_opt_in(page, hz, source):
    cell = dict(
        cases.DEFAULT_CELL,
        source=source,
        rate_profile=page,
        gpio_rate_hz=hz,
        codecs="compressed",
    )

    def manifest(rle):
        return {
            "usb_profile": {
                "buffer_profile": "frame-tail",
                "experimental_rate_pages": build_firmware.enabled_rate_pages(True, rle),
            }
        }

    settings = cases.settings_for(cell, manifest(True))
    assert settings.to_bytes() in c.GPIO8_RLE_CONFIGURATIONS
    assert settings.to_bytes()[:12] == bytes(
        [2, int(source == "synthetic"), 1, 3, 1, page, 0, 8, 1, 0, 12, 0]
    )
    for change in (
        {"adc_policy": 1},
        {"stream_mask": 3},
        {"aux_bank_mode": 1},
        {"checksum_algorithm": 2},
    ):
        with pytest.raises(ValueError):
            replace(settings, **change)
    with pytest.raises(ValueError):
        cases.settings_for(cell, manifest(False))
    for enabled in (False, True):
        with ThingDAQ.simulated(
            protocol_version=3,
            experimental_rates=True,
            gpio8_index=True,
            gpio8_rle=enabled,
        ) as daq:
            caps = daq.get_capabilities(c.RateProfile(page))
            assert len(caps.configurations) == (4 if enabled else 2)
            assert (settings in caps.configurations) == enabled
            if enabled:
                daq.configure(settings)
            else:
                with pytest.raises(ValueError):
                    daq.configure(settings)


def literal(body, runs, count=12):
    import struct
    import zlib

    prefix = struct.pack("<BBHII", 1, 1, 0, count, runs)
    header = struct.pack(
        "<IBBHHBBIIIIIQI",
        0xDEADBEEF,
        3,
        2,
        5,
        44,
        1,
        0,
        60 + len(body),
        12 + len(body),
        131,
        0,
        0,
        0,
        count,
    )
    wire = header + prefix + bytes(body)
    return wire + struct.pack("<I", zlib.adler32(wire))


@pytest.mark.parametrize(
    "body,runs",
    [
        ([0, 0, 1, 12, 0, 2], 2),
        ([6, 0, 1, 6, 0, 1], 2),
        ([255, 255, 1], 1),
        ([5, 0, 1, 8, 0, 2], 2),
        ([5, 0, 1, 6, 0, 2], 2),
        ([6, 0, 1, 6, 0], 2),
        ([12, 0, 1], 2),
        ([3, 0, 1, 3, 0, 2, 3, 0, 3, 3, 0, 4], 4),
    ],
)
def test_bad_records(body, runs):
    from thingdone_daq.protocol_v3 import decode_v3_frame

    from firmware.tools.stream131_rle import independent

    wire = literal(body, runs)
    with pytest.raises(ValueError):
        independent(wire, 0, 0, bytes([1] * 6 + [2] * 6), True)
    with pytest.raises(ValueError):
        decode_v3_frame(wire)


def test_literal_and_corruption():
    from firmware.tools.stream131_rle import independent

    wire = literal([0, 1, 23], 1, 256)
    assert independent(wire, 0, 0, bytes([23]) * 256, True) == (1, 0)
    with pytest.raises(ValueError, match="Adler"):
        independent(wire[:-1] + bytes([wire[-1] ^ 1]), 0, 0, bytes([23]) * 256, True)
    with pytest.raises(ValueError, match="position"):
        independent(wire, 0, 1, bytes([23]) * 256, True)


def test_portable_matrix_and_recovery(tmp_path):
    from firmware.tools import stream131_rle as rle

    exe = tmp_path / "probe"
    rle.compile_probe(exe)
    for page in rle.CLOCKS:
        for name in rle.PATTERNS:
            raw, auto = (rle.trial(exe, page, name, p) for p in (False, True))
            assert raw["logical_bytes"] == 12133 and raw["wire_bytes"] == 12373
            assert raw["source_sha256"] == auto["source_sha256"]
            assert auto["wire_bytes"] <= raw["wire_bytes"]
            if name in ("noise", "run-2", "run-3", "alternating"):
                assert auto["raw_frames"] == 4
            if name == "constant":
                assert auto["wire_bytes"] == 4 * 63
        mixed = rle.trial(exe, page, "constant", True, counts=(4032, 3, 4, 2, 256, 1))
        assert mixed["raw_frames"] == mixed["rle_frames"] == 3
    bursts = rle.sweep(exe)
    assert bursts["physical_bound_seconds"] is None
    assert rle.predicted_seconds(10, 20, None) is None
    assert rle.predicted_seconds(10, 20, 15) == 2
    for recovery in (5376, 43008, 172032):
        rows = [p for p in bursts["points"] if p["recovery_us"] == recovery]
        assert rows[-1]["lost_items"] and not any(p["lost_items"] for p in rows[:-1])
        for n, p in enumerate(rows):
            assert p["dense_frames"] == 2**n
            assert p["high_clock_us"] > 3 * p["dense_us"]
            assert len(p["cycles"]) == 3
            assert all(c["peak_pages"] <= 200 for c in p["cycles"])
        assert rows[0]["cycles"][0]["drain_us"] == 672


def test_lower_clock_and_discontinuous_positions_fail():
    from firmware.tools.stream131_grade import fixture, grade

    case = cases.plan()[0]
    cell = dict(
        cases.DEFAULT_CELL, codecs="compressed", rate_profile=7, gpio_rate_hz=12_000_000
    )
    case.update(
        experiment="rle",
        cell=cell,
        settings_hex=cases.case_settings(cell).to_bytes().hex(),
    )
    evidence = fixture(case, "offline")
    assert grade(case, evidence)["fixture_check"] == "PASS"
    raw = evidence["evidence"][0]["raw"]
    raw["end"]["streams"]["gpio"]["items"] = (
        raw["begin"]["streams"]["gpio"]["items"] + 8_000_000 * case["duration"]
    )
    assert "gpio rate" in grade(case, evidence)["failures"]
    raw["end"]["streams"]["gpio"]["index"] -= 1
    assert "gpio index discontinuity" in grade(case, evidence)["failures"]
    raw["applied_settings_hex"] = (
        cases.case_settings(cases.DEFAULT_CELL).to_bytes().hex()
    )
    assert "applied_settings_hex" in grade(case, evidence)["failures"]


def test_published_matrix_and_report_integrity(tmp_path):
    from copy import deepcopy

    from firmware.tools import stream131_report as report
    from firmware.tools import stream131_rle_report as renderer
    from firmware.tools.stream131_rle import validate_matrix

    saved = cases.load_json_object(report.RESULTS / "rle.json")
    matrix = saved["rle"]["matrix"]
    revision = matrix["revision"]
    cases.write_once(tmp_path / "rle-matrix.json", matrix)
    rebuilt = deepcopy(saved)
    del rebuilt["rle"]
    rebuilt["commands"] = rebuilt["commands"][2:]
    renderer.attach(rebuilt, tmp_path)
    assert rebuilt == saved
    assert report.markdown(rebuilt) == (report.RESULTS / "rle.md").read_text()
    assert rebuilt["recommendation"] == "defer"
    assert not any(r["rankable"] for r in saved["attempts"])
    for change in ("wire", "missing", "clock", "bound", "cycle"):
        bad = deepcopy(matrix)
        if change == "wire":
            bad["rows"][0]["wire_bytes"] -= 1
        elif change == "missing":
            bad["rows"].pop()
        elif change == "clock":
            bad["rows"][0]["hz"] = 12_000_000
        elif change == "bound":
            bad["bursts"]["physical_bound_seconds"] = 1
        else:
            bad["bursts"]["points"][0]["cycles"].pop()
        with pytest.raises(ValueError):
            validate_matrix(bad, revision)
    rebuilt["attempts"].pop()
    with pytest.raises(ValueError, match="missing RLE case"):
        renderer.attach(rebuilt, tmp_path)


@pytest.mark.parametrize("with_matrix", [False, True])
def test_interrupted_rle_report(tmp_path, with_matrix):
    from firmware.tools import stream131_report as report

    saved = cases.load_json_object(report.RESULTS / "rle.json")
    if with_matrix:
        cases.write_once(tmp_path / "rle-matrix.json", saved["rle"]["matrix"])
    case = saved["attempts"][0]["case"]
    attempt = cases.attempt_dir(tmp_path, case)
    job = attempt / "job"
    job.mkdir()
    cases.write_once(job / "start.json", {"test_id": "retained-rle"})
    result = report.collect(tmp_path, "rle")
    (row,) = result["attempts"]
    assert row["case_id"] == case["case_id"]
    assert row["kind"] == "incomplete" and not row["rankable"]
    assert result["recommendation"] == "defer"
    md = report.markdown(result)
    assert "retained-rle" in md and "Missing completed evidence" in md
    assert "UNVERIFIED" in md and "15 planned windows" in md
    if with_matrix:
        assert result["rle"]["matrix"] == saved["rle"]["matrix"]
    else:
        assert result["rle"]["matrix"] is None


def test_partial_rle_schedule_after_first_fixture(tmp_path):
    from firmware.tools import stream131_report as report
    from firmware.tools.stream131_grade import fixture, save_grade

    saved = cases.load_json_object(report.RESULTS / "rle.json")
    case = saved["attempts"][0]["case"]
    attempt = cases.attempt_dir(tmp_path, case)
    summary = fixture(case, "offline")
    cases.write_once(attempt / "fixture.json", summary)
    save_grade(attempt, case, summary)
    result = report.collect(tmp_path, "rle")
    assert result["rle"]["missing_windows"] == 15
    assert result["recommendation"] == "defer"
    assert "600 s soak windows" not in report.markdown(result)
    matrix = saved["rle"]["matrix"]
    matrix["rows"].pop()
    cases.write_once(tmp_path / "rle-matrix.json", matrix)
    with pytest.raises(ValueError, match="incomplete RLE matrix"):
        report.collect(tmp_path, "rle")
