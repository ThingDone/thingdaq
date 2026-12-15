"""Focused fake-clock and offline-boundary tests for the baseline prototype."""

from __future__ import annotations

import ast
import copy
import io
import json
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import serial.tools.list_ports
from thingdone_daq import (
    Frame,
    FrameFlag,
    FrameKind,
    InMemoryTransport,
    SimulatedDevice,
    ThingDAQ,
    decode_frame,
    encode_frame,
)
from thingdone_daq._generated import protocol_constants as constants

from firmware.tools import baseline_prototype as baseline
from firmware.tools import build_composite_usb as usb
from firmware.tools import build_firmware as fw
from firmware.tools import experiment_evidence

ROOT = Path(__file__).resolve().parents[2]
BASELINE_PATH = ROOT / "firmware/tools/baseline_prototype.py"
MATRIX_PATH = ROOT / "experiments/experiment-matrix.json"


class FakeClock:
    """Advance deterministically at every observation and requested sleep."""

    def __init__(self) -> None:
        self.value = 100.0

    def __call__(self) -> float:
        observed = self.value
        self.value += 0.001
        return observed

    def sleep(self, seconds: float) -> None:
        self.value += seconds


class GapDevice(SimulatedDevice):
    """Replace ADC sequence one with a declared sequence-two overrun."""

    def __init__(self) -> None:
        super().__init__()
        self.injected = False

    def next_data_frame(self) -> bytes | None:
        wire = super().next_data_frame()
        if wire is None or self.injected:
            return wire
        frame = decode_frame(wire)
        if frame.header.kind is not FrameKind.ADC_DATA or frame.header.sequence != 1:
            return wire
        self.injected = True
        self._adc_items_dropped += constants.ADC_PAIRS_PER_FRAME
        self._adc_sequence += 1
        self._adc_first_ticks += constants.FRAME_COVERAGE_TICKS
        return encode_frame(
            frame.header.kind,
            frame.payload,
            flags=frame.header.flags | FrameFlag.GAP_BEFORE | FrameFlag.OVERRUN_BEFORE,
            checksum_algorithm=frame.header.checksum_algorithm,
            run_id=frame.header.run_id,
            sequence=frame.header.sequence + 1,
            first_sample_ticks=(
                frame.header.first_sample_ticks + constants.FRAME_COVERAGE_TICKS
            ),
            item_count=frame.header.item_count,
        )


class ParserCorruptDevice(SimulatedDevice):
    """Corrupt one complete data frame after encoding its checksum."""

    def __init__(self) -> None:
        super().__init__()
        self.injected = False

    def next_data_frame(self) -> bytes | None:
        wire = super().next_data_frame()
        if wire is None or self.injected:
            return wire
        self.injected = True
        corrupted = bytearray(wire)
        corrupted[-1] ^= 0x01
        return bytes(corrupted)


class CounterFaultDevice(SimulatedDevice):
    """Record one firmware transport error during the streaming window."""

    def __init__(self) -> None:
        super().__init__()
        self.injected = False

    def next_data_frame(self) -> bytes | None:
        wire = super().next_data_frame()
        if wire is not None and not self.injected:
            self.injected = True
            self.record_transport_error()
        return wire


class CleanupFaultDevice(SimulatedDevice):
    """Reject STOP so cleanup cannot be mistaken for an accepted result."""

    def _handle_stop(self, request: Frame) -> bytes:
        return self._typed_error(request, constants.ErrorCode.INTERNAL_ERROR)


def _simulated_opener(device_type: type[SimulatedDevice]) -> Any:
    def open_simulated(**kwargs: Any) -> ThingDAQ:
        transport = InMemoryTransport(
            device_type(),
            read_chunk_size=kwargs.get("read_chunk_size"),
            write_chunk_size=kwargs.get("write_chunk_size"),
            stream_interval=kwargs.get("stream_interval"),
        )
        return ThingDAQ.open(
            transport,
            strict=bool(kwargs.get("strict", False)),
            read_size=int(kwargs.get("read_size", 64 * 1024)),
            max_buffered_blocks=int(
                kwargs.get("max_buffered_blocks", baseline.DEFAULT_MAX_QUEUED_BLOCKS)
            ),
            max_buffered_events=int(kwargs.get("max_buffered_events", 32)),
            max_pending_requests=int(kwargs.get("max_pending_requests", 32)),
        )

    return open_simulated


