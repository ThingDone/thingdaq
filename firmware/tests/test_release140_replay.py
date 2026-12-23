"""Independent GPIO8 wire, timing, fault and reporting checks."""

import json
import zlib

import pytest
from thingdone_daq.protocol_v3 import decode_v3_frame

from firmware.tools import release140_replay as replay


def test_wire_examples():
    raw, auto, control = [replay.encode_run(*run) for run in replay.RUNS.values()]
    assert list(map(len, raw)) == list(map(len, control)) == [4092] * 6 + [97]
    assert list(map(len, auto)) == [63, 4092, 72, 4092, 4092, 4092, 66]
    assert auto[0][56:-4] == bytes.fromhex("c00f5a")
    assert auto[1][56:64] == bytes.fromhex("0102040810204080")
    assert auto[2][56:-4] == bytes.fromhex("f00300 f00301 f00302 f00303")
    assert auto[3][56:-4] == raw[3][56:-4]
    assert auto[3][56:65] == bytes.fromhex("000000 010101 020202")
    assert auto[-1][56:-4] == bytes.fromhex("240000 0100ff")


@pytest.mark.parametrize(
    "name,page,period", [("raw", 0, 2), ("adaptive", 0, 2), ("control", 6, 1)]
)
def test_clock_and_splits(name, page, period):
    run_id, config = replay.RUNS[name]
    assert config.rate_profile == page
    frames = replay.encode_run(run_id, config)
    for seq, wire in enumerate(frames):
        assert int.from_bytes(wire[-4:], "little") == zlib.adler32(wire[:-4])
        h = decode_v3_frame(wire).header
        assert (h.sequence, h.first_sample_ticks, h.flags) == (
            seq,
            seq * 4032 * period,
            1 if seq else 5,
        )
    data = b"".join(frames)
    for split in (1, 43, 44, 45, 55, 56, 57, len(frames[0]) - 1, len(frames[0]) + 1):
        result = replay.verify(run_id, config, data, (split, len(data)))
        assert result["samples"] == 24229
        assert result["parser"]["buffered_bytes"] == 0
        assert not any(row["error"] for row in result["frames"])
        assert result["waveform"] == [
            f"D{6 + i:<2} " + ("." * i + "#" + "." * (7 - i)) * 3 for i in range(8)
        ]


def test_valid_checksum_wrong_sample_and_duplicate():
    run = replay.RUNS["adaptive"]
    frames = replay.encode_run(*run)
    wrong = bytearray(frames[1])
    wrong[-5] ^= 1
    wrong[-4:] = zlib.adler32(wrong[:-4]).to_bytes(4, "little")
    frames[1] = wrong
    frames.insert(3, frames[2])
    result = replay.verify(*run, b"".join(frames))
    assert result["parser"]["checksum_errors"] == 0
    assert result["frames"][1]["error"] == "sample mismatch"
    assert result["frames"][3]["error"] == "unexpected sequence 2"


@pytest.mark.parametrize(
    "fault,error",
    [
        ("none", None),
        ("drop", "adaptive seq 3 [12096, 16128): missing frame"),
        ("corrupt", "adaptive seq 3 [12096, 16128): checksum mismatch"),
        ("truncate", "adaptive seq 6 [24192, 24229): incomplete EOF"),
    ],
)
def test_cli(tmp_path, fault, error):
    reports = []
    for dest in (tmp_path / "one", tmp_path / "two"):
        assert replay.main(["--fault", fault, "--output-dir", str(dest)]) == int(
            bool(error)
        )
        data = json.loads((dest / "replay.json").read_text())
        assert (dest / "replay.md").read_text() == replay.markdown(data)
        assert data["errors"] == ([error] if error else [])
        assert data["physical_verdict"] == "UNVERIFIED"
        assert data["new_rates_enabled"] is False
        assert data["offline_verdict"] == ("FAIL" if error else "PASS")
        assert sum(row["faults"] for row in data["comparison"]) == int(bool(error))
        assert [row["saved"] for row in data["comparison"]] == [
            4029,
            0,
            4020,
            0,
            0,
            0,
            31,
        ]
        assert data["projected_raw_MB_per_s"] == {"8": 8.119048, "12": 12.178571}
        parser = data["runs"]["adaptive"]["parser"]
        assert (
            parser["checksum_errors"]
            == parser["resynchronizations"]
            == int(fault == "corrupt")
        )
        assert parser["buffered_bytes"] == (65 if fault == "truncate" else 0)
        assert str(dest) in data.pop("command")
        reports.append(data)
    assert reports[0] == reports[1]
