"""Independent position, loss and admission checks for the opt-in GPIO8 page."""

import hashlib
from dataclasses import replace
from fractions import Fraction
from time import monotonic, sleep

import pytest
from thingdone_daq import DeviceCommandError, HostQueueLoss, ThingDAQ
from thingdone_daq.models import StreamGap
from thingdone_daq.models_v3 import V3Rate, V3Settings
from thingdone_daq.protocol_v3 import (
    V3FrameParser,
    decode_v3_block,
    decode_v3_frame,
    encode_gpio_payload,
    encode_v3_frame,
)

from firmware.tools import stream131 as lab

c = lab.v3
PAGE = c.RateProfile.GPIO8_INDEX_12MHZ
SETTINGS = V3Settings.from_bytes(
    bytes.fromhex("020101030107000800000c0040420f00001bb700")
)


def block(seq, index, data):
    payload = encode_gpio_payload(data, width_bits=8, policy=c.GpioPolicy.RAW)
    wire = encode_v3_frame(
        c.FrameKind.GPIO_DATA,
        payload,
        flags=c.FrameFlag.SYNTHETIC,
        run_id=4,
        sequence=seq,
        first_sample_ticks=index,
        item_count=len(data),
    )
    return decode_v3_block(decode_v3_frame(wire), SETTINGS)


def test_rates_and_public_identity():
    # Preserve the pre-epoch public codec vector separately from the START replay.
    first = decode_v3_frame(lab.wire_frame(0))
    historical = encode_v3_frame(
        first.header.kind,
        first.payload,
        flags=c.FrameFlag.SYNTHETIC,
        run_id=first.header.run_id,
        sequence=first.header.sequence,
        first_sample_ticks=first.header.first_sample_ticks,
        item_count=first.header.item_count,
    )
    assert (
        hashlib.sha256(historical).hexdigest()
        == "b4b631a226881d08c2073a6961602452e94005aae4737cf86bd7788e6711d3a6"
    )
    for hz, load, cycles, deadline in [(8000000, 2, 75, 504), (12000000, 1, 50, 336)]:
        row = lab.gpio8_budget(hz)
        assert (row["ldval"], row["cycles_per_sample"], row["frame_deadline_us"]) == (
            load,
            cycles,
            deadline,
        )
        assert Fraction(row["protocol_bytes_s"]) == Fraction(hz * 4092, 4032)
        assert row["raw_dma_bytes_s"] == 4 * hz
        assert lab.simulate_gpio8(hz)["end_index"] == 12133
    for hz in (0, 1, 4000000, 12000001, 16000000, 24000000):
        assert lab.gpio8_budget(hz)["reason"]
        with pytest.raises(ValueError):
            lab.simulate_gpio8(hz)


def test_closed_page_and_wire():
    for changes in (
        {"wire_version": 2},
        {"gpio_width_bits": 16},
        {"stream_mask": 3},
        {"gpio_policy": 1, "adc_policy": 1},
        {"gpio_sample_rate_hz": 8000000},
        {"cpu_profile": 2},
    ):
        with pytest.raises(ValueError):
            replace(SETTINGS, **changes)
    info = bytearray(V3Rate.for_profile(PAGE).to_bytes())
    assert info[:2] == b"\x07\x01"
    info[1] = 0
    with pytest.raises(ValueError):
        V3Rate.from_bytes(info)
    for pos in (4, 60):
        wire = bytearray(lab.wire_frame(0))
        wire[pos] ^= 1
        parser = V3FrameParser()
        assert not parser.feed(wire)
        assert parser.counters.corruption_events


