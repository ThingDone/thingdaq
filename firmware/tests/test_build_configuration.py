"""Tests for the pinned firmware build boundary and cooperative sketch."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from functools import partial
from pathlib import Path
from unittest.mock import patch

from firmware.tools import build_composite_usb, build_firmware

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
BUILD_HELPER_PATH = REPOSITORY_ROOT / "firmware/tools/build_firmware.py"


class BuildConfigurationTests(unittest.TestCase):
    def test_helper_pins_the_complete_target_and_export_directory(self) -> None:
        identity = build_firmware.BuildIdentity(
            source_id="a" * 64,
            build_id="thingdaq-aaaaaaaaaaaaaaaa",
            timestamp_epoch=1_700_000_000,
            timestamp_utc="2023-11-14T22:13:20Z",
        )
        command = build_firmware.compile_command(
            Path("/tools/arduino-cli"),
            identity,
            "-D__IMXRT1062__ -DTEENSYDUINO=160",
            "-Wl,--gc-sections -T/imxrt1062.ld",
        )

        self.assertEqual("teensy:avr", build_firmware.CORE_ID)
        self.assertEqual("1.62.0", build_firmware.CORE_VERSION)
        self.assertEqual(12, build_firmware.MANIFEST_SCHEMA_VERSION)
        self.assertEqual(
            "teensy:avr:teensy40:usb=serial,speed=600,opt=o2std",
            build_firmware.FQBN,
        )
        self.assertEqual("/tools/arduino-cli", command[0])
        self.assertIn("--export-binaries", command)
        self.assertEqual(
            str(build_firmware.OUTPUT_DIRECTORY),
            command[command.index("--output-dir") + 1],
        )
        self.assertEqual("compile", command[1])
        self.assertNotIn("upload", command)
        self.assertIn("--clean", command)
        self.assertEqual("all", command[command.index("--warnings") + 1])
        build_properties = [
            command[index + 1]
            for index, value in enumerate(command)
            if value == "--build-property"
        ]
        definitions = next(
            value for value in build_properties if value.startswith("build.flags.defs=")
        )
        self.assertIn("-DTHINGDAQ_SOURCE_ID_WORD0=0x" + "a" * 16 + "ULL", definitions)
        self.assertIn("-DTHINGDAQ_SOURCE_ID_WORD3=0x" + "a" * 16 + "ULL", definitions)
        self.assertIn("-DTHINGDAQ_BUILD_EPOCH=1700000000ULL", definitions)
        self.assertIn("-DTHINGDAQ_BUILD_YEAR=2023U", definitions)
        self.assertIn("-DTHINGDAQ_BUILD_SECOND=20U", definitions)
        self.assertIn("-DTHINGDAQ_OPTIMIZATION_O2STD=1", definitions)
        self.assertEqual(
            "600000000", build_firmware.EXPECTED_BUILD_PROPERTIES["build.fcpu"]
        )
        self.assertIn("-DTHINGDAQ_EXPERIMENT_CPU_HZ=600000000U", definitions)
        for private in ("GPIO_RLE", "ADC_PACK12", "DEFERRED_CODECS"):
            self.assertNotIn(private, definitions)
        linker_flags = next(
            value for value in build_properties if value.startswith("build.flags.ld=")
        )
        self.assertIn("-Wl,--gc-sections -T/imxrt1062.ld", linker_flags)
        self.assertIn(
            f"-Wl,-Map={build_firmware.OUTPUT_DIRECTORY / build_firmware.LINKER_MAP_NAME},--cref",
            linker_flags,
        )

    def test_public_policy_and_source_identity_cover_v3_inputs(self) -> None:
        from dataclasses import asdict

        from thingdone_daq import ThingDAQ, V3Settings

        contract = json.loads(
            (REPOSITORY_ROOT / "protocol/protocol-v3.json").read_text()
        )
        policy = build_firmware.public_build_policy()
        self.assertEqual(contract["defaults"], policy["defaults"])
        self.assertEqual(contract["defaults"], asdict(V3Settings.defaults()))
        self.assertEqual(600_000_000, policy["clocks"]["cpu_clock_hz"])
        self.assertEqual([1, 4, 0], policy["firmware_version"])
        self.assertEqual(3, policy["protocol_version"])
        self.assertEqual("NOT_RUN", policy["qualification"])
        self.assertEqual(48, len(policy["configurations"]))
        with ThingDAQ.simulated(protocol_version=3) as daq:
            applied = daq.configure()
            self.assertEqual(policy["defaults"], asdict(applied.settings))
            self.assertEqual(policy["clocks"], asdict(applied.clocks))
            self.assertEqual(applied, daq.get_settings())
            self.assertEqual(
                policy["configurations"],
                [asdict(value) for value in daq.get_capabilities().configurations],
            )
        inputs = build_firmware.collect_source_files()
        for name, digest in policy["input_sha256"].items():
            path = REPOSITORY_ROOT / name
            self.assertIn(path, inputs)
            self.assertEqual(build_firmware.sha256(path), digest)
        # Mutating each policy/recipe input must change the actual content hash.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            copies = []
            for name in policy["input_sha256"]:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes((REPOSITORY_ROOT / name).read_bytes())
                copies.append(path)
            original = build_firmware.source_fingerprint(copies, root=root)
            for path in copies:
                content = path.read_bytes()
                path.write_bytes(content + b"\n")
                self.assertNotEqual(
                    original, build_firmware.source_fingerprint(copies, root=root)
                )
                path.write_bytes(content)
        with (
            patch.dict(
                build_firmware.EXPECTED_BUILD_PROPERTIES, {"build.fcpu": "450000000"}
            ),
            self.assertRaisesRegex(build_firmware.BuildError, "board policy"),
        ):
            build_firmware.public_build_policy()
        with patch.object(build_firmware, "PUBLIC_V3_BUILD", False):
            self.assertFalse(build_firmware.public_build_policy()["enabled"])

    def test_memory_summary_is_recorded_exactly(self) -> None:
        summary = build_firmware.parse_memory_usage(
            """Memory Usage on Teensy 4.0:
  FLASH: code:22368, data:4040, headers:8404   free for files:1996804
   RAM1: variables:10080, code:20648, padding:12120   free for local variables:481440
   RAM2: variables:12416  free for malloc/new:511872
