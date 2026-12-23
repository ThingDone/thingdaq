"""Public layout metadata, wire accounting and short writes through runtime."""

from __future__ import annotations

import subprocess

import pytest
from test_firmware_runtime import COMPILE_SOURCES, FIRMWARE_SOURCE, REPOSITORY_ROOT
from thingdone_daq._generated import protocol_v3_constants as c
from thingdone_daq.models_v3 import decode_v3_response
from thingdone_daq.protocol_v3 import V3FrameParser


@pytest.fixture(
    scope="module",
    params=[
        (450, False),
        (600, False),
        (600, True),
        (600, "indexed"),
        (600, "rle"),
        (600, "flexio4"),
    ],
)
def runtime_binary(request, tmp_path_factory):
    output = tmp_path_factory.mktemp("v3-layout") / "runtime"
    cpu, experimental = request.param
    flags = [
        f"-DTHINGDAQ_EXPERIMENTAL_COMPOSITE_RATES={int(bool(experimental))}",
        f"-DTHINGDAQ_GPIO8_INDEX={int(experimental in ('indexed', 'rle'))}",
        f"-DTHINGDAQ_GPIO8_RLE={int(experimental == 'rle')}",
        f"-DTHINGDAQ_GPIO12_RLE={int(experimental == 'rle')}",
        "-DTHINGDAQ_RELEASE_FIXED_1MHZ=1",
        f"-DTHINGDAQ_EXPERIMENT_CPU_HZ={cpu}000000U",
    ]
    if experimental == "flexio4":
        flags.extend(["-DTHINGDAQ_FLEXIO4=1", "-DTHINGDAQ_CARRIER_REV_C=0"])
    compiled = subprocess.run(
        [
            "g++",
            "-std=c++17",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-Wconversion",
            "-Wsign-conversion",
            "-pedantic",
            "-fno-exceptions",
            "-fno-rtti",
            *flags,
            f"-I{FIRMWARE_SOURCE}",
            str(REPOSITORY_ROOT / "firmware/tests/v3_layout_runtime_test.cpp"),
            *(str(path) for path in COMPILE_SOURCES),
            "-o",
            str(output),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert compiled.returncode == 0, compiled.stderr
    return output, cpu, experimental


@pytest.mark.parametrize("width", [8, 16])
@pytest.mark.parametrize("compressed", [False, True])
def test_selected_layout_and_wire_accounting(runtime_binary, width, compressed):
    binary, cpu, experimental = runtime_binary
    if compressed and cpu == 450:
        pytest.skip("450 MHz advertises RAW only")
    for ratio in [2, 4] if experimental else [1]:
        check_wire_accounting(binary, width, compressed, ratio)


def check_wire_accounting(binary, width, compressed, ratio):
    result = subprocess.run(
        [str(binary), str(width), str(int(compressed)), str(ratio)],
        check=True,
        capture_output=True,
    )
    parser = V3FrameParser()
    frames = []
    for at in range(0, len(result.stdout), 5):
        frames.extend(parser.feed(result.stdout[at : at + 5]))
    replies = {
        f.header.request_id: decode_v3_response(f)
        for f in frames
        if f.header.kind not in (1, 2)
    }
    assert len(replies) == 12
    assert replies[7].error_code == c.ErrorCode.BUSY
    assert all(r.error_code == c.ErrorCode.OK for i, r in replies.items() if i != 7)
    assert replies[6].value.state == c.DeviceState.DRAINING
    for run, status_id, multiplier in [(1, 8, 2), (2, 12, 1)]:
        status = replies[status_id].value
        assert status.state == c.DeviceState.STOPPED and status.pending_frames == 0
        for kind, name, count in [
            (1, "adc", 1008),
            (2, "gpio", 4032 if width == 8 else 2016),
        ]:
            data = [
                f for f in frames if f.header.kind == kind and f.header.run_id == run
            ]
            period = 8 // ratio if kind == 2 else 8
            assert len(data) == 32256 // (count * period) * multiplier
            assert getattr(status, f"{name}_items_per_frame") == count
            assert getattr(status, f"{name}_max_frame_bytes") == 4092
            assert getattr(status, f"{name}_retention_ticks") == 200 * count * period
            assert getattr(status, f"{name}_wire_bytes_transmitted") == sum(
                f.header.total_length for f in data
            )
            assert getattr(status, f"{name}_items_produced") == len(data) * count
            assert getattr(status, f"{name}_items_dropped") == 0
            assert getattr(status, f"{name}_codec_deadline_drops") == 0
            assert getattr(status, f"{name}_codec_resource_drops") == 0
            assert getattr(status, f"{name}_codec_completed") == (
                len(data) if compressed else 0
            )
            assert getattr(status, f"{name}_codec_raw") == (
                len(data) // 2 if compressed and kind == 2 else 0
            )
            for sequence, frame in enumerate(data):
                assert frame.header.sequence == sequence
                assert frame.header.item_count == count
                assert frame.header.first_sample_ticks == sequence * count * period
                assert frame.header.total_length == (
                    3084
                    if compressed and kind == 1
                    else 62 + width // 8
                    if compressed and kind == 2 and sequence % 2 == 0
                    else 4092
                )


def test_stopped_raw_loss_and_restart(runtime_binary):
    binary, _, experimental = runtime_binary
    cases = [("adc", 1008, 8), ("gpio16", 2016, 4)]
    if experimental:
        cases.append(("gpio8", 4032, 4))
    for source, count, retained in cases:
        result = subprocess.run([str(binary), source], check=False, capture_output=True)
        assert result.returncode == 0, result.stderr.decode()
        frames = V3FrameParser().feed(result.stdout)
        replies = {
            f.header.request_id: decode_v3_response(f)
            for f in frames
            if f.header.kind not in (1, 2)
        }
        assert len(replies) == 11
        assert all(reply.error_code == c.ErrorCode.OK for reply in replies.values())
        name = "adc" if source == "adc" else "gpio"
        for run, start_status, end_status in [(1, 3, 5), (2, 8, 10)]:
            start = replies[start_status].value
            final = replies[end_status].value
            assert start.state == c.DeviceState.RUNNING
            assert final.state == c.DeviceState.STOPPED and final.pending_frames == 0
            assert final.run_id == start.run_id == run
            assert replies[end_status + 1].value == final
            data = [
                f for f in frames if f.header.kind in (1, 2) and f.header.run_id == run
            ]
            assert len(data) == (retained if run == 1 else 200)
            assert all(f.header.kind == (1 if name == "adc" else 2) for f in data)
            sent = sum(f.header.item_count for f in data)
            assert sent == len(data) * count
            dropped = 2 if run == 1 else retained + 2
            for stream in ("adc", "gpio"):
                for unit, scale, sent_count in (
                    ("frames", 1, len(data)),
                    ("items", count, sent),
                ):
                    produced_key = f"{stream}_{unit}_produced"
                    dropped_key = f"{stream}_{unit}_dropped"
                    assert (
                        getattr(start, produced_key) == getattr(start, dropped_key) == 0
                    )
                    loss = getattr(final, dropped_key)
                    expected = dropped * scale if stream == name else 0
                    if (
                        experimental in ("indexed", "rle", "flexio4")
                        and source == "gpio8"
                        and stream == "gpio"
                        and run == 2
                        and unit == "items"
                    ):
                        expected += 17
                    assert loss == expected
                    transmitted = sent_count if stream == name else 0
                    assert getattr(final, produced_key) == transmitted + loss
            assert (
                getattr(final, f"{name}_logical_bytes_transmitted") == len(data) * 4032
            )


def test_indexed_stop_accounting(runtime_binary):
    binary, _, mode = runtime_binary
    if mode not in ("indexed", "rle", "flexio4"):
        return
    raw = subprocess.run([str(binary), mode], capture_output=True, check=False)
    assert raw.returncode == 0, raw.stderr.decode()
    parser = V3FrameParser()
    frames = parser.feed(raw.stdout)
    assert not parser.counters.corruption_events
    replies = {
        f.header.request_id: decode_v3_response(f)
        for f in frames
        if f.header.request_id
    }
    assert {
        i
        for i, r in replies.items()
        if r.error_code == c.ErrorCode.UNSUPPORTED_CONFIGURATION
    } == ({1, 5, 15} if mode == "flexio4" else {1, 4, 12})
    assert replies[2].value.rate_profiles[0].gpio_indexed
    for run, status_id in (
        [(1, 13), (2, 23)] if mode == "flexio4" else [(1, 10), (2, 18)]
    ):
        final = replies[status_id].value
        data = [
            f
            for f in frames
            if f.header.kind == c.FrameKind.GPIO_DATA and f.header.run_id == run
        ]
        if mode == "flexio4":
            assert replies[3].value.gpio_capture_id == 5
            capture = replies[status_id + 1].value
            assert capture.gpio_capture_root_hz == 96000000
            assert capture.gpio_capture_compare == 0xF01
            assert capture.gpio_shifter_overflows == 11
            assert capture.gpio_descriptor_errors == 13
            assert all(f.header.total_length == 2076 for f in data)
        if mode == "rle":
            assert len(replies[2].value.configurations) == 4
            assert final.gpio_codec_completed == len(data)
            assert final.gpio_codec_raw == 0
            assert all(f.header.total_length == 63 for f in data)
            assert final.gpio_codec_resource_drops == (0 if run == 1 else 1)
            if run == 2:
                # The last scratch page was unavailable. USB recovery lets
                # sequence 200 through, carrying the exact gap at 199.
                assert [f.header.sequence for f in data] == [*range(199), 200]
                assert data[-1].header.flags == 10
        assert len(data) == (4 if run == 1 else 200)
        for f in data:
            assert f.header.first_sample_ticks == f.header.sequence * 4032
        assert final.gpio_items_dropped == (2 * 4032 if run == 1 else 6 * 4032 + 17)
        assert final.gpio_items_produced == len(data) * 4032 + final.gpio_items_dropped
        assert final.gpio_retention_ticks == 200 * (1344 if mode == "flexio4" else 2688)
        assert final.state == c.DeviceState.STOPPED
