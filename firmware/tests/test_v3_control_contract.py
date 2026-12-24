"""Public control bytes through the production C++ parser and dispatcher."""

from __future__ import annotations

import shutil
import struct
import subprocess
import zlib
from dataclasses import replace
from itertools import product
from pathlib import Path

import pytest
from thingdone_daq._generated import protocol_v3_constants as c
from thingdone_daq.models_v3 import (
    V3AppliedSettings,
    V3Capabilities,
    V3Command,
    V3Info,
    V3Response,
    V3Settings,
    V3Status,
    V3Stop,
    decode_v3_response,
    gpio_span,
)
from thingdone_daq.protocol_v3 import V3FrameParser, decode_v3_block, decode_v3_frame

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "firmware/src"


def command(kind: int, payload: bytes = b"", request_id: int = 1) -> bytes:
    header = struct.pack(
        "<IBBHHBBIIIIIQI",
        0xDEADBEEF,
        3,
        kind,
        0,
        44,
        1,
        0,
        48 + len(payload),
        len(payload),
        0,
        0,
        request_id,
        0,
        0,
    )
    wire = header + payload
    return wire + struct.pack("<I", zlib.adler32(wire))


def patch(wire: bytes, offset: int, value: bytes) -> bytes:
    data = bytearray(wire)
    data[offset : offset + len(value)] = value
    data[-4:] = struct.pack("<I", zlib.adler32(data[:-4]))
    return bytes(data)


@pytest.fixture(scope="module", params=[None, 600000000, 450000000])
def executable(request, tmp_path_factory) -> Path:
    return compile_control(tmp_path_factory, request.param)


