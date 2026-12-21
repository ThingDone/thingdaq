"""Independent GPIO4 byte, time, negotiation and paired-campaign checks."""

import struct
import zlib
from dataclasses import replace
from fractions import Fraction

import pytest
from thingdone_daq import ThingDAQ
from thingdone_daq.models import StreamGap
from thingdone_daq.models_v3 import V3Capabilities, V3Settings
from thingdone_daq.protocol_v3 import (
    V3FrameParser,
    decode_data_payload,
    decode_v3_block,
    decode_v3_frame,
    encode_gpio_payload,
    encode_v3_frame,
)

from firmware.tools.build_firmware import V3_CONTRACT, enabled_rate_pages
from firmware.tools.stream131 import v3 as c
from firmware.tools.stream131_cases import DEFAULT_CELL, plan, settings_for
from firmware.tools.stream131_gpio4 import compare, compile_probe
from firmware.tools.stream131_grade import fixture, grade

SETTINGS = V3Settings.from_bytes(
    bytes.fromhex("020101030107000400000c0040420f00001bb700")
)
KIND = c.FrameKind.GPIO_DATA
ODD = bytes.fromhex("03 01 0000 03000000 00000000 42 0f")


def wire(seq=0, index=0):
    return encode_v3_frame(
        KIND,
        ODD,
        flags=c.FrameFlag.SYNTHETIC,
        run_id=17,
        sequence=seq,
        first_sample_ticks=index,
        item_count=3,
    )