def _git_output(*arguments: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(ROOT), *arguments],
        text=True,
    ).strip()


def _artifact(kind: str, path: Path) -> dict[str, Any]:
    return {
        "kind": kind,
        "path": path.relative_to(ROOT).as_posix(),
        "size_bytes": path.stat().st_size,
        "sha256": experiment_evidence.sha256_file(path),
    }


def _serial_manifest(directory: Path) -> dict[str, Any]:
    """Construct the staged export independently of the baseline verifier."""
    staged, patches = usb.patch_series("serial")
    inputs = (*fw.SOURCE_INPUTS, Path(usb.__file__), *patches)
    identity = fw.build_identity(
        {"SOURCE_DATE_EPOCH": "0"}, inputs=inputs, platform_hash=staged
    )
    artifacts = []
    for suffix in ("hex", "elf", "map"):
        path = directory / f"firmware.ino.{suffix}"
        path.write_bytes(suffix.encode())
        artifacts.append(
            {"path": path.name, "sha256": fw.sha256(path), "size_bytes": 3}
        )
    return {
        "schema_version": fw.MANIFEST_SCHEMA_VERSION,
        "target": {
            "fqbn": fw.FQBN,
            "carrier": "auto",
            "core_id": fw.CORE_ID,
            "core_version": fw.CORE_VERSION,
            "warnings": "all",
            "resolved_build_properties": fw.EXPECTED_BUILD_PROPERTIES,
        },
        "source": {
            "source_id": identity.source_id,
            "build_id": identity.build_id,
            "git_commit": _git_output("rev-parse", "HEAD"),
            "firmware_inputs_clean": True,
            "firmware_input_changes": [],
            "inputs": [
                str(p.relative_to(ROOT)) for p in fw.collect_source_files(inputs)
            ],
        },
        "usb_profile": {
            "name": "serial",
            "platform": {
                "upstream_sha256": usb.UPSTREAM_SHA256,
                "staged_sha256": staged,
                "patches": {p.name: digest for p, digest in patches.items()},
            },
        },
        "output_directory": str(directory.relative_to(ROOT)),
        "artifacts": artifacts,
        "command": ["arduino-cli", "compile", "--fqbn", fw.FQBN],
        "arduino_cli": {"identity": "arduino-cli Version: 1.4.1"},
        "compiler": {"identity": f"Arm GNU {fw.COMPILER_VERSION}"},
        "binary_inspection": {
            "checksum_resources": {},
            "checksum_benchmark_buffers": {},
            "packet_buffers": {"total_frames": constants.PACKET_BUFFER_COUNT},
            "gpio_clock_diagnostic_buffer": {},
            "adc_dma_buffers": {},
            "gpio_raw_dma_buffers": {},
            "gpio_packed_buffers": {},
        },
        "memory_usage": fw.parse_memory_usage(
            """Memory Usage on Teensy 4.0:
  FLASH: code:22368, data:4040, headers:8404   free for files:1996804
   RAM1: variables:10080, code:20648, padding:12120   free for local variables:481440
   RAM2: variables:12416  free for malloc/new:511872
"""
        ),
    }


class SerialExportFixture(unittest.TestCase):
    def setUp(self) -> None:
        parent = ROOT / "firmware/build"
        parent.mkdir(exist_ok=True)
        self.export = Path(self.enterContext(tempfile.TemporaryDirectory(dir=parent)))
        self.enterContext(patch.object(fw, "OUTPUT_DIRECTORY", self.export))
        self.path = self.export / fw.MANIFEST_NAME
        self.manifest = _serial_manifest(self.export)
        self.path.write_text(json.dumps(self.manifest))


