"""Advertised tuple selection, atomic application and clock readback contracts."""

import struct
from dataclasses import replace
from pathlib import Path

import pytest
from thingdone_daq import (
    DeviceCapabilityError,
    InMemoryTransport,
    ThingDAQ,
    UnexpectedMessageError,
    V3AdcPolicy,
    V3AppliedSettings,
    V3Capabilities,
    V3Clocks,
    V3CpuProfile,
    V3GpioPolicy,
    V3Rate,
    V3RateProfile,
    low_level,
)
from thingdone_daq._generated import protocol_v3_constants as c
from thingdone_daq.models_v3 import V3Info, V3Status
from thingdone_daq.protocol_v3 import V3FrameValidationError
from thingdone_daq.simulator_v3 import SimulatedV3Device


class RecordingDevice(SimulatedV3Device):
    def __init__(self):
        super().__init__()
        self.commands = []

    def _reply(self, kind, request_id, value=None, error=c.ErrorCode.OK):
        self.commands.append(kind)
        return super()._reply(kind, request_id, value, error)


def _historical_peer(version):
    class Peer(RecordingDevice):
        def info(self):
            return replace(super().info(), firmware_version=version)

    # Same device identity and pre-fix advertisement, including all four pairs.
    path = Path(__file__).resolve().parents[2] / "protocol/fixtures-v3-experimental"
    wire = (path / "capabilities-4mhz.bin").read_bytes()
    payload = low_level.decode_v3_frame(wire).payload
    historical = V3Capabilities.from_payload(payload)
    assert len(historical.configurations) == 32
    device = Peer()
    profile = V3RateProfile.ADC_1MHZ_GPIO_4MHZ
    device._experimental_pages[profile] = historical
    return device, historical, payload


@pytest.mark.parametrize("version", ["1.3.1", "1.4.0"])
def test_page_zero_selection_uses_info_and_preserves_historical_wire(version):
    device, historical, payload = _historical_peer(version)
    profile = V3RateProfile.ADC_1MHZ_GPIO_4MHZ
    with ThingDAQ.open(InMemoryTransport(device)) as daq:
        page = daq.get_capabilities(profile)
        assert page.defaults == historical.defaults
        assert len(page.configurations) == (28 if version == "1.4.0" else 32)
        for gpio in V3GpioPolicy:
            for adc in V3AdcPolicy:
                options = {
                    "adc": True,
                    "gpio": True,
                    "gpio_policy": gpio,
                    "adc_policy": adc,
                }
                settings = historical.select_settings(**options)
                if version == "1.3.1":
                    assert daq.configure(settings).settings == settings
                    continue
                device.commands.clear()
                with pytest.raises(DeviceCapabilityError, match="not advertised"):
                    daq.configure(gpio_sample_rate_hz=4_000_000, **options)
                with pytest.raises(V3FrameValidationError) as exc:
                    daq.configure(settings)
                assert exc.value.error_code == c.ErrorCode.UNSUPPORTED_CONFIGURATION
                assert device.commands == []
                assert (
                    device.run_id == 0 and device.settings == daq.capabilities.defaults
                )
                assert page.select_settings(**options, source=c.Source.SYNTHETIC)
        assert daq.configure(page.defaults).settings == historical.defaults
        assert daq.start() == 1
        assert daq.stop() == c.DeviceState.STOPPED
        # A partial page cannot grant any settings omitted by the peer.
        device._experimental_pages[profile] = replace(
            historical, configurations=(historical.defaults,)
        )
        assert daq.get_capabilities(profile).configurations == (historical.defaults,)
        if version == "1.4.0":
            device._experimental_pages[profile] = replace(
                historical, defaults=historical.select_settings(adc=True, gpio=True)
            )
            with pytest.raises(V3FrameValidationError, match="unsupported default"):
                daq.get_capabilities(profile)
    assert historical.to_payload() == payload