def test_sample_positions_and_variable_loss():
    base = 7200000001
    a = block(0xFFFFFFFF, base, b"xyz")
    b = block(0, base + 3, b"12")
    d = block(2, base + 42, b"z")
    assert a.first_time_seconds == Fraction(base, 12000000)
    assert a.sample_period_seconds == Fraction(1, 12000000)
    assert a.first_sample_ticks is None
    assert a.sample_seconds(1) == float(Fraction(base + 1, 12000000))
    for name in (
        "sample_period_ticks",
        "timestamp_hz",
        "t0_ticks",
        "end_tick_exclusive",
    ):
        with pytest.raises(ValueError):
            getattr(a, name)
    assert StreamGap.between(a, b) is None
    gap = StreamGap.between(b, d)
    assert (gap.missing_frames, gap.missing_items) == (1, 37)
    assert gap.item_period_seconds == a.sample_period_seconds
    with pytest.raises(ValueError):
        _ = gap.missing_duration_ticks
    loss = HostQueueLoss.from_block(a).merged_with(HostQueueLoss.from_block(b))
    assert (
        loss.dropped_items == 5 and loss.item_period_seconds == a.sample_period_seconds
    )
    with pytest.raises(ValueError):
        block(3, 2**64 - 1, b"x")


def test_missed_request_is_invisible_without_reference():
    # Hardware consumed only four of five independently paced pin states.
    a = block(0, 0, b"\x01\x02")
    b = block(1, 2, b"\x08\x10")
    assert StreamGap.between(a, b) is None
    assert a.payload + b.payload != bytes(1 << i for i in range(4))


def test_page_negotiation_eviction_and_restart():
    with (
        ThingDAQ.simulated(protocol_version=3, experimental_rates=True) as release,
        pytest.raises(DeviceCommandError),
    ):
        release.get_capabilities(PAGE)
    with ThingDAQ.simulated(
        protocol_version=3,
        experimental_rates=True,
        gpio8_index=True,
        max_buffered_blocks=1,
        stream_interval=0.001,
    ) as daq:
        with pytest.raises(ValueError):
            daq.configure(SETTINGS)
        page = daq.get_capabilities(PAGE)
        assert len(page.configurations) == 2
        daq.configure(SETTINGS)
        daq.start()
        for _ in range(6):
            daq.transport.request_stream_frame()
        deadline = monotonic() + 2
        while daq.reader_counters.host_block_queue_drops < 3 and monotonic() < deadline:
            sleep(0.002)
        loss = daq.read_block()
        assert isinstance(loss, HostQueueLoss) and loss.dropped_blocks >= 3
        assert loss.item_period_seconds == Fraction(1, 12000000)
        assert loss.dropped_items == loss.indexed_span.end
        assert loss.end_sample_ticks is loss.first_sample_ticks is None
        daq.stop()
        daq.start()
        first = daq.read_block()
        assert first.sequence == first.first_sample_index == 0
        daq.stop()


def test_soak_grades_indices_independently_and_preserves_hashes(tmp_path):
    from firmware.tools import stream131_cases as cases
    from firmware.tools import stream131_report as report
    from firmware.tools.stream131_grade import fixture, grade, save_grade

    case = cases.plan()[0]
    case.pop("case_id")
    case.update(
        experiment="gpio8",
        duration=600,
        cell=dict(cases.DEFAULT_CELL, rate_profile=7, gpio_rate_hz=12000000),
        settings_hex=replace(SETTINGS, source=c.Source.HARDWARE).to_bytes().hex(),
        memory={
            "ram1": {"code_bytes": 32100, "free_for_locals_bytes": 32832},
            "ram2": {"free_for_heap_bytes": 4128},
        },
        irq_bytes=236,
    )
    case["case_id"] = cases.fingerprint(case)
    path = cases.attempt_dir(tmp_path, case)
    summary = fixture(case, "offline")
    cases.write_once(path / "fixture.json", summary)
    record = save_grade(path, case, summary)
    assert record["metrics"]["gpio_index_span"] == 7200000000
    assert record["fixture_check"] == "PASS" and not record["rankable"]
    result = report.collect(tmp_path, "gpio8")
    assert result["gpio8"]["delivery_lower_bound_hz"] is None
    assert "Physical ceiling UNVERIFIED" in report.markdown(result)
    raw = summary["evidence"][0]["raw"]
    assert raw["end"]["streams"]["gpio"]["tick"] is None
    raw["end"]["streams"]["gpio"]["index"] -= 1
    assert grade(case, summary)["fixture_check"] == "FAIL"
    (path / "fixture.json").write_text("{}")
    with pytest.raises((KeyError, ValueError)):
        report.collect(tmp_path, "gpio8")