def compile_control(tmp_path_factory, cpu=None, *, experimental=False) -> Path:
    compiler = shutil.which("g++")
    if compiler is None:
        pytest.skip("g++ required")
    output = tmp_path_factory.mktemp("v3-control") / "control"
    result = subprocess.run(
        check=False,
        args=[
            compiler,
            "-std=c++17",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-Wconversion",
            "-Wsign-conversion",
            "-pedantic",
            "-fno-exceptions",
            "-fno-rtti",
            "-DTHINGDAQ_RELEASE_FIXED_1MHZ=1",
            *([f"-DTHINGDAQ_EXPERIMENT_CPU_HZ={cpu}U"] if cpu is not None else []),
            f"-DTHINGDAQ_EXPERIMENTAL_COMPOSITE_RATES={int(experimental)}",
            f"-I{SOURCE}",
            str(ROOT / "firmware/tests/v3_control_contract_test.cpp"),
            *(
                str(SOURCE / name)
                for name in (
                    "control_state.cpp",
                    "statistics.cpp",
                    "protocol.cpp",
                    "checksum.cpp",
                )
            ),
            "-o",
            str(output),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    applied = exchange(output, command(29))[0].value
    assert isinstance(applied, V3AppliedSettings)
    assert applied.clocks.cpu_clock_hz == (cpu or 600000000)
    return output


def exchange(executable: Path, wire: bytes, mode: str = "fixed") -> list[V3Response]:
    result = subprocess.run(
        check=False, args=[str(executable), mode], input=wire, capture_output=True
    )
    assert result.returncode == 0, result.stderr
    parser = V3FrameParser()
    frames = []
    for at in range(0, len(result.stdout), 7):
        frames.extend(parser.feed(result.stdout[at : at + 7]))
    return [decode_v3_response(frame) for frame in frames]


def check_configure_and_start(executable: Path, applied: V3AppliedSettings) -> None:
    configured, readback, start = exchange(
        executable,
        command(17, applied.settings.to_bytes())
        + command(29, request_id=2)
        + command(18, request_id=3),
    )
    assert configured.ok and readback.ok and start.ok
    assert configured.run_id == readback.run_id == 0
    assert start.run_id == 1
    assert configured.value == readback.value == start.value == applied


def test_discovery_and_settings_echo(executable: Path) -> None:
    responses = exchange(
        executable,
        b"".join(
            command(k, request_id=i + 1) for i, k in enumerate((16, 28, 29, 19, 20))
        ),
    )
    assert len(responses) == 5
    info, caps, applied, status, stop = [r.value for r in responses]
    assert isinstance(info, V3Info)
    assert isinstance(caps, V3Capabilities)
    assert isinstance(applied, V3AppliedSettings)
    assert isinstance(status, V3Status)
    assert isinstance(stop, V3Stop)
    assert info.hardware_serial == "12345678"
    assert not info.simulated
    assert len(caps.cpu_profiles) == 1
    compressed = info.clocks.cpu_profile == c.CpuProfile.CPU_600MHZ
    assert len(caps.configurations) == (48 if compressed else 12)
    assert caps.max_control_frame_bytes == 1536
    assert caps.max_data_frame_bytes == 4096
    assert caps.defaults.gpio_policy == (
        c.GpioPolicy.RLE_AUTO if compressed else c.GpioPolicy.RAW
    )
    assert caps.defaults.adc_policy == (
        c.AdcPolicy.PACK12 if compressed else c.AdcPolicy.RAW
    )
    if compressed:
        assert caps.defaults == V3Settings.defaults()
    assert caps.defaults == applied.settings
    assert info.clocks == applied.clocks
    for settings in caps.configurations:
        assert settings.cpu_profile == info.clocks.cpu_profile
        if not compressed:
            assert settings.gpio_policy == c.GpioPolicy.RAW
            assert settings.adc_policy == c.AdcPolicy.RAW
        check_configure_and_start(executable, V3AppliedSettings(settings, info.clocks))


def test_fixed_build_rejects_other_cpu_without_changing_settings(
    executable: Path,
) -> None:
    initial = exchange(executable, command(29))[0].value
    assert isinstance(initial, V3AppliedSettings)
    candidate = next(
        settings
        for settings in V3Capabilities.canonical().configurations
        if settings.cpu_profile != initial.settings.cpu_profile
        and settings.gpio_policy == c.GpioPolicy.RAW
        and settings.adc_policy == c.AdcPolicy.RAW
    )
    before, rejected, after = exchange(
        executable,
        command(29) + command(17, candidate.to_bytes(), 2) + command(29, request_id=3),
    )
    assert rejected.error_code == c.ErrorCode.UNSUPPORTED_CONFIGURATION
    assert before.value == after.value == initial


def test_fake_adapter_does_not_change_production_advertisement(
    executable: Path,
) -> None:
    caps = exchange(executable, command(28), "fake")[0].value
    assert isinstance(caps, V3Capabilities)
    assert len(caps.configurations) == 60
    assert len(caps.cpu_profiles) == 2
    for settings in caps.configurations:
        responses = exchange(
            executable,
            command(17, settings.to_bytes()) + command(29, request_id=2),
            "fake",
        )
        assert responses[0].value == responses[1].value
        assert responses[0].value.settings == settings
    assert len(exchange(executable, command(28))[0].value.cpu_profiles) == 1


@pytest.mark.parametrize("mode", ["fail", "mismatch"])
def test_application_failure_does_not_publish_candidate(
    executable: Path, mode: str
) -> None:
    candidate = c.SELECTABLE_CONFIGURATIONS[-1]
    replies = exchange(
        executable,
        command(29) + command(17, candidate, 2) + command(29, request_id=3),
        mode,
    )
    assert replies[1].error_code == c.ErrorCode.INTERNAL_ERROR
    assert replies[0].value == replies[2].value


@pytest.mark.parametrize("mode", ["running", "draining"])
def test_queries_remain_available_without_sampling_or_reset(
    executable: Path, mode: str
) -> None:
    replies = exchange(
        executable,
        b"".join(command(k, request_id=i + 1) for i, k in enumerate((16, 28, 29, 19))),
        mode,
    )
    assert all(r.error_code == c.ErrorCode.OK for r in replies)
    state = replies[-1].value
    assert isinstance(state, V3Status)
    assert state.state == (
        c.DeviceState.RUNNING if mode == "running" else c.DeviceState.DRAINING
    )
    rejected = exchange(executable, command(17, c.DEFAULT_SETTINGS[0]), mode)[0]
    assert rejected.error_code == (
        c.ErrorCode.INVALID_STATE if mode == "running" else c.ErrorCode.BUSY
    )


@pytest.mark.parametrize(
    "offset,value",
    [
        (0, 0),
        (0, 4),
        (1, 2),
        (2, 2),
        (3, 2),
        (4, 3),
        (5, 1),
        (6, 2),
        (7, 9),
        (8, 2),
        (9, 2),
        (10, 16),
        (11, 1),
    ],
)
def test_settings_enum_and_reserved_validation(
    executable: Path, offset: int, value: int
) -> None:
    wire = patch(command(17, c.DEFAULT_SETTINGS[0]), 44 + offset, bytes([value]))
    replies = exchange(executable, wire, "fake")
    assert len(replies) == 1
    assert replies[0].error_code == c.ErrorCode.INVALID_PAYLOAD


@pytest.mark.parametrize(
    "offset,value",
    [(6, b"\x01"), (12, struct.pack("<I", 2000000)), (16, struct.pack("<I", 1234567))],
)
def test_contradictory_tuple_rejected(
    executable: Path, offset: int, value: bytes
) -> None:
    wire = patch(command(17, c.DEFAULT_SETTINGS[0]), 44 + offset, value)
    assert (
        exchange(executable, wire, "fake")[0].error_code
        == c.ErrorCode.UNSUPPORTED_CONFIGURATION
    )


@pytest.mark.parametrize("mode", ["fixed", "running", "draining"])
def test_carrier_observation_across_legacy_states(executable: Path, mode: str) -> None:
    query = command(0x1E, request_id=31)
    damaged = bytearray(query)
    damaged[-1] ^= 1
    result = subprocess.run(
        [str(executable), mode],
        input=bytes(damaged) + query + query,
        capture_output=True,
        check=True,
    )
    # Check independent wire bytes even when the SDK predates this query.
    first, duplicate = result.stdout[:56], result.stdout[56:]
    for wire, payload in (
        (first, bytes.fromhex("00000000 01000100")),
        (duplicate, bytes.fromhex("01000900")),
    ):
        assert wire[5] == 0x9E and wire[44:-4] == payload
        assert struct.unpack_from("<H", wire, 6)[0] == (0x8000 if payload[0] else 0)
        assert struct.unpack_from("<III", wire, 20) == (int(mode != "fixed"), 0, 31)
        assert struct.unpack_from("<I", wire, len(wire) - 4)[0] == zlib.adler32(
            wire[:-4]
        )


def test_carrier_malformed_requests_and_responses(executable: Path) -> None:
    query = command(0x1E)
    for wire, code in (
        (command(0x1E, b"\0"), 4),
        (command(0x1E, request_id=0), 9),
        (patch(query, 6, b"\x01"), 3),
        (patch(query, 11, b"\x01"), 5),
    ):
        reply = subprocess.run(
            [str(executable), "fixed"], input=wire, capture_output=True, check=True
        ).stdout
        assert reply[5] == 0x9E and reply[44:-4] == bytes([1, 0, code, 0])
        assert reply[28:32] == wire[28:32]
    success = (ROOT / "protocol/fixtures-v3/get_carrier-response.bin").read_bytes()
    for wire in (
        patch(query, 4, b"\x01"),
        patch(query, 4, b"\x02"),
        patch(success, 45, b"\x01"),
        patch(success, 48, b"\x02"),  # bare cannot be buffered
        patch(success, 49, b"\x01"),  # direct cannot have a fault
        patch(success, 50, b"\x00"),
        patch(success, 51, b"\x04"),
    ):
        result = subprocess.run([str(executable), "validate"], input=wire, check=False)
        assert result.returncode == int(
            c.ErrorCode.UNKNOWN_FRAME_KIND
            if wire[4] != 3
            else c.ErrorCode.INVALID_PAYLOAD
        )


@pytest.mark.parametrize("kind", [0, 15, *range(21, 28), 31, 34, 255])
def test_reserved_command_ids_have_generic_errors(executable: Path, kind: int) -> None:
    response = exchange(executable, command(kind))[0]
    assert response.kind == c.FrameKind.ERROR_RESPONSE
    assert response.error_code == c.ErrorCode.UNKNOWN_FRAME_KIND
    assert response.rejected_kind == kind


@pytest.mark.parametrize(
    "offset,value,error",
    [
        (6, b"\x01", c.ErrorCode.INVALID_FLAGS),
        (11, b"\x01", c.ErrorCode.INVALID_PAYLOAD),
        (20, b"\x01", c.ErrorCode.INVALID_PAYLOAD),
        (24, b"\x01", c.ErrorCode.INVALID_PAYLOAD),
        (28, bytes(4), c.ErrorCode.INVALID_REQUEST_ID),
        (32, b"\x01", c.ErrorCode.INVALID_PAYLOAD),
        (40, b"\x01", c.ErrorCode.INVALID_PAYLOAD),
        (10, b"\x02", c.ErrorCode.UNSUPPORTED_CHECKSUM),
    ],
)
def test_header_validation(executable: Path, offset: int, value: bytes, error) -> None:
    reply = exchange(executable, patch(command(16), offset, value))[0]
    assert reply.error_code == error


def test_lengths_corruption_resync_and_duplicate(executable: Path) -> None:
    for kind, payload in ((16, b"\0"), (17, bytes(19)), (17, b"")):
        assert (
            exchange(executable, command(kind, payload))[0].error_code
            == c.ErrorCode.INVALID_LENGTH
        )
    bad = bytearray(command(17, c.DEFAULT_SETTINGS[0]))
    bad[-1] ^= 1
    for wire in (
        bytes(bad),
        command(16)[:-1],
        patch(command(16), 12, struct.pack("<I", 0xFFFFFFFF)),
    ):
        assert not exchange(executable, wire)
    replies = exchange(executable, bytes(bad) + command(16, request_id=99))
    assert len(replies) == 1 and replies[0].request_id == 99
    replies = exchange(executable, command(28) + command(28))
    assert replies[1].error_code == c.ErrorCode.INVALID_REQUEST_ID
    assert exchange(executable, command(18))[0].error_code == c.ErrorCode.OK


def test_generated_control_frames_and_reserved_response_bytes(executable: Path) -> None:
    for path in sorted((ROOT / "protocol/fixtures-v3").glob("*.bin")):
        wire = path.read_bytes()
        if wire[5] in (1, 2):
            continue
        result = subprocess.run(
            check=False,
            args=[str(executable), "validate"],
            input=wire,
            capture_output=True,
        )
        assert result.returncode == 0, path.name
    caps = (ROOT / "protocol/fixtures-v3/get_capabilities-response.bin").read_bytes()
    # Reserved fields in prefix, table count, settings, clocks, rates, unused tuple.
    for offset in (1, 7, 47, 57, 58, 105, 106, 122, 124 + 60 * 20):
        result = subprocess.run(
            check=False,
            args=[str(executable), "validate"],
            input=patch(caps, 44 + offset, b"\x01"),
        )
        assert result.returncode == int(c.ErrorCode.INVALID_PAYLOAD), offset


def test_rejected_requests_keep_run_identity(executable: Path) -> None:
    for wire in (command(17, bytes(20)), patch(command(16), 11, b"\x01")):
        response = exchange(executable, wire, "running")[0]
        assert response.run_id == 1
        assert response.error_code == c.ErrorCode.INVALID_PAYLOAD
    response = exchange(executable, command(255, request_id=0))[0]
    assert response.request_id == 0
    assert response.error_code == c.ErrorCode.INVALID_REQUEST_ID


def test_start_serializer_matches_golden_without_starting_acquisition(
    executable: Path,
) -> None:
    result = subprocess.run(
        [str(executable), "serialize-start"], capture_output=True, check=True
    )
    assert (
        result.stdout == (ROOT / "protocol/fixtures-v3/start-response.bin").read_bytes()
    )


def test_transactions_rollback_modes_and_replay(executable: Path) -> None:
    subprocess.run([str(executable), "transactions"], check=True, capture_output=True)


def test_repeated_v2_v3_sessions(executable: Path) -> None:
    result = subprocess.run(
        [str(executable), "sessions"], check=False, capture_output=True
    )
    assert result.returncode == 0, result.stderr.decode()


@pytest.fixture(scope="module")
def rate_device(tmp_path_factory):
    return compile_control(tmp_path_factory, experimental=True)


@pytest.mark.parametrize(
    "gpio", [c.GpioPolicy.RAW, c.GpioPolicy.RLE_AUTO], ids=["RAW", "RLE_AUTO"]
)
@pytest.mark.parametrize(
    "adc", [c.AdcPolicy.RAW, c.AdcPolicy.PACK12], ids=["RAW", "PACK12"]
)
def test_combined_gpio8_4mhz_refused(rate_device, gpio, adc):
    # Send page 0 directly, without discovery or SDK tuple selection.
    candidate = bytearray(c.DEFAULT_SETTINGS[0])
    candidate[c.SETTINGS_STREAM_MASK_OFFSET] = c.StreamMask.ADC | c.StreamMask.GPIO
    candidate[c.SETTINGS_SOURCE_OFFSET] = c.Source.HARDWARE
    candidate[c.SETTINGS_GPIO_WIDTH_BITS_OFFSET] = 8
    candidate[c.SETTINGS_RATE_PROFILE_OFFSET] = 0
    candidate[c.SETTINGS_GPIO_POLICY_OFFSET] = gpio
    candidate[c.SETTINGS_ADC_POLICY_OFFSET] = adc
    struct.pack_into("<I", candidate, c.SETTINGS_GPIO_SAMPLE_RATE_HZ_OFFSET, 4_000_000)
    standalone = candidate.copy()
    standalone[c.SETTINGS_STREAM_MASK_OFFSET] = c.StreamMask.GPIO
    configured, rejected, readback, start = exchange(
        rate_device,
        command(17, bytes(standalone))
        + command(17, bytes(candidate), 2)
        + command(29, request_id=3)
        + command(18, request_id=4),
    )
    assert configured.ok and configured.value.settings.to_bytes() == standalone
    assert rejected.kind == c.FrameKind.CONFIGURE_RESPONSE and rejected.request_id == 2
    assert rejected.error_code == c.ErrorCode.UNSUPPORTED_CONFIGURATION
    assert configured.run_id == rejected.run_id == readback.run_id == 0
    assert readback.value == start.value == configured.value
    assert start.ok and start.run_id == 1


def test_serial_refuses_combined_gpio8_4mhz_without_selecting_page_zero(executable):
    rows = [
        row
        for row in c.EXPERIMENTAL_CONFIGURATIONS
        if row[c.SETTINGS_RATE_PROFILE_OFFSET] == 0
        and row[c.SETTINGS_SOURCE_OFFSET] == c.Source.HARDWARE
        and row[c.SETTINGS_STREAM_MASK_OFFSET] == c.StreamMask.ADC | c.StreamMask.GPIO
        and row[c.SETTINGS_GPIO_WIDTH_BITS_OFFSET] == 8
    ]
    assert len(rows) == 4
    malformed = bytearray(rows[0])
    malformed[c.SETTINGS_RESERVED_OFFSET] = 1
    before, *rejected, invalid, after, start = exchange(
        executable,
        command(29)
        + b"".join(command(17, row, i) for i, row in enumerate(rows, 2))
        + command(17, bytes(malformed), 6)
        + command(29, request_id=7)
        + command(18, request_id=8),
    )
    assert len(rejected) == 4
    for response in rejected:
        assert response.kind == c.FrameKind.CONFIGURE_RESPONSE
        assert response.error_code == c.ErrorCode.UNSUPPORTED_CONFIGURATION
        assert response.run_id == 0
    assert invalid.error_code == c.ErrorCode.INVALID_PAYLOAD
    assert before.value == after.value == start.value
    assert start.ok and start.run_id == 1


@pytest.mark.parametrize(
    "profile, hz, ticks", [(5, 2_000_000, 4), (0, 4_000_000, 2), (6, 8_000_000, 1)]
)
def test_rate_page_and_settings_readback(rate_device, profile, hz, ticks):
    query = V3Command(
        c.CommandKind.GET_CAPABILITIES, 1, rate_page=c.RateProfile(profile)
    )
    assert V3Command.from_frame(decode_v3_frame(query.to_bytes())) == query
    page, active = exchange(rate_device, query.to_bytes() + command(29, request_id=2))
    page.validate_for(query)
    golden = (
        ROOT
        / f"protocol/fixtures-v3-experimental/capabilities-{hz // 1_000_000}mhz.bin"
    )
    wire = subprocess.run(
        [rate_device, "fixed"], input=query.to_bytes(), check=True, capture_output=True
    ).stdout
    expected_wire = golden.read_bytes()

    def row(s):
        return (
            s.stream_mask,
            s.source,
            s.aux_bank_mode,
            s.gpio_width_bits,
            s.gpio_policy,
            s.adc_policy,
        )

    # Independent allowed matrix, including both sources and encoding policies.
    expected = {
        (stream, source, aux, 16 if aux else 8, gpio, adc)
        for stream, source, aux, gpio, adc in product(
            (2, 3), (0, 1), (0, 1), (0, 1), (0, 1)
        )
    }
    if hz == 4_000_000:
        # Keep the historical page intact. Only four hardware rows may disappear.
        expected -= {(3, 0, 0, 8, gpio, adc) for gpio, adc in product((0, 1), repeat=2)}
        historical = decode_v3_response(decode_v3_frame(expected_wire))
        retained = tuple(
            s for s in historical.value.configurations if row(s) in expected
        )
        assert len(retained) == 28
        expected_wire = replace(
            historical, value=replace(historical.value, configurations=retained)
        ).to_bytes()
    if hz == 8_000_000:
        expected = {(2, source, 0, 8, 0, 0) for source in (0, 1)}
    assert {row(s) for s in page.value.configurations} == expected
    assert wire == expected_wire
    assert active.value.settings == V3Settings.defaults()
    caps = page.value
    assert caps.rate_profiles[0].gpio_sample_rate_hz == hz
    assert caps.rate_profiles[0].gpio_sample_period_ticks == ticks
    assert caps.rate_profiles[0].adc_pair_period_ticks == 8
    assert caps.rate_profiles[0].adc1_phase_ticks == 4
    assert len(caps.configurations) == len(expected)
    for s in caps.configurations:
        assert s.rate_profile == profile and s.gpio_sample_rate_hz == hz
        assert (
            s.cpu_profile == c.CpuProfile.CPU_600MHZ and s.adc_pair_rate_hz == 1_000_000
        )
        assert s.stream_mask & c.StreamMask.GPIO
        check_configure_and_start(
            rate_device, V3AppliedSettings(s, active.value.clocks)
        )


def test_rate_page_is_opt_in(executable, rate_device):
    for profile in (0, 5, 6):
        assert (
            exchange(executable, command(28, bytes([profile])))[0].error_code
            == c.ErrorCode.INVALID_LENGTH
        )
    assert (
        exchange(executable, command(17, c.EXPERIMENTAL_CONFIGURATIONS[0]))[
            0
        ].error_code
        != c.ErrorCode.OK
    )
    assert (
        exchange(rate_device, command(28, bytes([1])))[0].error_code
        == c.ErrorCode.UNSUPPORTED_CONFIGURATION
    )
    ctl = exchange(rate_device, command(28))[0].value
    assert ctl.defaults == V3Settings.defaults() and len(ctl.configurations) == 48
    assert ctl.rate_profiles[0].gpio_sample_rate_hz == 1_000_000
    release = exchange(executable, command(28))[0].value
    if release.defaults.cpu_profile == c.CpuProfile.CPU_600MHZ:
        assert ctl == release


@pytest.mark.parametrize("mhz, period", [(2, 4), (4, 2)])
def test_gpio_frame_at_last_aligned_index(mhz, period):
    page = ROOT / f"protocol/fixtures-v3-experimental/capabilities-{mhz}mhz.bin"
    caps = decode_v3_response(decode_v3_frame(page.read_bytes())).value
    settings = next(
        s for s in caps.configurations if s.gpio_width_bits == 16 and s.source == 0
    )
    wire = (ROOT / "protocol/fixtures-v3/gpio16-raw.bin").read_bytes()
    count = decode_v3_frame(wire).header.item_count
    last = (1 << 64) - (count + 1) * period

    def block(tick):
        return decode_v3_block(
            decode_v3_frame(patch(wire, 32, struct.pack("<Q", tick))), settings
        )

    for tick in (period, (1 << 32) - period, last):
        decoded = block(tick)
        assert decoded.first_sample_index == tick // period
        assert decoded.end_tick_exclusive == tick + count * period
        assert [decoded.sample(i) for i in range(count)] == [0, 65535, 0, 65535]
    for tick in (last + 1, last + period):
        with pytest.raises(ValueError, match="timestamp"):
            block(tick)


def test_unknown_rate_selectors_leave_control_page_intact(rate_device):
    selectors = set(range(256)) - set(c.RateProfile)
    queries = [command(28, bytes([i]), i + 1) for i in sorted(selectors)]
    first, *responses, last = exchange(
        rate_device,
        command(28, request_id=257) + b"".join(queries) + command(28, request_id=258),
    )
    assert {r.request_id - 1 for r in responses} == selectors
    assert all(r.error_code == c.ErrorCode.UNSUPPORTED_CONFIGURATION for r in responses)
    assert first.value == last.value
    assert first.value.defaults == V3Settings.defaults()


@pytest.mark.parametrize("page", range(6, 11))
def test_extension_vectors_are_not_permissions(page, rate_device):
    hz = (page - 4) * 4_000_000
    unit, period = int(page > 6), int(page == 6)
    end, seconds = gpio_span(page, hz, unit, period, 4032, 4032)
    assert end == 8064 and seconds * hz == 4032
    for args in (
        (page, hz, 1 - unit, period),
        (page, hz, unit, 1 - period),
        (page, hz + 1, unit, period),
        (256, hz, unit, period),
    ):
        with pytest.raises(ValueError):
            gpio_span(*args, 0, 1)
    with pytest.raises(ValueError):
        gpio_span(page, hz, unit, period, (1 << 64) - 4032, 4032)
    raw = bytearray(next(r for r in c.EXPERIMENTAL_CONFIGURATIONS if r[5] == 6))
    raw[5] = page
    struct.pack_into("<I", raw, 16, hz)
    for offset, value in ((7, 4), (8, 1), (11, 1), (7, 255)):
        bad = raw.copy()
        bad[offset] = value
        if offset == 7 and value == 4:
            assert V3Settings.from_bytes(bytes(bad)).gpio_width_bits == 4
        elif page in (6, 7) and offset == 8:
            assert (
                V3Settings.from_bytes(bytes(bad)).gpio_policy == c.GpioPolicy.RLE_AUTO
            )
        else:
            with pytest.raises(ValueError):
                V3Settings.from_bytes(bytes(bad))
        assert not exchange(rate_device, command(17, bytes(bad)))[0].ok
    if page == 7:
        assert V3Settings.from_bytes(bytes(raw)).gpio_sample_rate_hz == hz
        assert not exchange(rate_device, command(28, bytes([page])))[0].ok
        assert not exchange(rate_device, command(17, bytes(raw)))[0].ok
    if page > 7:
        with pytest.raises(ValueError):
            V3Settings.from_bytes(bytes(raw))
        assert not exchange(rate_device, command(17, bytes(raw)))[0].ok
    assert not exchange(rate_device, command(28, bytes([page, unit])))[0].ok


@pytest.mark.parametrize("op", list(c.BankOp))
def test_general_profile_never_grants_static(executable: Path, op) -> None:
    payload = struct.pack("<BBBBII", op, 0, 0, 0, 0, 0)
    reply = exchange(executable, command(c.STATIC_QUERY, payload))[0]
    assert reply.error_code == c.ErrorCode.UNSUPPORTED_CONFIGURATION
    assert (
        exchange(executable, command(c.STATIC_QUERY))[0].error_code
        == c.ErrorCode.INVALID_LENGTH
    )