"""
        )

        self.assertEqual(22_368, summary["flash"]["code_bytes"])
        self.assertEqual(4_040, summary["flash"]["data_bytes"])
        self.assertEqual(10_080, summary["ram1"]["variables_bytes"])
        self.assertEqual(12_416, summary["ram2"]["variables_bytes"])
        build_firmware.validate_memory_headroom(summary)
        with self.assertRaisesRegex(build_firmware.BuildError, "missing ram2"):
            build_firmware.parse_memory_usage(
                "FLASH: code:1, data:2, headers:3 free for files:4\nRAM1: variables:5, code:6, padding:7 free for local variables:8"
            )

        summary["ram1"]["free_for_locals_bytes"] = 32_767
        with self.assertRaisesRegex(build_firmware.BuildError, "locals/stack"):
            build_firmware.validate_memory_headroom(summary)
        # A second ITCM bank costs 32 KiB of stack: 64 B left must not pass.
        summary["ram1"]["free_for_locals_bytes"] = 64
        with self.assertRaisesRegex(build_firmware.BuildError, "only 64 bytes"):
            build_firmware.validate_memory_headroom(summary)
        summary["ram1"]["free_for_locals_bytes"] = 32_768
        summary["ram2"]["free_for_heap_bytes"] = 4_095
        with self.assertRaisesRegex(build_firmware.BuildError, "RAM2.*heap"):
            build_firmware.validate_memory_headroom(summary)

    def test_checksum_table_provenance_requires_flash_residency(self) -> None:
        symbols = (
            "00000304 00000104 T "
            "thingdaq::checksum::adler32(unsigned char const*, unsigned int)\n"
            "00000408 00000134 T "
            "thingdaq::checksum::crc32c(unsigned char const*, unsigned int)\n"
            "0000053c 00000134 T "
            "thingdaq::checksum::crc32IsoHdlc(unsigned char const*, unsigned int)\n"
            "00000670 00000054 T "
            "thingdaq::checksum::compute(thingdaq::checksum::Algorithm, "
            "unsigned char const*, unsigned int, unsigned long&)\n"
            "60002000 00002000 u "
            "thingdaq::checksum::detail::kCrc32cTable\n"
            "60004000 00002000 u "
            "thingdaq::checksum::detail::kCrc32IsoHdlcTable"
        )
        resources = build_firmware.checksum_resource_usage(symbols)

        self.assertEqual(16_384, resources["total_table_flash_bytes"])
        self.assertEqual(876, resources["total_implementation_code_bytes"])
        self.assertEqual(0, resources["total_table_ram_bytes"])
        self.assertEqual(
            8_192,
            resources["algorithms"]["CRC32C"]["table_flash_bytes"],
        )
        with self.assertRaisesRegex(build_firmware.BuildError, "not resident"):
            build_firmware.checksum_resource_usage(
                symbols.replace("60002000", "20002000")
            )
        with self.assertRaisesRegex(build_firmware.BuildError, "missing"):
            build_firmware.checksum_resource_usage("\n".join(symbols.splitlines()[:-1]))

    def test_benchmark_buffer_provenance_requires_real_regions(self) -> None:
        symbols = (
            "200012c0 00069000 B thingdaq_packet_storage_primary\n"
            "200012c0 00001000 B "
            "thingdaq::benchmark::g_checksum_benchmark_dtcm_buffer\n"
            "20200000 00001000 B "
            "thingdaq::benchmark::g_checksum_benchmark_ocram_buffer"
        )
        resources = build_firmware.benchmark_buffer_usage(symbols)

        self.assertEqual(8_192, resources["working_ram_bytes"])
        self.assertEqual("0x200012c0", resources["regions"]["DTCM_PACKET"]["address"])
        self.assertEqual(
            "DTCM_PRIMARY_PACKET_PAGE_0",
            resources["regions"]["DTCM_PACKET"]["physical_allocation"],
        )
        self.assertEqual("0x20200000", resources["regions"]["OCRAM_DMA"]["address"])
        with self.assertRaisesRegex(build_firmware.BuildError, "outside"):
            build_firmware.benchmark_buffer_usage(
                symbols.replace("20200000 00001000", "20002000 00001000")
            )
        with self.assertRaisesRegex(build_firmware.BuildError, "missing"):
            build_firmware.benchmark_buffer_usage(symbols.splitlines()[0])

    def test_packet_buffer_provenance_requires_split_target_regions(self) -> None:
        symbols = (
            "200022c0 00069000 B thingdaq_packet_storage_primary\n"
            "20200000 0005f000 b (anonymous namespace)::packet_storage_reserve"
        )
        resources = build_firmware.packet_buffer_usage(symbols)

        self.assertEqual(200, resources["total_frames"])
        self.assertEqual(819_200, resources["total_bytes"])
        self.assertEqual("0x200022c0", resources["banks"]["DTCM_PRIMARY"]["address"])
        self.assertEqual("0x20200000", resources["banks"]["OCRAM_RESERVE"]["address"])
        with self.assertRaisesRegex(build_firmware.BuildError, "outside"):
            build_firmware.packet_buffer_usage(
                symbols.replace("20200000 0005f000", "2006c4c0 0005f000")
            )
        with self.assertRaisesRegex(build_firmware.BuildError, "missing"):
            build_firmware.packet_buffer_usage(symbols.splitlines()[0])

    def test_packet_retention_is_exact_for_every_profile_and_mode(self) -> None:
        packet_buffers = {"total_frames": 200}
        retention = build_firmware.packet_retention_usage(packet_buffers)

        self.assertEqual(100, retention["combined_complete_intervals"])
        self.assertEqual(0, retention["capacity"]["delta_frames"])
        self.assertTrue(retention["raw_ring_overlay_preserves_packet_capacity"])
        self.assertEqual(5, len(retention["profiles"]))
        expected = [
            (101_200, 50_600),
            (202_400, 101_200),
            (404_800, 202_400),
            (809_600, 404_800),
        ]
        for profile, (disabled_us, input_us) in zip(retention["profiles"], expected):
            self.assertEqual(
                disabled_us,
                profile["modes"]["DISABLED"]["combined_retention_us"],
            )
            self.assertEqual(
                input_us,
                profile["modes"]["INPUT"]["combined_retention_us"],
            )
        with self.assertRaisesRegex(
            build_firmware.BuildError, "without a documented capacity-change note"
        ):
            build_firmware.packet_retention_usage({"total_frames": 199})

        mismatched_contract = build_firmware._protocol_v2_contract()
        mismatched_contract["combined_acquisition"] = {
            **mismatched_contract["combined_acquisition"],
            "packet_buffer_count": 198,
        }
        with self.assertRaisesRegex(
            build_firmware.BuildError, "disagrees with the experimental protocol"
        ):
            build_firmware.packet_retention_usage(packet_buffers, mismatched_contract)

    def test_auxiliary_resource_manifest_matches_pinned_registry(self) -> None:
        resources = build_firmware.auxiliary_input_resource_contract()

        self.assertEqual(list(range(16, 24)), resources["pins"])
        self.assertEqual(
            [23, 22, 17, 16, 26, 27, 24, 25],
            resources["gpio1_bits_by_wire_bit"],
        )
        self.assertEqual(0x0FC30000, resources["gpio1_capture_mask"])
        self.assertEqual(1, resources["auxiliary_xbar_output"])
        self.assertEqual(31, resources["auxiliary_dmamux_source"])
        self.assertEqual(3, resources["auxiliary_edma_channel"])
        self.assertEqual([3, 2, 1, 0], resources["edma_priorities"])
        self.assertEqual(
            {"irq": 3, "vector": 19, "priority": 64},
            resources["auxiliary_dma_interrupt"],
        )
        self.assertEqual(
            "0xff00",
            resources["shared_xbar_selector"]["auxiliary_rmw_mask"],
        )

    def test_gpio_clock_diagnostic_buffer_requires_isolated_ocram_line(self) -> None:
        symbols = (
            "2025f000 00000020 B thingdaq::gpio_clock::g_gpio_clock_diagnostic_buffer"
        )
        resource = build_firmware.gpio_clock_diagnostic_buffer_usage(symbols)

        self.assertEqual(32, resource["bytes"])
        self.assertEqual("0x2025f000", resource["address"])
        with self.assertRaisesRegex(build_firmware.BuildError, "cache-line aligned"):
            build_firmware.gpio_clock_diagnostic_buffer_usage(
                symbols.replace("2025f000", "2025f004")
            )
        with self.assertRaisesRegex(build_firmware.BuildError, "outside"):
            build_firmware.gpio_clock_diagnostic_buffer_usage(
                symbols.replace("2025f000", "2005f000")
            )
        with self.assertRaisesRegex(build_firmware.BuildError, "missing"):
            build_firmware.gpio_clock_diagnostic_buffer_usage("")

    def test_raw_gpio_dma_buffers_require_exact_aligned_ocram_storage(self) -> None:
        symbols = (
            "200012c0 00001000 B "
            "thingdaq::benchmark::g_checksum_benchmark_dtcm_buffer\n"
            "20240000 00001000 B "
            "thingdaq::benchmark::g_checksum_benchmark_ocram_buffer\n"
            "2025f020 0000fd00 B "
            "thingdaq::gpio_capture::g_gpio_raw_dma_buffers\n"
            "2026ed20 00000020 B "
            "thingdaq::gpio_capture::g_gpio_raw_dma_overflow_sink\n"
            "2026ed40 000000a0 B "
            "thingdaq::gpio_capture::g_gpio_raw_dma_descriptors"
        )
        resources = build_firmware.gpio_raw_dma_buffer_usage(symbols)

        self.assertEqual(64_960, resources["total_bytes"])
        self.assertEqual("0x2025f020", resources["allocations"]["RING"]["address"])
        self.assertEqual(160, resources["allocations"]["DESCRIPTORS"]["bytes"])
        self.assertEqual(
            "0x20266ea0",
            resources["mode_views"]["INPUT"]["AUXILIARY"]["RING"]["address"],
        )
        self.assertEqual(
            32_384,
            resources["mode_views"]["INPUT"]["AUXILIARY"]["RING"]["bytes"],
        )
        self.assertEqual(
            "0x20240300",
            resources["mode_views"]["INPUT"]["AUXILIARY"]["DESCRIPTORS"]["address"],
        )
        self.assertEqual(
            "0x202403c0",
            resources["mode_views"]["INPUT"]["AUXILIARY"]["OVERFLOW_SINK"]["address"],
        )
        self.assertEqual(
            "0x202403a0",
            resources["mode_views"]["INPUT"]["PRIMARY"]["OVERFLOW_SINK"]["address"],
        )
        self.assertEqual(992, resources["shared_input_workspace"]["active_bytes"])
        self.assertEqual(4, len(resources["shared_input_workspace"]["views"]))
        self.assertFalse(resources["packet_storage_repartitioned"])
        with self.assertRaisesRegex(build_firmware.BuildError, "cache-line aligned"):
            build_firmware.gpio_raw_dma_buffer_usage(
                symbols.replace("2026ed40 000000a0", "2026ed44 000000a0")
            )
        with self.assertRaisesRegex(build_firmware.BuildError, "outside"):
            build_firmware.gpio_raw_dma_buffer_usage(
                symbols.replace("2025f020 0000fd00", "2005f020 0000fd00")
            )
        with self.assertRaisesRegex(build_firmware.BuildError, "missing"):
            build_firmware.gpio_raw_dma_buffer_usage(symbols.splitlines()[0])

    def test_paired_join_state_requires_exact_aligned_ocram_reservation(self) -> None:
        symbols = (
            "200012c0 00001000 B "
            "thingdaq::benchmark::g_checksum_benchmark_dtcm_buffer\n"
            "20240000 00001000 B "
            "thingdaq::benchmark::g_checksum_benchmark_ocram_buffer"
        )
        resource = build_firmware.gpio_paired_join_state_usage(symbols)

        self.assertEqual(768, resource["bytes"])
        self.assertEqual("0x20240000", resource["address"])
        self.assertEqual("CHECKSUM_BENCHMARK_OCRAM", resource["physical_allocation"])
        with self.assertRaisesRegex(build_firmware.BuildError, "cache-line aligned"):
            build_firmware.gpio_paired_join_state_usage(
                symbols.replace("20240000 00001000", "20240004 00001000")
            )
        with self.assertRaisesRegex(build_firmware.BuildError, "missing"):
            build_firmware.gpio_paired_join_state_usage("")

    def test_auxiliary_workspace_rejects_overlapping_views(self) -> None:
        symbols = (
            "200012c0 00001000 B "
            "thingdaq::benchmark::g_checksum_benchmark_dtcm_buffer\n"
            "20240000 00001000 B "
            "thingdaq::benchmark::g_checksum_benchmark_ocram_buffer"
        )
        with (
            patch.object(build_firmware, "GPIO_AUX_DESCRIPTOR_OFFSET", 736),
            self.assertRaisesRegex(build_firmware.BuildError, "overlaps"),
        ):
            build_firmware.auxiliary_input_workspace_usage(symbols)

    def test_adc_dma_buffers_require_exact_aligned_ocram_storage(self) -> None:
        symbols = (
            "20277000 00007f00 B "
            "thingdaq::adc_capture::g_adc_dma_buffers\n"
            "2027ef00 00000020 B "
            "thingdaq::adc_capture::g_adc_dma_overflow_sink\n"
            "2027ef20 00000300 B "
            "thingdaq::adc_capture::g_adc_dma_descriptors"
        )
        resources = build_firmware.adc_dma_buffer_usage(symbols)

        self.assertEqual(33_312, resources["total_bytes"])
        self.assertEqual("0x20277000", resources["allocations"]["RING"]["address"])
        self.assertEqual(768, resources["allocations"]["DESCRIPTORS"]["bytes"])
        with self.assertRaisesRegex(build_firmware.BuildError, "cache-line aligned"):
            build_firmware.adc_dma_buffer_usage(
                symbols.replace("2027ef20 00000300", "2027ef24 00000300")
            )
        with self.assertRaisesRegex(build_firmware.BuildError, "outside"):
            build_firmware.adc_dma_buffer_usage(
                symbols.replace("20277000 00007f00", "20077000 00007f00")
            )
        with self.assertRaisesRegex(build_firmware.BuildError, "missing"):
            build_firmware.adc_dma_buffer_usage(symbols.splitlines()[0])

    def test_packed_gpio_ring_requires_exact_aligned_ocram_storage(self) -> None:
        symbols = "2026ede0 00003f80 B thingdaq::gpio_packer::g_gpio_packed_buffers"
        resource = build_firmware.gpio_packed_buffer_usage(symbols)

        self.assertEqual(16_256, resource["bytes"])
        self.assertEqual(4, resource["buffers"])
        self.assertEqual(4_064, resource["stride_bytes"])
        self.assertEqual("0x2026ede0", resource["address"])
        self.assertEqual(2, resource["mode_layouts"]["INPUT"]["gpio_item_bytes"])
        self.assertFalse(resource["storage_repartitioned"])
        with self.assertRaisesRegex(build_firmware.BuildError, "cache-line aligned"):
            build_firmware.gpio_packed_buffer_usage(
                symbols.replace("2026ede0", "2026ede4")
            )
        with self.assertRaisesRegex(build_firmware.BuildError, "outside"):
            build_firmware.gpio_packed_buffer_usage(
                symbols.replace("2026ede0", "2006ede0")
            )
        with self.assertRaisesRegex(build_firmware.BuildError, "missing"):
            build_firmware.gpio_packed_buffer_usage("")

    def test_unstaged_build_cannot_replace_corrected_export(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            export = Path(directory)
            files = {
                path: b"corrected Serial"
                for path in (
                    export / build_firmware.MANIFEST_NAME,
                    export / "firmware.ino.hex",
                    export / build_firmware.LINKER_MAP_NAME,
                )
            }
            for path, content in files.items():
                path.write_bytes(content)
            with (
                patch.object(build_firmware, "OUTPUT_DIRECTORY", export),
                patch.object(
                    build_firmware.shutil, "which", return_value="/tools/arduino-cli"
                ),
                patch.object(
                    build_firmware,
                    "run_command",
                    side_effect=AssertionError("unstaged tool invocation"),
                ),
            ):
                with self.assertRaisesRegex(build_firmware.BuildError, "staged"):
                    build_firmware.build("arduino-cli")
                with self.assertRaisesRegex(build_firmware.BuildError, "separate"):
                    build_firmware.build("arduino-cli", legacy_output=export)
                with self.assertRaisesRegex(
                    build_firmware.BuildError, "corrected Serial"
                ):
                    build_firmware.build(
                        "arduino-cli",
                        workspace=export / "private",
                        standard_export=True,
                        profile=build_composite_usb.pinned_profile("upstream"),
                    )
            self.assertEqual(files, {path: path.read_bytes() for path in files})

    def test_core_mismatch_stops_before_compile_or_upload(self) -> None:
        responses = [
            subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout="arduino-cli Version: 1.4.1\n",
                stderr="",
            ),
            subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=(
                    '{"platforms": [{"id": "teensy:avr", '
                    '"installed_version": "1.61.0"}]}\n'
                ),
                stderr="",
            ),
        ]

        with (
            patch.object(
                build_firmware.shutil,
                "which",
                return_value="/tools/arduino-cli",
            ),
            patch.object(
                build_firmware,
                "run_command",
                side_effect=responses,
            ) as run_command,
            self.assertRaisesRegex(
                build_firmware.BuildError,
                "requires teensy:avr 1.62.0",
            ),
        ):
            build_firmware.build(
                "arduino-cli",
                workspace=Path("/private"),
                profile=build_composite_usb.pinned_profile("serial"),
            )

        commands = [call.args[0] for call in run_command.call_args_list]
        self.assertEqual(2, len(commands))
        self.assertFalse(any("compile" in command for command in commands))
        self.assertFalse(any("upload" in command for command in commands))

    def test_core_inventory_must_report_the_pinned_version(self) -> None:
        inventory = {
            "platforms": [
                {"id": "arduino:avr", "installed_version": "1.8.6"},
                {"id": "teensy:avr", "installed_version": "1.62.0"},
            ]
        }

        self.assertEqual(
            "1.62.0",
            build_firmware.installed_core_version(inventory, "teensy:avr"),
        )
        self.assertIsNone(
            build_firmware.installed_core_version(inventory, "missing:core")
        )

    def test_source_fingerprint_is_path_aware_and_timestamp_independent(self) -> None:
        with tempfile.TemporaryDirectory(prefix="thingdaq-source-") as directory:
            root = Path(directory)
            first = root / "first.h"
            second = root / "second.h"
            first.write_bytes(b"same bytes\n")
            second.write_bytes(b"same bytes\n")

            first_hash = build_firmware.source_fingerprint([first], root=root)
            repeated_hash = build_firmware.source_fingerprint([first], root=root)
            second_hash = build_firmware.source_fingerprint([second], root=root)

        self.assertEqual(first_hash, repeated_hash)
        self.assertNotEqual(first_hash, second_hash)

    def test_standard_build_selects_auto_and_overrides_have_distinct_ids(self) -> None:
        self.assertEqual(build_firmware.parse_args([]).carrier, "auto")
        workspace, profile = Path("/private"), object()
        with (
            patch.object(
                build_composite_usb, "stage_profile", return_value=(workspace, profile)
            ) as stage,
            patch.object(build_firmware, "build") as build,
        ):
            self.assertEqual(build_firmware.main([]), 0)
            stage.assert_called_once_with(
                build_firmware.OUTPUT_DIRECTORY.parent / "staged-cores",
                Path.home() / ".arduino15",
                "serial",
            )
            build.assert_called_once_with(
                "arduino-cli",
                workspace=workspace,
                profile=profile,
                standard_export=True,
                carrier="auto",
            )
            build.reset_mock()
            self.assertEqual(
                build_firmware.main(
                    [
                        "--carrier",
                        "rev-c",
                        "--working",
                        "work",
                        "--arduino-data",
                        "data",
                    ]
                ),
                0,
            )
            stage.assert_called_with(Path("work"), Path("data"), "serial")
            build.assert_called_once_with(
                "arduino-cli",
                workspace=workspace,
                profile=profile,
                standard_export=False,
                carrier="rev-c",
            )
        for platform_hash in (None, "aa" * 32):
            identity = partial(
                build_firmware.build_identity,
                {"SOURCE_DATE_EPOCH": "0"},
                inputs=(BUILD_HELPER_PATH,),
                platform_hash=platform_hash,
            )

            self.assertEqual(identity(), identity(carrier="auto"))
            self.assertEqual(
                len({identity(carrier=c).build_id for c in build_firmware.CARRIERS}), 3
            )
            with self.assertRaisesRegex(build_firmware.BuildError, "unknown carrier"):
                identity(carrier="unknown")

    def test_source_date_epoch_is_validated_and_formatted_in_utc(self) -> None:
        epoch = build_firmware.resolve_build_epoch({"SOURCE_DATE_EPOCH": "0"})
        self.assertEqual(0, epoch)
        with self.assertRaisesRegex(build_firmware.BuildError, "decimal integer"):
            build_firmware.resolve_build_epoch({"SOURCE_DATE_EPOCH": "tomorrow"})

    def test_resolved_target_properties_fail_closed(self) -> None:
        properties = {
            **build_firmware.EXPECTED_BUILD_PROPERTIES,
            "build.flags.defs": "-D__IMXRT1062__ -DTEENSYDUINO=160",
            "build.flags.cpp": "-std=gnu++17 -fno-exceptions",
        }
        build_firmware.validate_build_properties(properties)

        properties["build.fcpu"] = "528000000"
        with self.assertRaisesRegex(build_firmware.BuildError, "build.fcpu"):
            build_firmware.validate_build_properties(properties)

    def test_sketch_boot_is_independent_of_host_open_and_has_no_banner(self) -> None:
        sketch = (REPOSITORY_ROOT / "firmware/firmware.ino").read_text(encoding="utf-8")
        usb_adapter = (REPOSITORY_ROOT / "firmware/src/teensy_usb.cpp").read_text(
            encoding="utf-8"
        )
        usb_header = (REPOSITORY_ROOT / "firmware/src/teensy_usb.h").read_text(
            encoding="utf-8"
        )

        self.assertNotIn("kBuildId[] =", sketch)
        self.assertIn('include "src/firmware_runtime.h"', sketch)
        self.assertIn('include "src/teensy_usb.h"', sketch)
        self.assertIn("firmware_runtime.begin", sketch)
        self.assertIn("hardwareSerialNumber()", sketch)
        self.assertIn("firmware_runtime.service()", sketch)
        self.assertNotIn("while (!Serial", sketch)
        self.assertNotIn("Serial.begin(115200)", sketch)
        self.assertNotIn("Serial.print", sketch)
        self.assertIn('include "firmware_identity.h"', usb_header)
        self.assertIn("usb_string_product_name =", usb_adapter)
        self.assertNotIn("usb_string_serial_number =", usb_adapter)


if __name__ == "__main__":
    unittest.main()
