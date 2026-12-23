"""Independent four-lane qualification vectors. All rates are modeled."""

import subprocess
from dataclasses import replace
from fractions import Fraction

import pytest
from thingdone_daq import ThingDAQ
from thingdone_daq._generated import protocol_v3_constants as c
from thingdone_daq.models_v3 import V3Capabilities, V3Status
from thingdone_daq.protocol_v3 import decode_data_payload

from firmware.tools.release140_cases import DEFAULT_CELL, settings_for
from firmware.tools.release140_grade import check_packed

CLOCKS = [(96, 0xF05), (120, 0xF04), (96, 0xF02), (120, 0xF02), (96, 0xF01)]


@pytest.mark.parametrize("flex", [False, True])
def test_page_restart_and_return(flex):
    with ThingDAQ.simulated(
        protocol_version=3, experimental_rates=True, gpio4_packed=True, flexio4=flex
    ) as daq:
        for page, (root, compare) in enumerate(CLOCKS if flex else CLOCKS[:2], 6):
            caps = daq.get_capabilities(c.RateProfile(page))
            assert caps.to_payload()[7] == 0 and caps.gpio_capability == (
                5 if flex else 4
            )
            assert V3Capabilities.from_payload(caps.to_payload()) == replace(
                caps, gpio_capability=0
            )
            bad = bytearray(caps.to_payload())
            bad[7] = 5
            with pytest.raises(ValueError):
                V3Capabilities.from_payload(bad)
            selected = next(
                s
                for s in caps.configurations
                if s.gpio_width_bits == 4 and not s.source
            )
            for change in (
                {"gpio_policy": 1},
                {"stream_mask": 3},
                {"adc_policy": 1},
                {"aux_bank_mode": 1},
                {"cpu_profile": 2},
            ):
                with pytest.raises(ValueError):
                    replace(selected, **change)
            daq.configure(selected)
            for _ in range(2):
                daq.start()
                a, b = daq.read_block(), daq.read_block()
                assert a.first_sample_index == 0 and b.first_sample_index == 4032
                assert b.exact_sample_seconds(-1) == Fraction(
                    8063, (page - 4) * 4000000
                )
                assert tuple(b.pins_by_bit) == (10, 11, 12, 13)
                daq.stop()
                status = daq.status()
                assert V3Status.from_payload(status.to_payload()) == status
                status = daq.get_gpio_capture()
                assert status.active_page == page
                assert status.gpio_capture_root_hz == (root if flex else 24) * 1000000
                assert status.gpio_capture_compare == (compare if flex else 8 - page)
        for mask in (2, 3):
            daq.configure(
                next(
                    s
                    for s in daq.capabilities.configurations
                    if s.stream_mask == mask and s.gpio_width_bits == 8
                )
            )
            daq.start()
            assert daq.read_block().sequence == 0
            daq.stop()
            assert not hasattr(daq.status(), "gpio_capture_id")


def test_packed_padding_and_prefix():
    prefix = bytes.fromhex("030100000300000000000000")

    def decode(data):
        return decode_data_payload(c.FrameKind.GPIO_DATA, data, 3)

    assert decode(prefix + b"\x21\x04").payload == bytes([1, 2, 4])
    for data in (
        prefix + b"\x21\xf4",
        prefix + b"\x21",
        prefix + b"\x21\x04\x00",
        prefix[:-1] + b"\x01\x21\x04",
    ):
        with pytest.raises(ValueError):
            decode(data)


@pytest.mark.parametrize("mask", [1, 2, 21, 26, 31])
def test_independent_mask(mask):
    subprocess.run(
        [
            "g++",
            "-std=c++17",
            "-Ifirmware/src",
            "-fsyntax-only",
            "-x",
            "c++",
            "-DTHINGDAQ_CARRIER_REV_C=0",
            "-DTHINGDAQ_EXPERIMENTAL_COMPOSITE_RATES=1",
            "-DTHINGDAQ_FLEXIO4=1",
            f"-DTHINGDAQ_GPIO4_MASK={mask}",
            "-",
        ],
        input="""#include "v3_settings.h"
using namespace thingdaq;
constexpr bool valid() {
  for (auto rows : {protocol_v3::kGpio4Configurations, protocol_v3::kFlexio4Configurations}) {
    for (unsigned i=0; i<(rows == protocol_v3::kGpio4Configurations ? 4 : 6); ++i) {
      const auto record = settings::record(rows[i]);
      if (settings::boardSupports(record) != bool(THINGDAQ_GPIO4_MASK & (1 << (record[5]-6)))) return false;
    }
  }
  for (const auto &row : protocol_v3::kIndexedConfigurations)
    if (settings::boardSupports(settings::record(row))) return false;
  return true;
}
static_assert(valid());
""",
        text=True,
        check=True,
    )


