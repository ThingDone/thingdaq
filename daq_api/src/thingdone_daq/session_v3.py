"""Public-v3 control state carried by the existing ThingDAQ/BackgroundReader."""

from __future__ import annotations

from dataclasses import replace
from time import monotonic, sleep

from ._generated import protocol_v3_constants as c
from .models_v3 import (
    V3AppliedSettings,
    V3Capabilities,
    V3Carrier,
    V3GpioCapture,
    V3Info,
    V3Response,
    V3Settings,
    V3Status,
    V3Stop,
)
from .reader import BackgroundReader


class V3Session:
    """Control-only adapter; transport, parsing, queues and loss stay shared."""

    def __init__(
        self, reader: BackgroundReader, timeout: float, *, composite_cdc: bool = False
    ) -> None:
        self.reader = reader
        self.timeout = timeout
        self._composite_cdc = composite_cdc
        self._carrier_supported: bool | None = None
        self.capabilities: V3Capabilities | None = None
        self._advertised_pages: dict[c.RateProfile, V3Capabilities] = {}
        self._selection_pages: dict[c.RateProfile, V3Capabilities] = {}
        self.applied: V3AppliedSettings | None = None
        self.identity: V3Info | None = None
        self.state = c.DeviceState.STOPPED
        self.run_id = 0
        self.last_status: V3Status | None = None

    def command(
        self, kind: c.CommandKind, payload: bytes = b"", *, timeout: float | None = None
    ) -> V3Response:
        # Imported here to keep the control adapter independent of facade setup.
        from .client import CommandTimeoutError, DeviceCommandError
        from .reader import RequestTimeoutError

        try:
            response = self.reader.request(
                kind,
                payload,
                protocol_version=3,
                timeout=self.timeout if timeout is None else timeout,
            )
        except RequestTimeoutError as exc:
            raise CommandTimeoutError(exc) from exc
        # The reader already matched the wire version and request ID.
        if (
            kind == c.CommandKind.GET_CARRIER
            and response.kind == c.FrameKind.ERROR_RESPONSE
            and response.rejected_kind == kind
            and response.error_code == c.ErrorCode.UNKNOWN_FRAME_KIND
        ):
            return response
        if not response.ok:
            raise DeviceCommandError(
                c.FrameKind(kind), response.error_code, response.request_id
            )
        if response.kind != c.COMMAND_RESPONSE_KINDS[kind]:
            raise ValueError("v3 response kind differs from command")
        return response

    def info(self) -> V3Info:
        from .client import DeviceIdentityMismatchError

        value = self.command(c.CommandKind.INFO).value
        assert isinstance(value, V3Info)
        if self.identity is not None and (
            value.board_id,
            value.mcu_id,
            value.simulated,
            value.hardware_serial,
            value.firmware_version,
            value.build_id,
        ) != (
            self.identity.board_id,
            self.identity.mcu_id,
            self.identity.simulated,
            self.identity.hardware_serial,
            self.identity.firmware_version,
            self.identity.build_id,
        ):
            raise DeviceIdentityMismatchError("v3 identity changed during session")
        self.identity = value
        return value

    def get_capabilities(self) -> V3Capabilities:
        value = self.get_rate_page()
        self.capabilities = value
        return value

    def get_rate_page(self, profile: c.RateProfile | None = None) -> V3Capabilities:
        """Read one capability page without changing the active settings."""
        from .client import UnexpectedMessageError

        if profile is not None and (
            not isinstance(profile, int) or isinstance(profile, bool)
        ):
            raise TypeError("rate profile must be an integer or enum")
        payload = bytes([c.RateProfile(profile)]) if profile is not None else b""
        expected = c.RateProfile.ADC_1MHZ_GPIO_1MHZ if profile is None else profile
        value = self.command(c.CommandKind.GET_CAPABILITIES, payload).value
        if (
            not isinstance(value, V3Capabilities)
            or value.rate_profiles[0].rate_profile != expected
        ):
            raise UnexpectedMessageError("wrong capability rate page")
        if value.gpio4_supported:
            capture = self.get_gpio_capture()
            if not capture.supports(expected):
                raise UnexpectedMessageError("GPIO4 backend/page mismatch")
            value = replace(value, gpio_capability=capture.gpio_capture_id)
        # A peer can retain settings that this SDK refuses to configure or start.
        assert self.identity is not None
        selectable = value._for_firmware(self.identity.firmware_version)
        self._advertised_pages[expected] = value
        self._selection_pages[expected] = selectable
        return selectable

    def selection_page(
        self, profile: int | None, gpio_hz: int | None
    ) -> V3Capabilities:
        """Only a successful explicit query makes an experimental tuple selectable."""
        assert self.capabilities is not None
        for rate_id, page in self._selection_pages.items():
            if rate_id == profile or (
                profile is None and gpio_hz == page.rate_profiles[0].gpio_sample_rate_hz
            ):
                return page
        return self.capabilities

    def get_gpio_capture(self) -> V3GpioCapture:
        reply = self.command(c.CommandKind.GET_GPIO_CAPTURE)
        if self.run_id and reply.run_id != self.run_id:
            from .client import UnexpectedMessageError

            raise UnexpectedMessageError("capture run ID mismatch")
        assert isinstance(reply.value, V3GpioCapture)
        return reply.value

    def get_carrier(self) -> V3Carrier | None:
        from .client import CommandTimeoutError, ThingDAQError, UnexpectedMessageError

        # v1.3.0 charges unknown commands to this epoch's parser counter.
        # Independent CDC queries never enter the acquisition parser.
        if not self._composite_cdc and self.state != c.DeviceState.STOPPED:
            if self._carrier_supported is None:
                raise ThingDAQError(
                    "Carrier support unknown. Call get_carrier() before START "
                    "on this connection."
                )
            if not self._carrier_supported:
                return None

        before = self.reader.parser_counters.corruption_events
        try:
            response = self.command(c.CommandKind.GET_CARRIER)
        except CommandTimeoutError as exc:
            if self.reader.parser_counters.corruption_events != before:
                raise UnexpectedMessageError(
                    "GET_CARRIER timed out after malformed wire data"
                ) from exc
            raise
        # The reader tracks locally started and adopted runs. A CDC observer
        # may follow a new vendor run since its last STATUS.
        run_id = self.reader.active_run_id
        if run_id and response.run_id != run_id:
            raise UnexpectedMessageError("GET_CARRIER run mismatch")
        if not response.ok:
            # command() permits only the matching generic UNKNOWN_FRAME_KIND.
            self._carrier_supported = False
            return None
        if not isinstance(response.value, V3Carrier):
            raise UnexpectedMessageError("invalid GET_CARRIER response")
        self._carrier_supported = True
        return response.value

    def get_settings(self) -> V3AppliedSettings:
        from .client import UnexpectedMessageError

        value = self.command(c.CommandKind.GET_SETTINGS).value
        assert isinstance(value, V3AppliedSettings)
        # Initial synchronization has just read two INFO records. Reuse that
        # snapshot to keep the bounded open exchange unchanged.
        self._validate_applied(value, refresh_info=self.applied is not None)
        if self.state != c.DeviceState.STOPPED and self.applied != value:
            raise UnexpectedMessageError("v3 settings changed during run/drain")
        self.applied = value
        return value

    def _validate_applied(
        self, value: V3AppliedSettings, *, refresh_info: bool = True
    ) -> None:
        from .client import UnexpectedMessageError

        assert self.capabilities is not None
        profile = value.settings.rate_profile
        if profile not in self._advertised_pages:
            self.get_rate_page(profile)
        page = self._advertised_pages[profile]
        page.require_supported(value.settings)
        clocks = next(
            record
            for record in page.cpu_profiles
            if record.cpu_profile == value.settings.cpu_profile
        )
        if value.clocks != clocks:
            raise UnexpectedMessageError(
                "applied clocks differ from advertised profile"
            )
        info = self.info() if refresh_info else self.identity
        if info is None or info.clocks != value.clocks:
            raise UnexpectedMessageError("INFO clocks differ from applied settings")

    def _require_selectable(self, settings: V3Settings) -> None:
        self.selection_page(settings.rate_profile, None).require_supported(settings)
        if (
            settings.gpio_width_bits == 4
            or settings.rate_profile == c.RateProfile.GPIO8_INDEX_12MHZ
        ):
            self.get_rate_page(settings.rate_profile).require_supported(settings)

    def configure(self, settings: V3Settings) -> V3AppliedSettings:
        from .client import UnexpectedMessageError

        self._require_selectable(settings)
        response = self.command(c.CommandKind.CONFIGURE, settings.to_bytes())
        value = response.value
        if not isinstance(value, V3AppliedSettings) or value.settings != settings:
            raise UnexpectedMessageError(
                "CONFIGURE applied settings differ from request"
            )
        readback = self.command(c.CommandKind.GET_SETTINGS).value
        if value != readback:
            raise UnexpectedMessageError("GET_SETTINGS differs from CONFIGURE echo")
        self._validate_applied(value)
        self.applied = value
        self.run_id = response.run_id
        return value

    def start(self) -> int:
        from .client import UnexpectedMessageError

        requested = self.applied
        if requested is not None:
            self._require_selectable(requested.settings)
        if self.get_settings() != requested:
            raise UnexpectedMessageError("settings changed before START")
        response = self.command(c.CommandKind.START)
        # Record RUNNING even for a contradictory echo so close still sends STOP.
        self.state = c.DeviceState.RUNNING
        self.run_id = response.run_id
        self.last_status = None
        if not response.run_id or response.value != requested:
            raise UnexpectedMessageError("START run ID/settings differ from request")
        return response.run_id

    def status(self, *, timeout: float | None = None) -> V3Status:
        value = self.command(c.CommandKind.GET_STATUS, timeout=timeout).value
        assert isinstance(value, V3Status)
        self.state = value.state
        self.run_id = value.run_id
        self.last_status = value
        return value

    def stop(self) -> c.DeviceState:
        from .client import UnexpectedMessageError

        deadline = monotonic() + self.timeout
        value = self.command(c.CommandKind.STOP).value
        assert isinstance(value, V3Stop)
        self.state, self.run_id = value.state, value.run_id
        while self.state == c.DeviceState.DRAINING:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise UnexpectedMessageError("v3 STOP drain deadline exceeded")
            sleep(min(0.001, remaining))
            self.status(timeout=max(0.000001, deadline - monotonic()))
        if self.state != c.DeviceState.STOPPED:
            raise UnexpectedMessageError("v3 STOP did not reach STOPPED")
        return self.state