class SerialExportTests(SerialExportFixture):
    def test_default_stages_serial_before_export(self) -> None:
        workspace, profile = self.export / "private", object()
        with (
            patch.object(
                usb, "stage_profile", return_value=(workspace, profile)
            ) as stage,
            patch.object(fw, "build", return_value=self.path) as build,
            patch.object(baseline, "validate_build_manifest") as validate,
        ):
            baseline.build_or_load_manifest(None, arduino_cli="custom-cli")
        build.assert_called_once_with(
            "custom-cli",
            workspace=workspace,
            profile=profile,
            standard_export=True,
            carrier="auto",
        )
        stage.assert_called_once_with(
            self.export.parent / "staged-cores", Path.home() / ".arduino15", "serial"
        )
        validate.assert_called_once_with(self.path)

    def test_reuse_validates_staged_report_without_rebuilding(self) -> None:
        args = baseline.parse_args(["--build-manifest", str(self.path)])
        with (
            patch.object(fw, "build") as build,
            patch.object(usb, "stage_profile") as stage,
        ):
            report = baseline.run_baseline(
                output_directory=self.export / "reports",
                build_manifest=args.build_manifest,
                frame_budget=4,
                status_frame_interval=2,
                output=io.StringIO(),
            )
        stage.assert_not_called()
        build.assert_not_called()
        self.assertEqual(
            report["identity"]["source_id"], self.manifest["source"]["source_id"]
        )
        stale = copy.deepcopy(report)
        stale["identity"]["source_id"] = fw.source_fingerprint(
            fw.collect_source_files()
        )
        with self.assertRaisesRegex(
            experiment_evidence.ReportValidationError, "identity"
        ):
            experiment_evidence.verify_report_files(stale)
        image = self.export / "firmware.ino.hex"
        image.write_bytes(b"bad")
        swapped = copy.deepcopy(report)
        for artifact in swapped["artifacts"]:
            if artifact["kind"] == "firmware-hex":
                artifact.update(_artifact("firmware-hex", image))
        with self.assertRaisesRegex(experiment_evidence.ReportValidationError, "HEX"):
            experiment_evidence.verify_report_files(swapped)
        image.write_bytes(b"hex")

        # Retarget both declared hashes to a modified manifest. Its profile must
        # still be checked independently when an existing report is verified.
        self.manifest["usb_profile"]["platform"]["patches"] = {}
        self.path.write_text(json.dumps(self.manifest))
        record = _artifact("firmware-build-manifest", self.path)
        for artifact in report["artifacts"]:
            if artifact["kind"] == record["kind"]:
                artifact.update(record)
        for item in report["evidence"]:
            for entry in item["inputs"]:
                if entry["path"] == record["path"]:
                    entry["sha256"] = record["sha256"]
        with self.assertRaisesRegex(experiment_evidence.ReportValidationError, "patch"):
            experiment_evidence.verify_report_files(report)

    def test_only_corrected_serial_at_the_pinned_path_is_accepted(self) -> None:
        baseline.validate_build_manifest(self.path)
        cases = (
            ("usb_profile", "name", "upstream", "Serial"),
            ("usb_profile", "name", "composite", "Serial"),
            ("usb_profile", "capacity_source", "unpaced-xorshift32-v1", "Serial"),
            ("platform", "patches", {}, "patch"),
            (
                "platform",
                "patches",
                dict.fromkeys(usb.COMMON_HASHES, "0" * 64),
                "patch",
            ),
            ("platform", "upstream_sha256", usb.SERIAL_SHA256, "upstream"),
            ("platform", "staged_sha256", usb.UPSTREAM_SHA256, "staged"),
            ("source", "inputs", self.manifest["source"]["inputs"][:-1], "inputs"),
            ("source", "git_commit", "0" * 40, "commit"),
            (
                "source",
                "source_id",
                fw.source_fingerprint(fw.collect_source_files()),
                "inputs",
            ),
            ("source", "source_id", "a" * 64, "inputs"),
            ("target", "carrier", "bare", "carrier"),
        )
        for section, key, value, reason in cases:
            with self.subTest(section=section, key=key, value=value):
                changed = copy.deepcopy(self.manifest)
                owner = (
                    changed["usb_profile"]["platform"]
                    if section == "platform"
                    else changed[section]
                )
                owner[key] = value
                if key == "source_id":
                    owner["build_id"] = f"thingdaq-{value[:16]}"
                self.path.write_text(json.dumps(changed))
                with self.assertRaisesRegex(baseline.BaselinePrototypeError, reason):
                    baseline.validate_build_manifest(self.path)
        self.path.write_text(json.dumps(self.manifest))
        other = self.export / "other" / self.path.name
        other.parent.mkdir()
        other.write_bytes(self.path.read_bytes())
        with self.assertRaisesRegex(
            baseline.BaselinePrototypeError, "outside the pinned"
        ):
            baseline.validate_build_manifest(other)
        (self.export / "firmware.ino.hex").write_bytes(b"bad")
        with self.assertRaisesRegex(
            baseline.BaselinePrototypeError, "artifact hash changed"
        ):
            baseline.validate_build_manifest(self.path)