def test_packed_grader():
    cell = dict(DEFAULT_CELL, width=4)
    assert settings_for(cell).gpio_width_bits == 4
    status = {
        "gpio_capture_id": 5,
        "active_page": 6,
        "encoding": 3,
        "page_mask": 31,
        "gpio_capture_root_hz": 96000000,
        "gpio_capture_compare": 0xF05,
        "gpio_shifter_overflows": 0,
        "gpio_descriptor_errors": 0,
        "gpio_items_produced": 4032,
    }
    raw = {"gpio_capture_id": 5, "gpio_encoding": 3, "stop_tail_items": {"gpio": 0}}
    for key in [None, *status, "gpio_encoding"]:
        failures = []

        def expect(obj, name, expected, failures=failures):
            if obj.get(name) != expected:
                failures.append(name)

        change = {key: status.get(key, 0) + 1} if key else {}
        check_packed({"cell": cell}, raw | change, [status | change], expect, failures)
        assert bool(failures) == bool(key)


def test_reject_auto_carrier():
    from thingdone_daq.models_v3 import V3Carrier
    from thingdone_daq.simulator_v3 import SimulatedV3Device

    with pytest.raises(ValueError, match="bare"):
        SimulatedV3Device(
            experimental_rates=True,
            gpio4_packed=True,
            flexio4=True,
            carrier=V3Carrier(
                c.CarrierMode.AUTO,
                c.CarrierPath.DIRECT,
                c.CarrierProbe.NO_MATCH,
                c.CarrierFault.NONE,
            ),
        )


def test_matched_pipe(tmp_path):
    from statistics import median
    from time import thread_time_ns

    from thingdone_daq.protocol_v3 import V3FrameParser, decode_v3_block

    from firmware.tools.release140_gpio8 import CHUNKS, SIZES, chunks, compile_pipe

    # Literal PSR order and corresponding logical D10/D11/D12/D13 samples.
    expected = (bytes.fromhex("01020408000f050a0c03070b0d0e0609") * 759)[:12133]
    psr = bytes.fromhex("01040208000f030c0a05070d0b0e0609")
    control = {}
    for backend in ("GPIO2_TEST", "FLEXIO4"):
        binary = compile_pipe(tmp_path, backend)
        flex = backend == "FLEXIO4"
        words = bytearray()
        for n in SIZES:
            if flex:
                # Full SHIFTBUF words, then 5 valid high nibbles in the modeled register.
                words.extend(bytes.fromhex("4182f0c35ad7eb96") * (n // 16))
                if n == 37:
                    words.extend(bytes.fromhex("00102408"))
            else:
                for i in range(n):
                    words.extend(bytes([psr[i % 16], 255, 255, 255]))
        assert len(words) // 4 == (1517 if flex else 12133)
        for page in range(6, 11 if flex else 8):
            config = settings_for(
                dict(
                    DEFAULT_CELL,
                    width=4,
                    rate_profile=page,
                    gpio_rate_hz=(page - 4) * 4000000,
                )
            )
            wire = subprocess.check_output([binary], input=config.to_bytes() + words)
            assert len(wire) == 6307
            if not flex:
                control[page] = wire
            elif page < 8:
                assert wire == control[page]
            parser = V3FrameParser()
            frames = [f for part in chunks(wire, CHUNKS) for f in parser.feed(part)]
            position = 0
            for seq, (n, frame) in enumerate(zip(SIZES, frames, strict=True)):
                block = decode_v3_block(frame, config)
                assert block.sequence == seq and block.first_sample_index == position
                assert block.wire_bytes == 60 + (n + 1) // 2
                assert block.payload == expected[position : position + n]
                for bit, pin in enumerate((10, 11, 12, 13)):
                    assert list(block.channel(pin)) == [
                        bool(x & (1 << bit)) for x in block.payload
                    ]
                position += n
                assert block.exact_sample_seconds(-1) == Fraction(
                    position - 1, config.gpio_sample_rate_hz
                )
            assert position == 12133 and frames[-1].payload[-1] == 0
            timings = []
            for _ in range(25):
                start = thread_time_ns()
                for frame in frames:
                    decode_v3_block(frame, config)
                timings.append(thread_time_ns() - start)
            print(
                backend, page, "decode ns/sample", round(median(timings) / position, 2)
            )