@pytest.mark.parametrize("gpio_policy", V3GpioPolicy)
@pytest.mark.parametrize("adc_policy", V3AdcPolicy)
@pytest.mark.parametrize(
    "version, advertised", [("1.4.0", True), ("1.4.0", False), ("1.3.1", True)]
)
def test_retained_page_zero_settings(version, advertised, gpio_policy, adc_policy):
    device, historical, payload = _historical_peer(version)
    profile = V3RateProfile.ADC_1MHZ_GPIO_4MHZ
    retained = historical.select_settings(
        adc=True, gpio=True, gpio_policy=gpio_policy, adc_policy=adc_policy
    )
    device._settings = retained
    if not advertised:
        device._experimental_pages[profile] = replace(
            historical, configurations=(historical.defaults,)
        )
        with pytest.raises(V3FrameValidationError, match="settings not advertised"):
            ThingDAQ.open(InMemoryTransport(device))
        return

    with ThingDAQ.open(InMemoryTransport(device)) as daq:
        assert daq.get_settings().settings == retained
        assert daq.status().state == c.DeviceState.STOPPED
        if version == "1.3.1":
            assert daq.start() == 1
            assert device.settings == retained
            assert daq.stop() == c.DeviceState.STOPPED
            return

        page = daq.get_capabilities(profile)
        assert len(page.configurations) == 28
        assert retained not in page.configurations
        assert historical.to_payload() == payload
        with pytest.raises(V3FrameValidationError) as exc:
            daq.start()
        assert exc.value.error_code == c.ErrorCode.UNSUPPORTED_CONFIGURATION
        assert c.CommandKind.START not in device.commands
        assert device.run_id == 0
        with pytest.raises(V3FrameValidationError) as exc:
            daq.configure(retained)
        assert exc.value.error_code == c.ErrorCode.UNSUPPORTED_CONFIGURATION
        assert c.CommandKind.CONFIGURE not in device.commands
        assert daq.configure(page.defaults).settings == page.defaults
        assert daq.start() == 1
        assert daq.stop() == c.DeviceState.STOPPED


def test_metadata_exports_and_read_only_selection():
    device = RecordingDevice()
    with ThingDAQ.open(InMemoryTransport(device)) as daq:
        caps = daq.get_capabilities()
        assert caps == daq.capabilities
        assert all(isinstance(item, V3Clocks) for item in caps.cpu_profiles)
        assert all(isinstance(item, V3Rate) for item in caps.rate_profiles)
        assert caps.defaults.rate_profile == V3RateProfile.ADC_1MHZ_GPIO_1MHZ
        before = list(device.commands)
        selected = caps.select_settings(
            cpu_profile=V3CpuProfile.CPU_600MHZ,
            gpio_policy=V3GpioPolicy.RAW,
            adc_policy=V3AdcPolicy.RAW,
        )
        assert selected in caps.configurations
        assert selected.cpu_profile == V3CpuProfile.CPU_600MHZ
        assert selected != caps.defaults == daq.configuration
        assert device.commands == before
        assert low_level.protocol_v3_constants is c
        command = low_level.V3Command(c.CommandKind.INFO, 123)
        assert low_level.decode_v3_frame(command.to_bytes()).header.request_id == 123


@pytest.mark.parametrize(
    "settings",
    [
        s
        for s in V3Capabilities.canonical().configurations
        if s.cpu_profile == c.CpuProfile.CPU_600MHZ
    ],
)
def test_every_advertised_tuple_can_be_selected_by_keywords_atomically(settings):
    device = RecordingDevice()
    with ThingDAQ.open(InMemoryTransport(device)) as daq:
        device.commands.clear()
        applied = daq.configure(
            adc=bool(settings.stream_mask & c.StreamMask.ADC),
            gpio=bool(settings.stream_mask & c.StreamMask.GPIO),
            source=settings.source,
            checksum_algorithm=settings.checksum_algorithm,
            cpu_profile=settings.cpu_profile,
            rate_profile=settings.rate_profile,
            aux_bank_mode=settings.aux_bank_mode,
            gpio_policy=settings.gpio_policy,
            adc_policy=settings.adc_policy,
            adc_resolution_bits=settings.adc_resolution_bits,
            adc_pair_rate_hz=settings.adc_pair_rate_hz,
            gpio_sample_rate_hz=settings.gpio_sample_rate_hz,
        )
        assert applied.settings == settings == device.settings == daq.configuration
        assert applied.clocks == daq.device_info.clocks
        assert device.commands == [
            c.CommandKind.CONFIGURE,
            c.CommandKind.GET_SETTINGS,
            c.CommandKind.INFO,
        ]
        assert applied == daq.get_settings()


def test_omissions_reset_to_advertised_defaults_and_do_not_reuse_active_settings():
    with ThingDAQ.simulated(protocol_version=3) as daq:
        defaults = daq.get_capabilities().defaults
        changed = daq.configure(
            gpio=False,
            cpu_profile=V3CpuProfile.CPU_600MHZ,
            gpio_policy=V3GpioPolicy.RAW,
            adc_policy=V3AdcPolicy.RAW,
        )
        assert changed.settings != defaults
        assert daq.get_capabilities().defaults == defaults
        assert daq.configure().settings == defaults
        assert daq.configure(gpio=False).settings.stream_mask == c.StreamMask.ADC
        assert daq.configure(adc=False).settings.stream_mask == c.StreamMask.GPIO
        assert (
            daq.configure(rate_profile=V3RateProfile.ADC_1MHZ_GPIO_1MHZ).settings
            == defaults
        )
        assert daq.configure(adc_pair_rate_hz=1_000_000).settings == defaults
        assert daq.configure(gpio_sample_rate_hz=1_000_000).settings == defaults


