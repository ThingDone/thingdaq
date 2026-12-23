"""Independent register values and deadlines for the offline FlexIO2 probe."""

import json
import subprocess
from fractions import Fraction
from pathlib import Path

import pytest


@pytest.fixture(scope="module")
def evidence(tmp_path_factory):
    exe = tmp_path_factory.mktemp("flexio4") / "plan"
    subprocess.run(
        [
            "g++",
            "-std=c++17",
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-Wconversion",
            "-Wsign-conversion",
            "-pedantic",
            "-fno-exceptions",
            "-fno-rtti",
            "-Ifirmware/src",
            "firmware/tools/stream131_flexio4.cpp",
            "-o",
            exe,
        ],
        cwd=Path(__file__).resolve().parents[2],
        check=True,
    )
    raw = subprocess.check_output([exe])
    assert raw == subprocess.check_output([exe])
    rows = list(map(json.loads, raw.splitlines()))
    assert all(row["hardware"] == "UNVERIFIED" for row in rows)
    return {
        row["requested_hz"] if row["case"] == "matrix" else row["case"]: row
        for row in rows
    }


@pytest.mark.parametrize(
    "mhz,root,cmp,deadline",
    [
        (8, 96, 0x0F05, 96),
        (12, 120, 0x0F04, 80),
        (16, 96, 0x0F02, 48),
        (20, 120, 0x0F02, 48),
        (24, 96, 0x0F01, 32),
    ],
)
def test_exact_clocks_and_parallel_receive(evidence, mhz, root, cmp, deadline):
    row = evidence[mhz * 10**6]
    assert row["cscmr2"] == 3 << 19
    div = row["cs1cdr"]
    pre, post = ((div >> 9) & 7) + 1, ((div >> 25) & 7) + 1
    assert row["root_hz"] == root * 10**6 == Fraction(480_000_000, pre * post)
    assert row["shiftctl0"] == 0x01000002
    assert row["timctl0"] == 0x01400001 and row["timcfg0"] == 0x01003200
    assert row["timcmp0"] == cmp
    half = (cmp & 255) + 1
    assert row["sample_hz"] == row["requested_hz"] == Fraction(row["root_hz"], 2 * half)
    assert row["shifts_per_request"] == 8
    assert row["service_before_root_cycles"] == row["first_store"] == deadline
    assert Fraction(deadline, row["root_hz"]) == Fraction(8, row["requested_hz"])
    assert row["shiftctl3"] == 1 and row["shiftcfg3"] == 3 << 16
    assert row["pins_lsb_first"] == [10, 12, 11, 13] and row["mux"] == 0x14
    assert row["shiftsden"] == 8 and row["chcfg2"] == 0x80000041
    assert row["dma_address"] == 0x401B020C
    assert row["first_sample_lsb"] == 0 and row["samples"] == 16
    assert row["first_cycle"] == half and row["last_cycle"] == 31 * half
    # Walking D10 through D13 gives raw 1,4,2,8. Earliest nibble at bit 0.
    assert row["dma_words"] == [0xC3F08241, 0x96EBD75A]
    assert row["shiftstat"] == 8 and row["after_read"] == 0
    assert row["shifterr"] == 0 and row["stalled_shifterr"] == 8


def test_shared_root_and_sai_fields(evidence):
    row = evidence["reuse"]
    assert not row["change_root"] and row["root_hz"] == 80_000_000
    assert row["cs1cdr"] == 0x02000405 and row["cscmr2"] == 0x180012
    assert row["timcmp0"] == 0x0F04
    row = evidence["preserve"]
    assert row["change_root"] and row["cscmr2"] == 0x180012
    assert row["cs1cdr"] & ~0x0E000E00 == 5


def test_full_low_counter(evidence):
    row = evidence["max_half"]
    assert row["sample_hz"] == 234375 and row["timcmp0"] == 0x0FFF
    assert row["first_cycle"] == 256 and row["first_store"] == 4096


def test_reject_32_without_retuning(evidence):
    for source in (480_000_000, Fraction(480_000_000 * 18, 17)):
        assert (source / Fraction(2 * 32_000_000)).denominator != 1
    row = evidence[32_000_000]
    assert row["rejection"] == "no_exact_divider" and "sample_hz" not in row


@pytest.mark.parametrize(
    "reason,cases",
    [
        ("pin_map", "wrong_order"),
        ("parallel_width", "extra_pins masked serial"),
        ("external_clock", "clock_pin"),
        ("requires_direct_dma", "poll"),
        ("shifter_timer", "serial_rx no_dma bad_timer"),
        ("dma_route", "xbar adc_channel"),
        ("pads_unavailable", "rev_c spi"),
        ("flexio_param", "wrong_instance"),
        ("flexio2_busy", "unowned running fastacc"),
        (
            "stale_or_interrupt",
            "pending gate_pending old_compare loss shift_irq error_irq timer_irq",
        ),
        ("dma_busy", "channel descriptor vector"),
        ("shared_request_busy", "slot request2 request3"),
        ("unverified_clock", "ipg unlocked bypass pll528 test_clock"),
        ("shared_clock_busy", "flexio3_gate flexio3_lease"),
        ("no_exact_divider", "zero near too_slow overclock"),
    ],
)
def test_fail_closed(evidence, reason, cases):
    for case in cases.split():
        row = evidence[case]
        assert row["rejection"] == reason and "dma_words" not in row
