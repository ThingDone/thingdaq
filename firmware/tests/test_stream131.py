"""Independent GPIO masks, frame geometry and loss oracles for offline replay."""

import json
import zlib
from datetime import date

import pytest
from thingdone_daq.protocol_v3 import decode_v3_block, decode_v3_frame

from firmware.tools import stream131 as stream


def test_page_six_literal_masks_and_noise():
    assert (
        stream.SETTINGS.to_bytes().hex() == "020101030106000800000c0040420f0000127a00"
    )
    assert stream.SETTINGS.to_bytes() in stream.v3.EXPERIMENTAL_CONFIGURATIONS
    block = decode_v3_block(decode_v3_frame(stream.wire_frame(0)), stream.SETTINGS)
    assert block.payload[:24] == bytes.fromhex(
        "01 02 04 08 10 20 40 80 00 ff 00 ff 00 ff 00 ff 77 57 2e 0f c2 fa 6c f9"
    )
    lanes = stream.waveform(list(block.payload[:8])).splitlines()
    for bit, pin in enumerate(range(6, 14)):
        levels = tuple(block.channel(pin))[:8]
        assert levels == tuple(i == bit for i in range(8))
        assert lanes[bit].split() == [f"D{pin}", "_" * bit + "‾" + "_" * (7 - bit)]


@pytest.mark.parametrize(
    "seq,start,count", [(0, 0, 4032), (1, 4032, 4032), (2, 8064, 4032), (3, 12096, 37)]
)
def test_raw_frames_and_clock(seq, start, count):
    wire = stream.wire_frame(seq)
    assert len(wire) == 44 + 12 + count + 4
    assert int.from_bytes(wire[-4:], "little") == zlib.adler32(wire[:-4])
    block = decode_v3_block(decode_v3_frame(wire), stream.SETTINGS)
    assert (block.run_id, block.sequence, int(block.flags)) == (131, seq, 1)
    assert block.item_count == count
    assert block.timestamp_hz == 8_000_000
    assert block.sample_period_ticks == 1
    assert block.sample_ticks(0) == start
    assert block.sample_ticks(-1) == start + count - 1
    assert block.end_tick_exclusive == start + count


@pytest.mark.parametrize(
    "sizes", [(1,), (43, 1, 12, 4032, 3, 1), (4093,), (16384,), stream.CHUNKS]
)
def test_read_boundaries(sizes):
    result = stream.replay(sizes=sizes)
    assert result["verdict"] == "OFFLINE_PASS"
    assert result["hardware_verdict"] == "UNVERIFIED"
    assert (
        result["samples"] == result["expected_samples"] == result["end_tick"] == 12133
    )
    assert result["parser"]["bytes_received"] == 12373
    assert result["overhead_bytes"] == 240
    assert result["parser"]["frames_decoded"] == 4
    assert result["parser"]["high_water_mark"] <= stream.v3.MAX_DATA_FRAME_BYTES + 3
    assert result["gaps"] == result["errors"] == []


class WrongEpoch(AssertionError):
    """Replay generates or expects a synthetic first frame without EPOCH_START."""


@pytest.mark.xfail(
    strict=True, raises=WrongEpoch, reason="P9: missing first-frame epoch"
)
def test_replay_epoch_flags():
    flags = [int(decode_v3_frame(w).header.flags) for w in stream.transmitted("none")]
    if flags == [1, 1, 1, 1]:
        raise WrongEpoch(flags)
    assert flags == [5, 1, 1, 1]  # SYNTHETIC throughout, EPOCH_START only once.


@pytest.mark.parametrize("epoch", [True, False])
@pytest.mark.xfail(
    strict=True, raises=WrongEpoch, reason="P9: inverted replay epoch check"
)
def test_replay_epoch_validation(monkeypatch, epoch):
    frames = list(stream.transmitted("none"))
    first = decode_v3_frame(frames[0])
    h = first.header
    frames[0] = stream.encode_v3_frame(
        h.kind,
        first.payload,
        flags=5 if epoch else 1,
        run_id=h.run_id,
        sequence=h.sequence,
        first_sample_ticks=h.first_sample_ticks,
        item_count=h.item_count,
    )
    monkeypatch.setattr(stream, "transmitted", lambda fault: iter(frames))
    result = stream.replay()
    assert result["parser"]["checksum_errors"] == 0
    assert result["samples"] == 12133 and result["hardware_verdict"] == "UNVERIFIED"
    actual = result["verdict"], result["errors"]
    clean = ("OFFLINE_PASS", [])
    invalid = ("OFFLINE_FAIL", ["metadata at sequence 0"])
    if actual == (invalid if epoch else clean):
        raise WrongEpoch(epoch, actual)
    assert actual == (clean if epoch else invalid)