@pytest.mark.parametrize(
    "options",
    [
        {"cpu_profile": 3},
        {"cpu_profile": V3CpuProfile.CPU_450MHZ},
        {
            "cpu_profile": V3CpuProfile.CPU_450MHZ,
            "gpio_policy": V3GpioPolicy.RAW,
            "adc_policy": V3AdcPolicy.RAW,
        },
        {"rate_profile": 0},
        {"adc_pair_rate_hz": 2_000_000},
        {"gpio_sample_rate_hz": 4_000_000},
        {"adc_resolution_bits": 10},
        {"gpio_policy": 2},
        {"adc_policy": 2},
        {"aux_bank_mode": 2},
        {"checksum_algorithm": 2},
        {"adc": False, "gpio": False},
    ],
)
def test_unavailable_requests_fail_actionably_before_any_transaction(options):
    device = RecordingDevice()
    with ThingDAQ.open(InMemoryTransport(device)) as daq:
        before = list(device.commands)
        with pytest.raises(DeviceCapabilityError, match="get_capabilities"):
            daq.configure(**options)
        assert device.commands == before
        assert daq.configuration == device.settings == daq.capabilities.defaults


def test_valid_but_unadvertised_combination_is_rejected():
    device = RecordingDevice()
    device._capabilities = replace(
        device._capabilities, configurations=(device.settings,)
    )
    with ThingDAQ.open(InMemoryTransport(device)) as daq:
        before = list(device.commands)
        with pytest.raises(DeviceCapabilityError, match="not advertised"):
            daq.configure(gpio_policy=V3GpioPolicy.RAW)
        assert device.commands == before


@pytest.mark.parametrize(
    "option",
    [
        "source",
        "checksum_algorithm",
        "cpu_profile",
        "rate_profile",
        "aux_bank_mode",
        "gpio_policy",
        "adc_policy",
        "adc_resolution_bits",
        "adc_pair_rate_hz",
        "gpio_sample_rate_hz",
    ],
)
@pytest.mark.parametrize("value", [True, 1.0, "1"])
def test_scalar_selector_types_are_not_silently_coerced(option, value):
    with (
        ThingDAQ.simulated(protocol_version=3) as daq,
        pytest.raises(TypeError, match=option),
    ):
        daq.configure(**{option: value})


@pytest.mark.parametrize(
    "options",
    [
        {"adc": True},
        {"gpio": True},
        {"checksum_algorithm": c.ChecksumAlgorithm.ADLER32},
        {"cpu_profile": V3CpuProfile.CPU_600MHZ},
        {"gpio_policy": V3GpioPolicy.RLE_AUTO},
        {"adc_policy": V3AdcPolicy.PACK12},
    ],
)
def test_complete_settings_object_rejects_explicit_overrides_even_equal_ones(options):
    with (
        ThingDAQ.simulated(protocol_version=3) as daq,
        pytest.raises(ValueError, match="do not combine"),
    ):
        daq.configure(daq.capabilities.defaults, **options)


class WrongInfoClock(RecordingDevice):
    tamper = False

    def _reply(self, kind, request_id, value=None, error=c.ErrorCode.OK):
        if self.tamper and isinstance(value, V3Info):
            other = (
                c.CpuProfile.CPU_450MHZ
                if value.clocks.cpu_profile == c.CpuProfile.CPU_600MHZ
                else c.CpuProfile.CPU_600MHZ
            )
            value = replace(value, clocks=V3Clocks.for_profile(other))
        return super()._reply(kind, request_id, value, error)


@pytest.mark.parametrize("operation", ["configure", "get_settings"])
def test_actual_info_clocks_must_match_applied_echo_and_readback(operation):
    device = WrongInfoClock()
    with ThingDAQ.open(InMemoryTransport(device)) as daq:
        before = daq.configuration
        device.tamper = True
        with pytest.raises(UnexpectedMessageError, match="INFO clocks"):
            if operation == "configure":
                daq.configure(gpio_policy=V3GpioPolicy.RAW)
            else:
                daq.get_settings()
        assert daq.configuration == before


