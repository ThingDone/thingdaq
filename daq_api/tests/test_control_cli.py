"""Focused Phase 03 control-profile, synchronization, and CLI tests."""

from __future__ import annotations

import argparse
import io
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from thingdone_daq import (
    ADCBlock,
    Capability,
    CommandTimeoutError,
    DAQConfiguration,
    DAQShutdownError,
    DAQStateError,
    DeviceCapabilityError,
    DeviceDisconnectedError,
    DeviceIdentityMismatchError,
    DeviceState,
    ExpectedDeviceIdentity,
    FrameKind,
    InMemoryTransport,
    SerialPortBusyError,
    SerialPortCandidate,
    SessionRecoveryPolicy,
    SimulatedDevice,
    Source,
    Status,
    StreamMask,
    ThingDAQ,
    TransportDisconnectedError,
    TransportTimeoutError,
)
from thingdone_daq.cli import CliExitCode, _execute, build_parser, main
from thingdone_daq.protocol_v2 import IncrementalCompatibleFrameParser


class ResetNoiseTransport(InMemoryTransport):
    """Drop the first INFO reply after emitting unframed CDC startup noise."""

    def __init__(self) -> None:
        super().__init__(SimulatedDevice(control_only=True))
        self.info_writes = 0

    def write(self, data: bytes | bytearray | memoryview) -> int:
        wire = bytes(data)
        request = IncrementalCompatibleFrameParser(include_v3=True).feed(wire)[0]
        if request.header.kind == FrameKind.INFO_REQUEST:
            self.info_writes += 1
            if self.info_writes == 1:
                with self._lock:
                    self._require_open()
                    self._pending.extend(b"boot noise\r\n\xef\xbe")
                return len(wire)
        return super().write(wire)


class ChangingIdentityDevice(SimulatedDevice):
    """Return a different build ID on each INFO synchronization probe."""

    def __init__(self) -> None:
        super().__init__(control_only=True)
        self.info_count = 0

    def _handle_info(self, request):  # type: ignore[no-untyped-def]
        self.info_count += 1
        self._build_id = f"control-simulator-{self.info_count}"
        return super()._handle_info(request)


class DropStatusTransport(InMemoryTransport):
    """Accept selected STATUS requests without returning their response."""

    drop_status = False

    def write(self, data: bytes | bytearray | memoryview) -> int:
        wire = bytes(data)
        request = IncrementalCompatibleFrameParser(include_v3=True).feed(wire)[0]
        if self.drop_status and request.header.kind is FrameKind.GET_STATUS_REQUEST:
            with self._lock:
                self._require_open()
                self.device.receive(wire)
            return len(wire)
        return super().write(wire)


class FailingCloseTransport(InMemoryTransport):
    """Close deterministically, then report an injected adapter failure."""

    fail_close = False

    def close(self) -> None:
        super().close()
        if self.fail_close:
            raise TransportDisconnectedError("injected close failure")