class BaselineCaptureTests(unittest.TestCase):
    def test_fake_clock_capture_accepts_arbitrary_stream_boundaries_and_conserves(
        self,
    ) -> None:
        for chunk_size in (1, 7, 47, constants.DATA_FRAME_BYTES):
            with self.subTest(chunk_size=chunk_size):
                clock = FakeClock()
                capture = baseline.run_capture(
                    frame_budget=6,
                    parser_chunk_size=chunk_size,
                    status_frame_interval=2,
                    clock=clock,
                    sleeper=clock.sleep,
                )

                self.assertEqual(3, capture.metrics.adc.frame_count)
                self.assertEqual(3, capture.metrics.gpio.frame_count)
                self.assertEqual(
                    3 * constants.ADC_PAIRS_PER_FRAME,
                    capture.metrics.adc.item_count,
                )
                self.assertEqual(
                    3 * constants.GPIO_SAMPLES_PER_FRAME,
                    capture.metrics.gpio.item_count,
                )
                self.assertEqual(
                    3 * constants.ADC_DATA_PAYLOAD_SIZE,
                    capture.metrics.adc.payload_bytes,
                )
                self.assertEqual(
                    3 * constants.GPIO_DATA_PAYLOAD_SIZE,
                    capture.metrics.gpio.payload_bytes,
                )
                self.assertEqual(
                    6 * constants.DATA_FRAME_BYTES,
                    capture.metrics.framed_bytes,
                )
                self.assertEqual(
                    3 * constants.FRAME_COVERAGE_TICKS / constants.TIMESTAMP_HZ,
                    capture.logical_duration_seconds,
                )
                self.assertTrue(capture.metrics.reconciliation.ok)
                for equation in baseline._conservation(capture).values():
                    self.assertEqual(equation["left"], equation["right"])
                self.assertFalse(any(capture.final_gauges.values()))
                self.assertTrue(capture.transport_closed)

    def test_gap_parser_counter_and_cleanup_faults_never_write_a_report(self) -> None:
        fault_devices = (
            ("gap", GapDevice),
            ("parser", ParserCorruptDevice),
            ("counter", CounterFaultDevice),
            ("cleanup", CleanupFaultDevice),
        )
        for name, device_type in fault_devices:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                output_directory = Path(directory)
                clock = FakeClock()
                with (
                    patch.object(
                        baseline.ThingDAQ,
                        "simulated",
                        side_effect=_simulated_opener(device_type),
                    ),
                    self.assertRaisesRegex(
                        baseline.BaselinePrototypeError,
                        "strict simulator capture failed",
                    ),
                ):
                    baseline.run_baseline(
                        output_directory=output_directory,
                        frame_budget=6,
                        parser_chunk_size=17,
                        status_frame_interval=1,
                        created="2026-09-01",
                        clock=clock,
                        sleeper=clock.sleep,
                        output=io.StringIO(),
                    )
                self.assertFalse((output_directory / "baseline.json").exists())
                self.assertFalse((output_directory / "baseline.md").exists())