def test_full_frame_wire_budget():
    rows = stream.budgets()
    assert [row["rate_msps"] for row in rows] == [8, 12, 16, 24]
    for row in rows:
        assert (row["wire_bytes"], row["samples"], row["overhead_bytes"]) == (
            4092,
            4032,
            60,
        )
        assert row["wire_MB_s"] == pytest.approx(row["rate_msps"] * 4092 / 4032)
        assert row["basis"] == ("replay" if row["rate_msps"] == 8 else "projection")


@pytest.mark.parametrize(
    "fault,wire,checksum,discarded,residual,seq,start,stop",
    [
        ("drop", 8281, 0, 0, 0, 1, 4032, 8064),
        ("corrupt", 12373, 1, 4092, 0, 1, 4032, 8064),
        ("truncate", 12369, 0, 0, 93, 3, 12096, 12133),
    ],
)
def test_loss_at_resync_or_eof(
    tmp_path, capsys, fault, wire, checksum, discarded, residual, seq, start, stop
):
    assert stream.main(["replay", "--fault", fault, "--output-dir", str(tmp_path)]) == 1
    result = json.loads((tmp_path / "replay.json").read_text())
    assert result["fault"] == fault
    assert result["verdict"] == "OFFLINE_FAIL"
    assert result["hardware_verdict"] == "UNVERIFIED"
    assert result["gaps"] == [
        {
            "sequence": seq,
            "start": start,
            "stop": stop,
            "missing_frames": 1,
            "missing_samples": stop - start,
        }
    ]
    assert f"Sequence {seq}, samples [{start}, {stop})" in capsys.readouterr().out
    assert result["samples"] == 12133 - (stop - start)
    counters = result["parser"]
    assert counters["frames_decoded"] == 3
    assert counters["bytes_received"] == wire
    assert counters["checksum_errors"] == counters["corruption_events"] == checksum
    assert counters["resynchronizations"] == checksum
    assert counters["bytes_discarded"] == discarded
    assert counters["buffered_bytes"] == residual


@pytest.mark.parametrize("offset,reason", [(32, "metadata"), (56 + 4000, "values")])
def test_valid_checksum_cannot_hide_wrong_tick_or_value(monkeypatch, offset, reason):
    original = stream.wire_frame

    def changed(seq):
        wire = bytearray(original(seq))
        if seq == 2:
            wire[offset] ^= 1
            wire[-4:] = zlib.adler32(wire[:-4]).to_bytes(4, "little")
        return bytes(wire)

    monkeypatch.setattr(stream, "wire_frame", changed)
    result = stream.replay()
    assert result["parser"]["checksum_errors"] == 0
    assert result["verdict"] == "OFFLINE_FAIL"
    assert f"{reason} at sequence 2" in result["errors"]
    if reason == "metadata":
        assert "overlap at sequence 3, ticks [12096, 12097)" in result["errors"]
        assert [gap["missing_samples"] for gap in result["gaps"]] == [1]
        assert result["gaps"][0]["missing_frames"] == 0


def test_clean_cli_reproducibility(tmp_path, capsys):
    def run():
        assert stream.main(["replay", "--output-dir", str(tmp_path)]) == 0
        return (
            capsys.readouterr().out,
            (tmp_path / "replay.json").read_bytes(),
            (tmp_path / "replay.md").read_bytes(),
        )

    trace, raw, md = run()
    assert run() == (trace, raw, md)
    report = json.loads(raw)
    assert report["verdict"] == "OFFLINE_PASS"
    assert report["hardware_verdict"] == "UNVERIFIED"
    assert report["mode"] == "replay" and report["fault"] == "none"
    assert report["seed"] == 1221
    assert len(report["source_sha"]) == 40
    assert date.fromisoformat(report["created"])
    text = md.decode()
    assert trace in text
    assert text.startswith("---\ntype: report\n")
    for key in ("source_sha", "settings_hex", "command", "created"):
        assert report[key] in text
    for name in ("protocol-v3", "gpio8-8msps-20261209"):
        assert f"'[[{name}]]'" in text and text.count(f"[[{name}]]") == 2
    assert "8.119" in trace and trace.count("projection") == 3
    assert "18.18 MB/s was unpaced synthetic payload only" in trace