class Phase03ControlProfileTests(unittest.TestCase):
    def test_zero_stream_models_round_trip_only_for_hardware_control(self) -> None:
        configuration = DAQConfiguration.control_only()

        self.assertTrue(configuration.is_control_only)
        self.assertEqual(StreamMask.NONE, configuration.stream_mask)
        self.assertEqual(
            configuration,
            DAQConfiguration.from_payload(configuration.to_payload()),
        )
        with self.assertRaisesRegex(ValueError, "requires the hardware source"):
            DAQConfiguration(StreamMask.NONE, Source.SYNTHETIC)

        status = Status(
            DeviceState.RUNNING,
            StreamMask.NONE,
            Source.HARDWARE,
            configuration.data_checksum_algorithm,
        )
        self.assertEqual(status, Status.from_payload(status.to_payload()))
        with self.assertRaisesRegex(ValueError, "requires hardware source"):
            Status(
                DeviceState.CONFIGURED,
                StreamMask.NONE,
                Source.SYNTHETIC,
                configuration.data_checksum_algorithm,
            )

    def test_control_only_simulator_has_full_api_parity(self) -> None:
        with ThingDAQ.simulated(control_only=True) as daq:
            info = daq.device_info
            self.assertIsNotNone(info)
            assert info is not None
            self.assertEqual(StreamMask.NONE, info.supported_stream_mask)
            self.assertEqual((0, 3, 0), info.firmware_version)
            self.assertTrue(info.supports_capability(Capability.HARDWARE_SOURCE))
            self.assertTrue(info.supports_capability(Capability.RESET_STATS))

            applied = daq.configure_control_only()
            run_id = daq.start()
            running = daq.status()
            self.assertTrue(applied.is_control_only)
            self.assertGreater(run_id, 0)
            self.assertEqual(DeviceState.RUNNING, running.device_state)
            self.assertEqual(StreamMask.NONE, running.stream_mask)
            self.assertEqual(Source.HARDWARE, running.source)
            self.assertEqual(DeviceState.IDLE, daq.stop())
            generation = daq.reset_stats()
            self.assertEqual(generation, daq.status().stats_generation)

    def test_nonstopping_close_preserves_one_shot_cli_state(self) -> None:
        device = SimulatedDevice(control_only=True)

        configured = ThingDAQ.open(InMemoryTransport(device))
        configured.configure_control_only()
        configured.close(stop=False)
        self.assertEqual(DeviceState.CONFIGURED, device.state)

        running = ThingDAQ.open(InMemoryTransport(device))
        run_id = running.start()
        running.close(stop=False)
        self.assertGreater(run_id, 0)
        self.assertEqual(DeviceState.RUNNING, device.state)

        stopped = ThingDAQ.open(InMemoryTransport(device))
        stopped.stop()
        stopped.close(stop=False)
        self.assertEqual(DeviceState.IDLE, device.state)

    def test_reopen_explicitly_adopts_or_stops_an_existing_run(self) -> None:
        device = SimulatedDevice()
        owner = ThingDAQ.open(InMemoryTransport(device))
        owner.configure(adc=True, gpio=False, source=Source.SYNTHETIC)
        run_id = owner.start()
        first = owner.read_block(timeout=0.5)
        self.assertIsInstance(first, ADCBlock)
        assert isinstance(first, ADCBlock)
        self.assertEqual(0, first.sequence)
        owner.close(stop=False)

        adopted = ThingDAQ.open(
            InMemoryTransport(device),
            session_policy=SessionRecoveryPolicy.ADOPT,
        )
        self.assertEqual(DeviceState.RUNNING, adopted.state)
        self.assertEqual(run_id, adopted.run_id)
        continued = adopted.read_block(timeout=0.5)
        self.assertIsInstance(continued, ADCBlock)
        assert isinstance(continued, ADCBlock)
        self.assertEqual(1, continued.sequence)
        adopted.close(stop=False)

        stopped = ThingDAQ.open(
            InMemoryTransport(device),
            session_policy=SessionRecoveryPolicy.STOP,
        )
        self.assertEqual(DeviceState.IDLE, stopped.state)
        self.assertEqual(DeviceState.IDLE, device.state)
        self.assertIsNone(stopped.configuration)
        stopped.close(stop=False)

    def test_timeout_and_shutdown_failures_preserve_recovery_evidence(self) -> None:
        timeout_transport = DropStatusTransport(SimulatedDevice(control_only=True))
        timed = ThingDAQ.open(timeout_transport, command_timeout=0.01)
        timeout_transport.drop_status = True
        with self.assertRaises(CommandTimeoutError) as timeout_context:
            timed.status()
        timeout_evidence = timeout_context.exception.evidence
        self.assertIsNotNone(timeout_evidence)
        assert timeout_evidence is not None
        self.assertIsNotNone(timeout_evidence.identity)
        self.assertEqual(DeviceState.IDLE, timeout_evidence.state)
        self.assertEqual(1, timeout_evidence.host_counters.request_timeouts)
        self.assertEqual(1, timeout_evidence.reader_counters.request_timeouts)
        timed.close(stop=False)

        close_transport = FailingCloseTransport(SimulatedDevice(control_only=True))
        closing = ThingDAQ.open(close_transport)
        closing.configure_control_only()
        closing.start()
        last_status = closing.status()
        close_transport.fail_close = True
        with self.assertRaises(DAQShutdownError) as shutdown_context:
            closing.close()
        shutdown = shutdown_context.exception
        self.assertFalse(closing.is_open)
        self.assertIsNotNone(shutdown.reader_error)
        self.assertIsNone(shutdown.stop_error)
        self.assertIsNotNone(shutdown.evidence.identity)
        self.assertEqual(DeviceState.IDLE, shutdown.evidence.state)
        self.assertEqual(last_status, shutdown.evidence.last_status)


