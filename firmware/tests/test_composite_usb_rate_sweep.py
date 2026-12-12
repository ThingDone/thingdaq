"""Rate escalation, control recovery and independent physical evidence."""

from copy import deepcopy

import pytest

from firmware.tools.composite_usb_benchmark import make_plan
from firmware.tools.composite_usb_rate_sweep import (
    capture_checks,
    rate_sweeps,
    reference_patterns,
    run_series,
)


@pytest.mark.parametrize("cells", rate_sweeps(make_plan()).values())
def test_sweep_strata_and_first_failure_recovery(cells):
    cases = list(cells.values())
    rates = [case["gpio_sample_rate_hz"] for case in cases]
    if cases[0]["workload"] == "capacity":
        assert rates == [1_000_000]
        return
    expected = [1_000_000, 2_000_000, 4_000_000]
    if (
        cases[0]["streams"] == "digital-only"
        and cases[0]["gpio_width_bits"] == 8
        and cases[0]["gpio_policy"] == "RAW"
    ):
        expected.append(8_000_000)
    assert rates == expected
    assert (
        len(
            {
                (c["streams"], c["gpio_width_bits"], c["workload"], c["condition"])
                for c in cases
            }
        )
        == 1
    )
    order = []

    def measure(cell, role):
        order.append((cells[cell]["gpio_sample_rate_hz"], role))
        return "UNVERIFIED" if len(order) == 2 else "PASS"

    run_series(cells, measure)
    assert order == [
        (1_000_000, "screen"),
        (2_000_000, "screen"),
        (1_000_000, "recovery"),
    ]


@pytest.mark.parametrize("hz", [1_000_000, 2_000_000, 4_000_000])
def test_independent_values_and_cadence_are_required_for_every_active_stream(hz):
    req = {
        "simulate": False,
        "case": {
            "gpio_sample_rate_hz": hz,
            "streams": "combined",
            "workload": "high-transition",
        },
        "reference_patterns": {"adc": [0], "gpio": [0, 255]},
        "rate_limits": {"cadence_tolerance_ppm": 10000},
    }
    raw = {
        "begin": {"checked": {"adc": 7, "gpio": 17}},
        "end": {
            "checked": {"adc": 14, "gpio": 31},
            "mismatches": {"gpio": 0, "adc": 0},
        },
    }
    metrics = {
        "gpio_device_index_span": 14,
        "adc_device_index_span": 7,
        "gpio_reference_hz": hz,
        "adc_reference_hz": 1_000_000,
        "gpio_device_items_s": hz,
        "adc_device_items_s": 1_000_000,
    }
    assert capture_checks(req, raw, metrics, [])["result"] == "VERIFIED"
    assert (
        capture_checks({**req, "simulate": True}, raw, metrics, [])["result"]
        == "UNVERIFIED"
    )
    assert (
        capture_checks(req, raw, {**metrics, "gpio_reference_hz": None}, [])["result"]
        == "UNVERIFIED"
    )
    assert (
        capture_checks(
            {**req, "reference_patterns": {"gpio": [0, 255]}}, raw, metrics, []
        )["result"]
        == "UNVERIFIED"
    )
    assert (
        capture_checks(req, raw, {**metrics, "gpio_reference_hz": hz // 2}, [])[
            "result"
        ]
        == "FAILED"
    )
    assert (
        capture_checks(req, raw, {**metrics, "gpio_device_index_span": 15}, [])[
            "result"
        ]
        == "UNVERIFIED"
    )
    for stream, nominal in (("adc", 1_000_000), ("gpio", hz)):
        for key in (stream + "_reference_hz", stream + "_device_items_s"):
            assert (
                capture_checks(req, raw, {**metrics, key: None}, [])["result"]
                == "UNVERIFIED"
            )
            for sign in (-1, 1):
                limit = nominal + sign * (nominal // 100)
                assert (
                    capture_checks(req, raw, {**metrics, key: limit}, [])["result"]
                    == "VERIFIED"
                )
                assert (
                    capture_checks(req, raw, {**metrics, key: limit + sign}, [])[
                        "result"
                    ]
                    == "FAILED"
                )
    corrupt = deepcopy(raw)
    corrupt["end"]["mismatches"]["gpio"] = 1
    assert capture_checks(req, corrupt, metrics, [])["result"] == "FAILED"


def test_reference_is_bound_to_request_tuple_and_word_width():
    case = {"streams": "combined", "gpio_width_bits": 8, "v3_settings_hex": "tuple"}
    ref = {
        "request_id": "control",
        "v3_settings_hex": "tuple",
        "periodic_words_from_sample_zero": {"adc": [0x0FFF0FFF], "gpio": [0, 255]},
    }
    assert (
        reference_patterns(ref, case, "control")
        == ref["periodic_words_from_sample_zero"]
    )
    with pytest.raises(ValueError, match="request ID"):
        reference_patterns(ref, case, "recovery")
    with pytest.raises(ValueError, match="invalid adc"):
        reference_patterns(
            {**ref, "periodic_words_from_sample_zero": {"adc": [0x1000]}},
            case,
            "control",
        )
