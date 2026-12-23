"""Independent position, loss and admission checks for the opt-in GPIO8 page."""

import struct
import subprocess
from dataclasses import replace
from fractions import Fraction
from time import monotonic, sleep

import pytest
from thingdone_daq import DeviceCommandError, HostQueueLoss, ThingDAQ
from thingdone_daq._generated import protocol_v3_constants as c
from thingdone_daq.models import StreamGap
from thingdone_daq.models_v3 import V3Rate, V3Settings
from thingdone_daq.protocol_v3 import (
    decode_data_payload,
    decode_v3_block,
    decode_v3_frame,
    encode_gpio_payload,
    encode_v3_frame,
)

from firmware.tools import build_firmware as builds
from firmware.tools import release140_gpio8 as model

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


def test_wire_oracle_and_bounded_service(tmp_path):
    result = model.run(tmp_path)
    for page, period, demand in [("6", 504, 8119048), ("7", 336, 12178571)]:
        row = result["pages"][page]
        assert (
            row["period_us"] == period and round(row["raw_bytes_per_second"]) == demand
        )
        assert len(row["RAW"]) == len(row["RLE_AUTO"]) == 10
        for raw in row["RAW"].values():
            assert raw == {"wire_bytes": 12373, "samples": 12133, "codecs": ["RAW"] * 4}
        adaptive = row["RLE_AUTO"]
        assert adaptive["constant"] == {
            "wire_bytes": 252,
            "samples": 12133,
            "codecs": ["GPIO_RLE"] * 4,
        }
        for name in ("run-2", "run-3", "alternating", "walking", "noise"):
            assert adaptive[name]["wire_bytes"] == 12373
        for name in ("run-4", "run-32", "sparse", "last-edge"):
            assert adaptive[name]["codecs"] == ["GPIO_RLE"] * 4
        ok, overflow = row["virtual_service"]
        assert ok["dropped_samples"] == 0 and ok["queue_high_water"] == 17
        assert ok["recovery_periods"] == [18] * 3
        assert overflow["queue_high_water"] == overflow["capacity"]
        assert overflow["recovery_periods"] == [None] * 3
        assert overflow["dropped_samples"] > 0 and overflow["resource_drops"] > 0
        for trial in (ok, overflow):
            assert (
                trial["wire_bytes"]
                == 4092 * trial["raw_frames"] + 63 * trial["rle_frames"]
            )


@pytest.mark.parametrize(
    "runs", [((0, 2), (10, 1)), ((65535, 1),), ((5, 1), (5, 1)), ((9, 1),)]
)
def test_invalid_runs(runs):
    prefix = struct.pack(
        c.DATA_PREFIX_STRUCT_FORMAT, c.Encoding.GPIO_RLE, 1, 0, 10, len(runs)
    )
    with pytest.raises(ValueError):
        decode_data_payload(
            c.FrameKind.GPIO_DATA,
            prefix + b"".join(struct.pack("<HB", *run) for run in runs),
            10,
        )


def test_exact_index_tuple():
    for changes in (
        {"stream_mask": 3},
        {"gpio_width_bits": 16},
        {"adc_policy": 1},
        {"aux_bank_mode": 1},
        {"gpio_sample_rate_hz": 8000000},
        {"cpu_profile": 2},
    ):
        with pytest.raises(ValueError):
            replace(SETTINGS, **changes)
    info = bytearray(V3Rate.for_profile(PAGE).to_bytes())
    assert info[:4] == bytes([7, 0, 0, 0])
    info[1] = 1
    with pytest.raises(ValueError):
        V3Rate.from_bytes(info)


@pytest.mark.parametrize("mask", range(8))
def test_policy_subsets_and_page_switches(mask):
    flags = {name: bool(mask & (1 << i)) for i, name in enumerate(builds.GPIO_FLAGS)}
    manifest = builds.enabled_rate_pages(*flags.values())
    # Compile the actual firmware lookup for each independent flag subset.
    subprocess.run(
        [
            "g++",
            "-std=c++17",
            "-x",
            "c++",
            "-fsyntax-only",
            "-",
            "-I" + str(builds.REPOSITORY_ROOT / "firmware/src"),
            "-DTHINGDAQ_EXPERIMENTAL_COMPOSITE_RATES=1",
            "-DTHINGDAQ_EXPERIMENT_CPU_HZ=600000000U",
            *(
                f"-DTHINGDAQ_{name.upper()}={int(value)}"
                for name, value in flags.items()
            ),
        ],
        input="""#include "v3_settings.h"
using namespace thingdaq;
constexpr bool exactPolicies() {
  for (const auto &row : protocol_v3::kGpio8Configurations)
    if (settings::boardSupports(settings::record(row)) !=
        (!row[protocol_v3::kSettingsGpioPolicyOffset] || THINGDAQ_GPIO8_RLE)) return false;
  for (const auto &row : protocol_v3::kIndexedConfigurations)
    if (settings::boardSupports(settings::record(row)) !=
        (row[protocol_v3::kSettingsGpioPolicyOffset] ? THINGDAQ_GPIO12_RLE : THINGDAQ_GPIO8_INDEX)) return false;
  return true;
}
static_assert(exactPolicies());
""",
        text=True,
        check=True,
    )

    with ThingDAQ.simulated(
        protocol_version=3, experimental_rates=True, **flags
    ) as daq:
        for page in (6, 7, 6, 4):
            if page == 7 and not mask & 5:
                with pytest.raises(DeviceCommandError):
                    daq.get_capabilities(PAGE)
                continue
            caps = daq.get_capabilities(c.RateProfile(page))
            if page != 4:
                expected = (["RAW"] if page == 6 or mask & 1 else []) + (
                    ["RLE_AUTO"] if mask & (2 if page == 6 else 4) else []
                )
                assert (
                    manifest.get("gpio8_policies", {"6": ["RAW"]})[str(page)]
                    == expected
                )
                assert caps.defaults.gpio_policy.name == expected[0]
                assert len(caps.configurations) == 2 * len(expected)
                assert {s.gpio_policy.name for s in caps.configurations} == set(
                    expected
                )
            daq.configure(caps.configurations[-1])
            daq.start()
            first = daq.read_block()
            assert first.first_position == first.sequence == 0
            daq.stop()
