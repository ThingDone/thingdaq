"""Host-compiled isolation checks for the target GPIO register route."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
FIRMWARE_SOURCE = REPOSITORY_ROOT / "firmware/src"
FAKE_TEENSY_INCLUDE = REPOSITORY_ROOT / "firmware/tests/fakes/teensy40"
CPP_TEST = REPOSITORY_ROOT / "firmware/tests/gpio_register_configuration_test.cpp"
BARE_PACKED_FLAGS = [
    "-DTHINGDAQ_EXPERIMENTAL_COMPOSITE_RATES=1",
    "-DTHINGDAQ_GPIO8_INDEX=1",
    "-DTHINGDAQ_CARRIER_REV_C=0",
    "-DUSB_THINGDAQ_COMPOSITE",
]


class GpioRegisterConfigurationTests(unittest.TestCase):
    def test_standard_image_handles_bare_and_rev_c_inputs(self) -> None:
        self.check_registers([])

    def test_strict_rev_c_requires_the_board_pulls(self) -> None:
        self.check_registers(["-DTHINGDAQ_REQUIRE_REV_C=1"])

    def test_bare_override_never_probes_the_control_pins(self) -> None:
        self.check_registers(["-DTHINGDAQ_CARRIER_REV_C=0"])

    def test_indexed_minimum_load(self):
        self.check_registers(
            [
                "-DTHINGDAQ_EXPERIMENTAL_COMPOSITE_RATES=1",
                "-DTHINGDAQ_GPIO8_INDEX=1",
                "-DUSB_THINGDAQ_COMPOSITE",
                "-DTHINGDAQ_EXPERIMENT_CPU_HZ=600000000U",
            ]
        )

    def test_packed_gpio2_control(self) -> None:
        self.check_registers([*BARE_PACKED_FLAGS, "-DTHINGDAQ_GPIO2_TEST=1"])

    def test_flexio4_capture_and_dma_handoffs(self) -> None:
        self.check_registers(
            [
                *BARE_PACKED_FLAGS,
                "-DTHINGDAQ_RELEASE_FIXED_1MHZ=1",
                "-DTHINGDAQ_FLEXIO4=1",
                "-DTHINGDAQ_GPIO4_MASK=31",
            ],
            extra_sources=("gpio_clock_diagnostic.cpp", "protocol.cpp", "checksum.cpp"),
        )

    def check_registers(
        self, flags: list[str], *, extra_sources: tuple[str, ...] = ()
    ) -> None:
        compiler = shutil.which("g++")
        if compiler is None:
            self.skipTest("g++ is required for target-register adapter tests")

        with tempfile.TemporaryDirectory(
            prefix="thingdaq-gpio-registers-"
        ) as directory:
            executable = Path(directory) / "gpio-register-configuration-test"
            compiled = subprocess.run(
                [
                    compiler,
                    *flags,
                    "-std=c++17",
                    "-O3",
                    "-flto",
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    "-Wconversion",
                    "-Wsign-conversion",
                    "-pedantic",
                    "-fno-exceptions",
                    "-fno-rtti",
                    f"-I{FAKE_TEENSY_INCLUDE}",
                    f"-I{FIRMWARE_SOURCE}",
                    str(CPP_TEST),
                    str(FIRMWARE_SOURCE / "gpio_raw_capture.cpp"),
                    str(FIRMWARE_SOURCE / "gpio_dual_bank_capture.cpp"),
                    str(FIRMWARE_SOURCE / "variable_rate_scheduler.cpp"),
                    str(FIRMWARE_SOURCE / "statistics.cpp"),
                    *(str(FIRMWARE_SOURCE / name) for name in extra_sources),
                    "-o",
                    str(executable),
                ],
                capture_output=True,
                check=False,
                text=True,
            )
            self.assertEqual(0, compiled.returncode, compiled.stdout + compiled.stderr)
            completed = subprocess.run(
                [str(executable)],
                timeout=10,
                capture_output=True,
                check=False,
                text=True,
            )
            self.assertEqual(
                0, completed.returncode, completed.stdout + completed.stderr
            )


if __name__ == "__main__":
    unittest.main()