class SynchronizationAndIdentityTests(unittest.TestCase):
    def test_open_retries_reset_noise_then_discards_one_valid_probe(self) -> None:
        transport = ResetNoiseTransport()

        with ThingDAQ.open(
            transport,
            command_timeout=0.02,
            synchronization_attempts=3,
            synchronization_retry_delay=0,
        ) as daq:
            self.assertIsNotNone(daq.verified_identity)
            self.assertEqual(4, transport.info_writes)
            self.assertEqual(1, daq.reader_counters.request_timeouts)
            self.assertEqual(1, daq.parser_counters.resynchronizations)
            self.assertGreater(daq.parser_counters.bytes_discarded, 0)
            self.assertTrue(daq.configure_control_only().is_control_only)

    def test_changing_or_explicitly_wrong_identity_fails_before_mutation(self) -> None:
        changing = ChangingIdentityDevice()
        with self.assertRaisesRegex(
            DeviceIdentityMismatchError, "changed between synchronization"
        ):
            ThingDAQ.open(InMemoryTransport(changing))
        self.assertEqual(DeviceState.IDLE, changing.state)

        with self.assertRaisesRegex(DeviceIdentityMismatchError, "build ID"):
            ThingDAQ.simulated(
                control_only=True,
                expected_identity=ExpectedDeviceIdentity(build_id="wrong-build"),
            )