def test_open_checks_initial_settings_against_synchronized_info_clocks():
    device = WrongInfoClock()
    device.tamper = True
    transport = InMemoryTransport(device)
    with pytest.raises(UnexpectedMessageError, match="INFO clocks"):
        ThingDAQ.open(transport)
    assert not transport.is_open


def test_echo_and_readback_agree_but_disagree_with_request_is_rejected():
    class WrongSettings(RecordingDevice):
        tamper = False

        def _reply(self, kind, request_id, value=None, error=c.ErrorCode.OK):
            if self.tamper and isinstance(value, V3AppliedSettings):
                value = replace(
                    value,
                    settings=replace(value.settings, gpio_policy=c.GpioPolicy.RAW),
                )
            return super()._reply(kind, request_id, value, error)

    device = WrongSettings()
    with ThingDAQ.open(InMemoryTransport(device)) as daq:
        device.tamper = True
        with pytest.raises(UnexpectedMessageError, match="differ from request"):
            daq.configure()


@pytest.mark.parametrize(
    "options",
    [
        {"cpu_profile": V3CpuProfile.CPU_600MHZ},
        {"gpio_policy": V3GpioPolicy.RLE_AUTO},
        {"adc_policy": V3AdcPolicy.PACK12},
    ],
)
def test_legacy_configuration_never_silently_ignores_v3_selectors(options):
    with ThingDAQ.simulated() as daq:
        before = daq.reader_counters.responses_matched
        with pytest.raises(DeviceCapabilityError, match="requires protocol v3"):
            daq.configure(**options)
        assert daq.reader_counters.responses_matched == before
        applied = daq.configure()
        assert applied.adc_pair_rate_hz == 1_000_000
        assert applied.gpio_sample_rate_hz == 4_000_000


def test_public_status_diagnostics_have_independent_fixed_offsets():
    # Independent offsets: 37 diagnostic u64s and a trailing validity bitmap.
    prefix = struct.pack("<BBHBBHII", 0, 0, 0, 1, 0, 0, 7, 0)
    counts = (8, 1, 8064, 1008, 2, 0, 8064, 0)
    diagnostics = tuple((1 << 32) + i for i in range(37))
    payload = prefix + struct.pack("<46Q", *counts, *diagnostics, (1 << 37) - 1)
    assert len(payload) == 384
    status = V3Status.from_payload(payload)
    assert status.adc_codec_completed == 1 << 32
    assert status.adc_codec_max_age_ticks == (1 << 32) + 6
    assert status.gpio_codec_completed == (1 << 32) + 7
    assert status.adc_wire_bytes_transmitted == (1 << 32) + 14
    assert status.gpio_retention_ticks == (1 << 32) + 21
    assert status.adc_logical_bytes_transmitted == (1 << 32) + 22
    assert status.packet_encoding_rejections == (1 << 32) + 36
    assert status.to_payload() == payload


def test_status_unavailable_zero_and_saturated_measurements_are_distinct():
    status = V3Status(
        c.DeviceState.STOPPED,
        1,
        0,
        adc_codec_completed=0,
        gpio_wire_bytes_transmitted=(1 << 64) - 1,
    )
    decoded = V3Status.from_payload(status.to_payload())
    assert decoded == status
    assert decoded.adc_codec_completed == 0
    assert decoded.gpio_codec_completed is None
    assert decoded.gpio_wire_bytes_transmitted == (1 << 64) - 1
    assert decoded.adc_codec_work_ticks is None
    payload = bytearray(status.to_payload())
    struct.pack_into("<Q", payload, 376, 1 << 37)
    with pytest.raises(ValueError, match="validity"):
        V3Status.from_payload(payload)
    payload = bytearray(status.to_payload())
    struct.pack_into("<Q", payload, 136, 1)
    with pytest.raises(ValueError, match="unavailable"):
        V3Status.from_payload(payload)


def test_status_model_field_order_matches_every_generated_diagnostic_offset():
    from dataclasses import fields

    diagnostics = fields(V3Status)[11:]
    assert len(diagnostics) == c.STATUS_DIAGNOSTIC_COUNT
    for index, field in enumerate(diagnostics):
        assert (
            getattr(c, f"STATUS_RESPONSE_{field.name.upper()}_OFFSET") == 80 + 8 * index
        )


def test_invalid_page_does_not_reach_transport():
    device = RecordingDevice()
    with ThingDAQ.open(InMemoryTransport(device)) as daq:
        before = list(device.commands)
        for page in (False, 6.0, -1, 11, 256):
            with pytest.raises((TypeError, ValueError)):
                daq.get_capabilities(page)
        assert device.commands == before
