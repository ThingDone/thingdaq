"""Host-compiled integration checks for the cooperative firmware runtime."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
FIRMWARE_DIRECTORY = REPOSITORY_ROOT / "firmware"
FIRMWARE_SOURCE = FIRMWARE_DIRECTORY / "src"
CPP_TEST = FIRMWARE_DIRECTORY / "tests/firmware_runtime_test.cpp"
PORTABLE_SOURCES = (
    FIRMWARE_SOURCE / "acquisition_controller.h",
    FIRMWARE_SOURCE / "acquisition_controller.cpp",
    FIRMWARE_SOURCE / "firmware_runtime.h",
    FIRMWARE_SOURCE / "firmware_runtime.cpp",
    FIRMWARE_SOURCE / "adc_initializer.h",
    FIRMWARE_SOURCE / "adc_initializer.cpp",
    FIRMWARE_SOURCE / "adc_trigger.h",
    FIRMWARE_SOURCE / "adc_trigger.cpp",
    FIRMWARE_SOURCE / "adc_frame_packer.h",
    FIRMWARE_SOURCE / "adc_frame_packer.cpp",
    FIRMWARE_SOURCE / "packet_buffer_pipeline.h",
    FIRMWARE_SOURCE / "packet_buffer_pipeline.cpp",
    FIRMWARE_SOURCE / "rle_encoder.cpp",
    FIRMWARE_SOURCE / "synthetic_source.h",
    FIRMWARE_SOURCE / "synthetic_source.cpp",
    FIRMWARE_SOURCE / "gpio_raw_capture.h",
    FIRMWARE_SOURCE / "gpio_batch_packer.h",
    FIRMWARE_SOURCE / "gpio_batch_packer.cpp",
    FIRMWARE_SOURCE / "gpio_dual_bank_capture.h",
    FIRMWARE_SOURCE / "gpio_dual_bank_capture.cpp",
    FIRMWARE_SOURCE / "gpio_dual_bank_packer.h",
    FIRMWARE_SOURCE / "gpio_dual_bank_packer.cpp",
    FIRMWARE_SOURCE / "variable_rate_scheduler.h",
    FIRMWARE_SOURCE / "variable_rate_scheduler.cpp",
    FIRMWARE_SOURCE / "gpio_capture_diagnostic.h",
    FIRMWARE_SOURCE / "gpio_capture_diagnostic.cpp",
)


COMPILE_SOURCES = tuple(
    FIRMWARE_SOURCE / name
    for name in (
        "acquisition_controller.cpp",
        "firmware_runtime.cpp",
        "adc_initializer.cpp",
        "adc_trigger.cpp",
        "adc_dma_capture.cpp",
        "adc_frame_packer.cpp",
        "packet_buffer_pipeline.cpp",
        "rle_encoder.cpp",
        "synthetic_source.cpp",
        "control_state.cpp",
        "usb_transport.cpp",
        "statistics.cpp",
        "protocol.cpp",
        "checksum.cpp",
        "checksum_benchmark.cpp",
        "gpio_clock_diagnostic.cpp",
        "gpio_raw_capture.cpp",
        "gpio_batch_packer.cpp",
        "gpio_dual_bank_capture.cpp",
        "gpio_dual_bank_packer.cpp",
        "variable_rate_scheduler.cpp",
        "gpio_capture_diagnostic.cpp",
    )
)


class FirmwareRuntimeTests(unittest.TestCase):
    def test_runtime_integrates_the_complete_control_plane(self) -> None:
        self.check_runtime(CPP_TEST)

    def test_dma_fault_recovery_without_completion(self) -> None:
        self.check_dma_runtime()

    def test_composite_adc_dma_request_routing(self) -> None:
        self.check_dma_runtime("-DTHINGDAQ_EXPERIMENTAL_COMPOSITE_RATES=1")

    def check_dma_runtime(self, *extra: str) -> None:
        for release in (0, 1):
            with self.subTest(release=release):
                self.check_runtime(
                    CPP_TEST.with_name("dma_fault_runtime_test.cpp"),
                    f"-I{CPP_TEST.parent / 'fakes/teensy40'}",
                    f"-DTHINGDAQ_RELEASE_FIXED_1MHZ={release}",
                    *extra,
                )

    def check_runtime(self, source: Path, *extra: str) -> None:
        compiler = shutil.which("g++")
        if compiler is None:
            self.skipTest("g++ is required for portable firmware tests")

        with tempfile.TemporaryDirectory(prefix="thingdaq-runtime-") as directory:
            executable = Path(directory) / "firmware-runtime-test"
            compile_result = subprocess.run(
                [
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
                    f"-I{FIRMWARE_SOURCE}",
                    str(source),
                    *extra,
                    *(str(path) for path in COMPILE_SOURCES),
                    "-o",
                    str(executable),
                ],
                capture_output=True,
                check=False,
                text=True,
            )
            self.assertEqual(
                0,
                compile_result.returncode,
                compile_result.stdout + compile_result.stderr,
            )
            run_result = subprocess.run(
                [str(executable)],
                timeout=15,
                capture_output=True,
                check=False,
                text=True,
            )
            print(run_result.stderr)
            self.assertEqual(
                0,
                run_result.returncode,
                run_result.stdout + run_result.stderr,
            )

    def test_runtime_is_portable_and_sketch_stays_thin(self) -> None:
        runtime_source = "\n".join(
            path.read_text(encoding="utf-8") for path in PORTABLE_SOURCES
        )
        sketch = (FIRMWARE_DIRECTORY / "firmware.ino").read_text(encoding="utf-8")
        forbidden = (
            "#include <Arduino",
            "std::vector",
            "std::string",
            "malloc(",
            "calloc(",
            "realloc(",
            "free(",
            "operator new",
            "delay(",
            "yield(",
            "Serial.",
            "attachInterrupt",
            "IntervalTimer",
        )
        for token in forbidden:
            with self.subTest(token=token):
                self.assertNotIn(token, runtime_source)

        self.assertIn('include "src/firmware_runtime.h"', sketch)
        self.assertIn('include "src/teensy_clock.h"', sketch)
        self.assertIn('include "src/teensy_usb.h"', sketch)
        self.assertIn("TeensyAcquisitionByteStream acquisition_stream", sketch)
        self.assertIn("FirmwareRuntime", sketch)
        self.assertIn("hardwareSerialNumber()", sketch)
        self.assertIn("firmware_runtime.service()", sketch)
        self.assertNotIn("Serial.", sketch)
        self.assertLessEqual(len(sketch.splitlines()), 65)


if __name__ == "__main__":
    unittest.main()