class ControlCliTests(unittest.TestCase):
    def test_acquisition_help_uses_invoked_name_and_groups_rates(self) -> None:
        for command in ("capture", "monitor", "configure"):
            with self.subTest(command=command):
                stdout = io.StringIO()
                with redirect_stdout(stdout), self.assertRaises(SystemExit) as result:
                    main([command, "--help"])
                self.assertEqual(0, result.exception.code)
                help_text = " ".join(stdout.getvalue().lower().split())
                self.assertTrue(
                    help_text.startswith(f"usage: thingdone-daq {command} ")
                )
                self.assertIn("v2-only profiles are adc_500khz_gpio_2mhz", help_text)
                self.assertIn("standard v3 uses adc_1mhz_gpio_1mhz", help_text)
                self.assertIn(
                    "optional v3 pages are adc_1mhz_gpio_2mhz, adc_1mhz_gpio_4mhz, "
                    "adc_1mhz_gpio_8mhz",
                    help_text,
                )
                self.assertIn("4 ms/s hardware gpio8 requires adc off", help_text)

    def test_capture_and_monitor_share_defaults_and_action(self) -> None:
        parser = build_parser()
        for command in ("capture", "monitor"):
            args = parser.parse_args([command])
            self.assertEqual(command, args.command)
            self.assertEqual("monitor", args.action)
            self.assertEqual(5.0, args.duration)

    def test_list_probe_status_and_configure_have_machine_readable_output(self) -> None:
        candidate = SerialPortCandidate(
            port="COM9",
            vid=0x16C0,
            pid=0x0483,
            serial_number="12345670",
            product="ThingDAQ",
            location="1-2.3",
        )
        list_output = io.StringIO()
        with patch("thingdone_daq.cli.enumerate_candidates", return_value=(candidate,)):
            result = _execute(
                argparse.Namespace(action="list"),
                list_output,
            )
        self.assertEqual(CliExitCode.OK, result)
        self.assertIn("candidate_count=1", list_output.getvalue())
        self.assertIn("port=COM9", list_output.getvalue())
        self.assertIn("usb_serial=12345670", list_output.getvalue())

        for command, expected_text in (
            ("probe", "build_id=thingdaq-simulator-v1"),
            ("status", "stats_generation=1"),
            ("reconcile", "conservation=PASS"),
            ("configure", "profile=SYNTHETIC_COMBINED"),
            ("reset-stats", "stats_generation=2"),
        ):
            with self.subTest(command=command):
                stdout = io.StringIO()
                stderr = io.StringIO()
                with redirect_stdout(stdout), redirect_stderr(stderr):
                    exit_code = main([command, "--simulate"])
                self.assertEqual(CliExitCode.OK, exit_code, stderr.getvalue())
                self.assertIn(expected_text, stdout.getvalue())

    def test_monitor_is_bounded_and_always_stops_and_closes(self) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            exit_code = main(
                [
                    "monitor",
                    "--simulate",
                    "--duration",
                    "0.02",
                    "--status-interval",
                    "0.01",
                    "--block-timeout",
                    "0.002",
                ]
            )
        self.assertEqual(CliExitCode.OK, exit_code, stderr.getvalue())
        self.assertIn("profile=SYNTHETIC_COMBINED", stdout.getvalue())
        self.assertIn("adc_payload_Bps=", stdout.getvalue())
        self.assertIn("packet_ready_hwm=", stdout.getvalue())
        self.assertIn("command_latency_max_ms=", stdout.getvalue())
        self.assertIn("final_state=IDLE", stdout.getvalue())

        device = SimulatedDevice()
        daq = ThingDAQ.open(InMemoryTransport(device))
        arguments = build_parser().parse_args(
            [
                "capture",
                "--simulate",
                "--duration",
                "0.02",
                "--status-interval",
                "0.01",
                "--block-timeout",
                "0.002",
            ]
        )
        with (
            patch("thingdone_daq.cli._open_device", return_value=daq),
            patch.object(
                daq,
                "read_block",
                side_effect=DeviceDisconnectedError("test disconnect"),
            ),
            self.assertRaises(DeviceDisconnectedError),
        ):
            _execute(arguments, io.StringIO())
        self.assertEqual(DeviceState.IDLE, device.state)
        self.assertFalse(daq.is_open)

    def test_cli_diagnostics_are_typed_and_have_stable_exit_codes(self) -> None:
        allowed = frozenset({DeviceState.CONFIGURED})
        cases = (
            (
                TransportTimeoutError("timed out"),
                CliExitCode.TIMEOUT,
                "[timeout]",
            ),
            (
                SerialPortBusyError("locked"),
                CliExitCode.BUSY_PORT,
                "[busy-port]",
            ),
            (
                DeviceIdentityMismatchError("wrong build"),
                CliExitCode.WRONG_DEVICE,
                "[wrong-device]",
            ),
            (
                DeviceCapabilityError("RESET_STATS unavailable"),
                CliExitCode.UNSUPPORTED_CAPABILITY,
                "[unsupported-capability]",
            ),
            (
                DeviceDisconnectedError("vanished"),
                CliExitCode.DISCONNECTED,
                "[disconnected]",
            ),
            (
                DAQStateError("start", DeviceState.IDLE, allowed),
                CliExitCode.INVALID_STATE,
                "[invalid-state]",
            ),
        )
        for error, expected_code, expected_category in cases:
            with self.subTest(error=type(error).__name__):
                stdout = io.StringIO()
                stderr = io.StringIO()
                with (
                    patch("thingdone_daq.cli._execute", side_effect=error),
                    redirect_stdout(stdout),
                    redirect_stderr(stderr),
                ):
                    exit_code = main(["list"])
                self.assertEqual(expected_code, exit_code)
                self.assertEqual("", stdout.getvalue())
                self.assertIn(expected_category, stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