class BaselineOfflineBoundaryTests(SerialExportFixture):
    def test_source_and_cli_have_no_serial_network_upload_or_prompt_surface(
        self,
    ) -> None:
        source = BASELINE_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported_roots: set[str] = set()
        called_names: set[str] = set()
        called_attributes: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported_roots.update(
                    alias.name.split(".", 1)[0] for alias in node.names
                )
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                imported_roots.add(node.module.split(".", 1)[0])
            elif isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name):
                    called_names.add(node.func.id)
                elif isinstance(node.func, ast.Attribute):
                    called_attributes.add(node.func.attr)

        self.assertTrue(
            imported_roots.isdisjoint(
                {"ftplib", "http", "requests", "serial", "socket", "urllib"}
            )
        )
        self.assertNotIn("input", called_names)
        self.assertNotIn("getpass", called_names)
        self.assertTrue(
            called_attributes.isdisjoint(
                {"comports", "open_serial", "upload", "urlopen"}
            )
        )
        arguments = vars(baseline.parse_args([]))
        forbidden_options = {
            "api_key",
            "credential",
            "password",
            "port",
            "rig",
            "serial_port",
            "token",
            "upload",
        }
        self.assertTrue(forbidden_options.isdisjoint(arguments))

    def test_default_command_clock_produces_byte_identical_reports(self) -> None:
        matrix = experiment_evidence.load_experiment_matrix(MATRIX_PATH)
        build = baseline.validate_build_manifest(self.path)
        identity = experiment_evidence.capture_identity(
            matrix, "baseline", toolchains=build.toolchains
        )
        identity["source_clean"] = True

        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            first_directory = parent / "first"
            second_directory = parent / "second"
            with (
                patch.object(
                    baseline,
                    "build_or_load_manifest",
                    return_value=build,
                ),
                patch.object(
                    baseline.experiment_evidence,
                    "capture_identity",
                    return_value=identity,
                ),
            ):
                first = baseline.run_baseline(
                    output_directory=first_directory,
                    frame_budget=8,
                    parser_chunk_size=31,
                    status_frame_interval=2,
                    created="2026-09-01",
                    baseline_commit=identity["baseline_commit"],
                    output=io.StringIO(),
                )
                second = baseline.run_baseline(
                    output_directory=second_directory,
                    frame_budget=8,
                    parser_chunk_size=31,
                    status_frame_interval=2,
                    created="2026-09-01",
                    baseline_commit=identity["baseline_commit"],
                    output=io.StringIO(),
                )

            self.assertEqual(first, second)
            self.assertEqual(
                (first_directory / "baseline.json").read_bytes(),
                (second_directory / "baseline.json").read_bytes(),
            )
            self.assertEqual(
                (first_directory / "baseline.md").read_bytes(),
                (second_directory / "baseline.md").read_bytes(),
            )
            simulator_record = next(
                item for item in first["evidence"] if item["id"] == "simulator-capture"
            )
            self.assertEqual(
                baseline.DETERMINISTIC_CLOCK_BASIS,
                simulator_record["command_latency"]["clock_basis"],
            )

    def test_full_fake_clock_baseline_is_offline_pass_and_byte_identical(
        self,
    ) -> None:
        matrix = experiment_evidence.load_experiment_matrix(MATRIX_PATH)
        build = baseline.validate_build_manifest(self.path)
        identity = experiment_evidence.capture_identity(
            matrix, "baseline", toolchains=build.toolchains
        )
        identity["source_clean"] = True
        real_subprocess_run = subprocess.run

        def guarded_subprocess_run(*args: Any, **kwargs: Any) -> Any:
            command = args[0] if args else kwargs.get("args", [])
            command_text = " ".join(str(part) for part in command).casefold()
            self.assertNotIn("upload", command_text)
            self.assertNotIn("curl", command_text)
            self.assertNotIn("wget", command_text)
            return real_subprocess_run(*args, **kwargs)

        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            first_directory = parent / "first"
            second_directory = parent / "second"
            with (
                patch.object(
                    baseline,
                    "build_or_load_manifest",
                    return_value=build,
                ),
                patch.object(
                    baseline.experiment_evidence,
                    "capture_identity",
                    return_value=identity,
                ),
                patch(
                    "builtins.input", side_effect=AssertionError("prompted")
                ) as prompt,
                patch.object(
                    serial.tools.list_ports,
                    "comports",
                    side_effect=AssertionError("enumerated serial ports"),
                ) as ports,
                patch.object(
                    socket,
                    "create_connection",
                    side_effect=AssertionError("opened network connection"),
                ) as connection,
                patch.object(
                    socket,
                    "socket",
                    side_effect=AssertionError("created network socket"),
                ) as network_socket,
                patch.object(
                    subprocess,
                    "run",
                    side_effect=guarded_subprocess_run,
                ),
            ):
                first_clock = FakeClock()
                first = baseline.run_baseline(
                    output_directory=first_directory,
                    frame_budget=8,
                    parser_chunk_size=31,
                    status_frame_interval=2,
                    created="2026-09-01",
                    baseline_commit=identity["baseline_commit"],
                    clock=first_clock,
                    sleeper=first_clock.sleep,
                    output=io.StringIO(),
                )
                second_clock = FakeClock()
                second = baseline.run_baseline(
                    output_directory=second_directory,
                    frame_budget=8,
                    parser_chunk_size=31,
                    status_frame_interval=2,
                    created="2026-09-01",
                    baseline_commit=identity["baseline_commit"],
                    clock=second_clock,
                    sleeper=second_clock.sleep,
                    output=io.StringIO(),
                )

            prompt.assert_not_called()
            ports.assert_not_called()
            connection.assert_not_called()
            network_socket.assert_not_called()
            self.assertEqual("PASS", first["result"])
            self.assertEqual(first, second)
            self.assertEqual(
                (first_directory / "baseline.json").read_bytes(),
                (second_directory / "baseline.json").read_bytes(),
            )
            self.assertEqual(
                (first_directory / "baseline.md").read_bytes(),
                (second_directory / "baseline.md").read_bytes(),
            )

            metrics = {item["name"]: item["value"] for item in first["metrics"]}
            self.assertEqual(
                4 * constants.ADC_PAIRS_PER_FRAME,
                metrics["adc_pairs_observed"],
            )
            self.assertEqual(
                4 * constants.GPIO_SAMPLES_PER_FRAME,
                metrics["gpio_samples_observed"],
            )
            conservation = next(
                item
                for item in first["acceptance"]
                if item["id"] == "counter_conservation"
            )
            self.assertEqual("PASS", conservation["state"])
            self.assertTrue(
                all(
                    equation["left"] == equation["right"]
                    for equation in conservation["observed"].values()
                )
            )
            simulator_record = next(
                item for item in first["evidence"] if item["id"] == "simulator-capture"
            )
            reader_counters = simulator_record["counter_snapshot"]["host_reader"]
            self.assertNotIn("read_calls", reader_counters)
            self.assertNotIn("readinto_calls", reader_counters)
            self.assertEqual(
                8,
                reader_counters["adc_frames_received"]
                + reader_counters["gpio_frames_received"],
            )
            for record in first["evidence"]:
                self.assertEqual(
                    {
                        "network": False,
                        "serial_hardware": False,
                        "firmware_upload": False,
                        "user_input": False,
                    },
                    {
                        name: record["command"][name]
                        for name in (
                            "network",
                            "serial_hardware",
                            "firmware_upload",
                            "user_input",
                        )
                    },
                )


if __name__ == "__main__":
    unittest.main()