def test_all_pairs_and_walk():
    for i in range(256):
        pair = bytes((i % 16, i // 16))
        expected = struct.pack("<BBHII", 3, 1, 0, 2, 0) + bytes([i])
        assert (
            encode_gpio_payload(pair, width_bits=4, policy=c.GpioPolicy.RAW) == expected
        )
        assert decode_data_payload(KIND, expected, 2).payload == pair
    assert encode_gpio_payload([2, 4, 15], width_bits=4, policy=c.GpioPolicy.RAW) == ODD
    block = decode_v3_block(decode_v3_frame(wire()), SETTINGS)
    assert block.pins_by_bit == (10, 11, 12, 13)
    assert block.channel(11)[:] == (True, False, True)
    assert block.channel(12)[:] == (False, True, True)
    for pin in (6, 7, 8, 9, 14, 16):
        with pytest.raises(ValueError):
            block.channel(pin)
    for data in (ODD[:-1], ODD + b"x", ODD[:-1] + b"\xff", ODD[:1] + b"\x02" + ODD[2:]):
        with pytest.raises(ValueError):
            decode_data_payload(KIND, data, 3)
    for count in (0, 2, 4, 4033):
        with pytest.raises(ValueError):
            decode_data_payload(KIND, ODD, count)
    for values in ([16], [-1], [], [0] * 4033):
        with pytest.raises(ValueError):
            encode_gpio_payload(values, width_bits=4, policy=c.GpioPolicy.RAW)
    with pytest.raises(ValueError):
        decode_v3_block(decode_v3_frame(wire()), replace(SETTINGS, gpio_width_bits=8))


def test_partial_checksum_sequence_and_long_index():
    start = 2**55 + 1
    data = wire(0xFFFFFFFF, start)
    assert int.from_bytes(data[-4:], "little") == zlib.adler32(data[:-4])
    parser = V3FrameParser()
    frames = [f for b in data for f in parser.feed(bytes([b]))]
    a = decode_v3_block(frames[0], SETTINGS)
    assert a.exact_sample_seconds(2) == Fraction(start + 2, 12000000)
    bad = bytearray(wire(0, start + 3))
    bad[56] ^= 1
    assert not parser.feed(bad)
    b = decode_v3_block(parser.feed(wire(1, start + 6))[0], SETTINGS)
    assert parser.counters.checksum_errors == 1
    gap = StreamGap.between(a, b)
    assert (gap.missing_frames, gap.missing_items) == (1, 3)


def test_numpy():
    pytest.importorskip("numpy")
    view = decode_v3_block(decode_v3_frame(wire(1, 2**55)), SETTINGS).as_numpy()
    assert view.samples.tolist() == [2, 4, 15]
    assert view.sample_indices().tolist() == [2**55 + i for i in range(3)]
    assert view.channel(11).values.tolist() == [True, False, True]
    with pytest.raises(ValueError):
        view.channel(9)


@pytest.mark.parametrize("page", [6, 7])
def test_negotiation_and_restart(page):
    rate = c.RateProfile(page)
    with (
        ThingDAQ.simulated(
            protocol_version=3, experimental_rates=True, gpio8_index=True
        ) as stock,
        pytest.raises(ValueError),
    ):
        stock.get_capabilities(rate).select_settings(gpio_width_bits=4)
    with ThingDAQ.simulated(
        protocol_version=3, experimental_rates=True, gpio8_index=True, gpio4_packed=True
    ) as daq:
        caps = daq.get_capabilities(rate)
        assert caps.gpio4_profile["pins"] == (10, 11, 12, 13)
        bad = bytearray(caps.to_payload())
        bad[7] = 0
        with pytest.raises(ValueError):
            V3Capabilities.from_payload(bad)
        daq.configure(rate_profile=rate, gpio_width_bits=4, source=c.Source.SYNTHETIC)
        for _ in range(2):
            daq.start()
            a = daq.read_block()
            assert a.first_sample_index == a.sequence == 0
            assert a.item_count == 4032 and a.wire_bytes == 2076
            assert daq.read_block().payload == bytes([10, 5]) * 2016
            daq.stop()


def test_worker_grade():
    m = {
        "target": {"carrier": "bare"},
        "usb_profile": {
            "buffer_profile": "frame-tail",
            "experimental_rate_pages": enabled_rate_pages(True),
            "gpio4_research": V3_CONTRACT["gpio4_research"],
            "research_flags": ["--gpio8-index", "--gpio4-packed", "--carrier", "bare"],
        },
    }
    cell = dict(DEFAULT_CELL, width=4)
    settings = settings_for(cell, m)
    for changes in (
        {"codecs": "compressed"},
        {"streams": "combined"},
        {"rate_profile": 7},
    ):
        with pytest.raises(ValueError):
            settings_for(dict(cell, **changes), m)
    del m["usb_profile"]["gpio4_research"]
    with pytest.raises(ValueError):
        settings_for(cell, m)
    case = dict(
        plan()[0], experiment="gpio4", cell=cell, settings_hex=settings.to_bytes().hex()
    )
    summary = fixture(case, "test")
    result = grade(case, summary)
    assert result["fixture_check"] == "PASS" and not result["rankable"]
    raw = summary["evidence"][0]["raw"]
    raw["end"]["wire_bytes"] += 1
    assert "GPIO wire geometry" in grade(case, summary)["failures"]


def test_portable_projection_and_memory(tmp_path):
    exe = tmp_path / "probe"
    compile_probe(exe)
    from firmware.tools.experiment_evidence import validate_content_policy
    from firmware.tools.stream131_gpio4 import report_pairs, validate_pairs

    rows = []
    for page, hz in [(6, 8000000), (7, 12000000)]:
        wide, narrow = compare(exe, page, hz)
        assert wide["wire_bytes"] == 3 * 4092 and narrow["wire_bytes"] == 3 * 2076
        rows.extend([wide, narrow])
        assert narrow["decode_peak_bytes"] < 65536
        assert wide["dma_bytes_s"] == narrow["dma_bytes_s"] == 4 * hz
    replay = {"seed": 1221, "revision": "test", "kind": "synthetic", "rows": rows}
    published = report_pairs(replay, "test")
    validate_content_policy(published)
    assert all(row["snapshot_count"] == 12096 for row in published["rows"])
    assert rows[0]["samples"] == 12096
    rows[-1]["wire_sha256"] = "0" * 64
    with pytest.raises(ValueError):
        validate_pairs(replay, "test")
