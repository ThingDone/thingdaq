"""FlexIO2 negotiation, readback, loss and matched word replay."""

from fractions import Fraction

import pytest
from thingdone_daq import ThingDAQ
from thingdone_daq._generated import protocol_v3_constants as c
from thingdone_daq.models_v3 import V3Capabilities, V3Status

from firmware.tools.build_firmware import V3_CONTRACT, enabled_rate_pages
from firmware.tools.stream131_cases import DEFAULT_CELL, plan, settings_for
from firmware.tools.stream131_flexio4 import capture, valid_clock
from firmware.tools.stream131_grade import fixture, grade


@pytest.mark.parametrize("flex,pages", [(False, range(6, 8)), (True, range(6, 11))])
def test_pages(flex, pages):
    with ThingDAQ.simulated(
        protocol_version=3,
        experimental_rates=True,
        gpio8_index=True,
        gpio4_packed=True,
        flexio4=flex,
    ) as daq:
        for page in pages:
            spec = capture(page, flex)
            rate = c.RateProfile(page)
            caps = daq.get_capabilities(rate)
            assert caps.to_payload()[7] == (5 if flex else 4)
            assert caps == V3Capabilities.from_payload(caps.to_payload())
            if page > 7:
                bad = bytearray(caps.to_payload())
                bad[7] = 4
                with pytest.raises(ValueError):
                    V3Capabilities.from_payload(bad)
            daq.configure(
                rate_profile=rate, gpio_width_bits=4, source=c.Source.HARDWARE
            )
            for _ in range(2):
                daq.start()
                a, b = daq.read_block(), daq.read_block()
                assert a.first_sample_index == 0 and b.first_sample_index == 4032
                assert b.exact_sample_seconds(-1) == Fraction(8063, spec["hz"])
                daq.stop()
                status = daq.status()
                assert V3Status.from_payload(status.to_payload()) == status
                assert all(getattr(status, k) == v for k, v in spec["clock"].items())
                assert (
                    status.gpio_shifter_overflows == status.gpio_descriptor_errors == 0
                )
        if not flex:
            with pytest.raises(ValueError):
                capture(8, False)


@pytest.mark.parametrize(
    "page,flex", [(6, False), (7, False), *((p, True) for p in range(6, 11))]
)
def test_matched_grade(page, flex):
    key = "flexio4_research" if flex else "gpio4_research"
    flags = ["--gpio8-index", "--gpio4-packed", "--carrier", "bare"]
    if flex:
        flags.append("--flexio4")
    manifest = {
        "target": {"carrier": "bare"},
        "usb_profile": {
            "buffer_profile": "frame-tail",
            "experimental_rate_pages": enabled_rate_pages(True, flex),
            key: V3_CONTRACT[key],
            "research_flags": flags,
        },
    }
    spec = capture(page, flex)
    cell = dict(DEFAULT_CELL, width=4, rate_profile=page, gpio_rate_hz=spec["hz"])
    settings = settings_for(cell, manifest)
    assert settings.stream_mask == 2 and settings.aux_bank_mode == 0
    case = dict(
        plan()[0],
        experiment="flexio4",
        cell=cell,
        capture=spec,
        settings_hex=settings.to_bytes().hex(),
    )
    summary = fixture(case, "test")
    result = grade(case, summary)
    assert result["fixture_check"] == "PASS" and not result["rankable"]
    assert result["metrics"]["raw_dma_MB_s"] == pytest.approx(
        spec["hz"] * (0.5 if flex else 4) / 1e6
    )
    raw = summary["evidence"][0]["raw"]
    for key in (*spec["clock"], "gpio_shifter_overflows", "gpio_descriptor_errors"):
        raw["final_status"][key] += 1
        assert grade(case, summary)["fixture_check"] == "FAIL"
        raw["final_status"][key] -= 1
    raw["gpio4_profile"]["backend"] = "wrong"
    assert grade(case, summary)["fixture_check"] == "FAIL"


def test_existing_root():
    spec = capture(6, True)
    for root, cmp, valid in [
        (80_000_000, 0xF04, True),
        (80_000_001, 0xF04, False),
        (144_000_000, 0xF08, False),
        (112_000_000, 0xF06, False),
    ]:
        assert (
            valid_clock(
                dict(
                    spec["clock"], gpio_capture_root_hz=root, gpio_capture_compare=cmp
                ),
                spec,
            )
            == valid
        )
