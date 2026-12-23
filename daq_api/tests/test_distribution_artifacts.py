"""Acceptance tests for built wheel/sdist contents and console metadata."""

from __future__ import annotations

import configparser
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from email import policy
from email.parser import Parser
from pathlib import Path, PurePosixPath
from textwrap import dedent
from typing import ClassVar

from test_documentation_integrity import CURRENT_GUIDES, guide_cli_commands
from thingdone_daq import __version__

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
TEXT_MEMBER_SUFFIXES = {".cfg", ".md", ".py", ".toml", ".txt"}
FORBIDDEN_PATH_PARTS = {
    "build",
    "captures",
    "credentials",
    "dist",
    "secrets",
    "tests",
}
FORBIDDEN_PRIVATE_SUFFIXES = {
    ".bin",
    ".csv",
    ".elf",
    ".hex",
    ".json",
    ".key",
    ".map",
    ".npy",
    ".npz",
    ".pem",
}
PUBLICATION_COMMANDS = (
    re.compile(r"\bpython(?:3)?\s+-m\s+twine\s+upload\b", re.IGNORECASE),
    re.compile(r"\btwine\s+upload\b", re.IGNORECASE),
    re.compile(r"\buv\s+publish\b", re.IGNORECASE),
    re.compile(r"\bpoetry\s+publish\b", re.IGNORECASE),
    re.compile(r"\bhatch\s+publish\b", re.IGNORECASE),
    re.compile(r"\bflit\s+publish\b", re.IGNORECASE),
)


def _metadata(contents: bytes):  # type: ignore[no-untyped-def]
    return Parser(policy=policy.default).parsestr(contents.decode("utf-8"))


class DistributionArtifactTests(unittest.TestCase):
    """Build once, then independently inspect both distribution formats."""

    wheel_path: ClassVar[Path]
    sdist_path: ClassVar[Path]
    wheel_files: ClassVar[dict[str, bytes]]
    sdist_files: ClassVar[dict[str, bytes]]

    @classmethod
    def setUpClass(cls) -> None:
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        workspace = Path(temporary.name)
        source = workspace / "daq_api"
        shutil.copytree(
            PACKAGE_ROOT,
            source,
            ignore=shutil.ignore_patterns(
                "*.egg-info",
                "__pycache__",
                ".mypy_cache",
                ".pytest_cache",
                ".ruff_cache",
                "build",
                "dist",
            ),
        )

        # These sentinels prove the exclusion rules instead of merely relying
        # on the checkout to contain no private build inputs.
        bait = {
            ".env": "PYPI_TOKEN=must-not-ship\n",
            "calibration.json": '{"local": true}\n',
            "build/generated.py": "raise AssertionError('must not ship')\n",
            "captures/bulk-capture.bin": "bulk capture sentinel\n",
            "credentials/pypi-token.txt": "credential sentinel\n",
            "dist/old-build.whl": "old build sentinel\n",
            "src/thingdone_daq/captures/raw.npy": "bulk array sentinel\n",
            "src/thingdone_daq/credentials/operator.pem": "credential sentinel\n",
            "src/thingdone_daq/local-calibration.json": '{"local": true}\n',
        }
        for relative, contents in bait.items():
            path = source / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(contents, encoding="utf-8")

        output = workspace / "artifacts"
        environment = os.environ.copy()
        environment.update(
            {
                "PIP_DISABLE_PIP_VERSION_CHECK": "1",
                "PYTHONHASHSEED": "0",
                "SOURCE_DATE_EPOCH": "1787986800",
            }
        )
        completed = subprocess.run(
            [
                sys.executable,
                "-m",
                "build",
                "--outdir",
                str(output),
                str(source),
            ],
            cwd=workspace,
            env=environment,
            capture_output=True,
            check=False,
            text=True,
            timeout=120,
        )
        if completed.returncode:
            raise AssertionError(
                "distribution build failed:\n"
                f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
            )

        wheels = tuple(output.glob("*.whl"))
        sdists = tuple(output.glob("*.tar.gz"))
        if len(wheels) != 1 or len(sdists) != 1:
            raise AssertionError(
                f"expected one wheel and one sdist, found {wheels!r}, {sdists!r}"
            )
        cls.wheel_path = wheels[0]
        cls.sdist_path = sdists[0]

        with zipfile.ZipFile(cls.wheel_path) as archive:
            cls.wheel_files = {
                name: archive.read(name)
                for name in archive.namelist()
                if not name.endswith("/")
            }
        with tarfile.open(cls.sdist_path, "r:gz") as archive:
            cls.sdist_files = {}
            for member in archive.getmembers():
                if not member.isfile():
                    continue
                extracted = archive.extractfile(member)
                if extracted is None:
                    raise AssertionError(f"could not read sdist member {member.name}")
                parts = PurePosixPath(member.name).parts
                normalized = PurePosixPath(*parts[1:]).as_posix()
                cls.sdist_files[normalized] = extracted.read()

    def test_wheel_contains_exact_runtime_sources_and_typed_marker(self) -> None:
        expected_runtime = {
            path.relative_to(PACKAGE_ROOT / "src").as_posix()
            for path in (PACKAGE_ROOT / "src/thingdone_daq").rglob("*.py")
        }
        expected_runtime.add("thingdone_daq/py.typed")
        observed_runtime = {
            name for name in self.wheel_files if name.startswith("thingdone_daq/")
        }

        self.assertEqual(expected_runtime, observed_runtime)
        self.assertFalse(any(name.startswith("thingdaq/") for name in self.wheel_files))
        self.assertTrue(
            any(name.endswith(".dist-info/RECORD") for name in self.wheel_files)
        )

    def test_sdist_contains_runtime_and_all_examples_but_not_tests(self) -> None:
        expected_runtime = {
            "src/" + path.relative_to(PACKAGE_ROOT / "src").as_posix()
            for path in (PACKAGE_ROOT / "src/thingdone_daq").rglob("*.py")
        }
        expected_runtime.add("src/thingdone_daq/py.typed")
        expected_examples = {
            path.relative_to(PACKAGE_ROOT).as_posix()
            for path in (PACKAGE_ROOT / "examples").glob("*.py")
        }

        self.assertTrue(expected_runtime.issubset(self.sdist_files))
        self.assertTrue(expected_examples.issubset(self.sdist_files))
        self.assertTrue(
            {
                "LICENSE",
                "MANIFEST.in",
                "README.md",
                "CHANGELOG.md",
                "pyproject.toml",
                "PKG-INFO",
            }.issubset(self.sdist_files)
        )

    def test_license_is_included_in_both_distribution_formats(self) -> None:
        expected = (PACKAGE_ROOT / "LICENSE").read_bytes()
        wheel_license_names = [
            name
            for name in self.wheel_files
            if name.endswith(".dist-info/licenses/LICENSE")
        ]

        self.assertEqual(1, len(wheel_license_names))
        self.assertEqual(expected, self.wheel_files[wheel_license_names[0]])
        self.assertEqual(expected, self.sdist_files["LICENSE"])

    def test_archive_metadata_matches_public_typed_project(self) -> None:
        self.assertEqual("1.4.0", __version__)
        wheel_metadata_name = next(
            name for name in self.wheel_files if name.endswith(".dist-info/METADATA")
        )
        wheel_metadata = _metadata(self.wheel_files[wheel_metadata_name])
        sdist_metadata = _metadata(self.sdist_files["PKG-INFO"])

        for metadata in (wheel_metadata, sdist_metadata):
            with self.subTest(archive=metadata["Name"]):
                self.assertEqual("thingdone-daq", metadata["Name"])
                self.assertEqual(__version__, metadata["Version"])
                self.assertEqual("<3.15,>=3.10", metadata["Requires-Python"])
                self.assertNotIn(
                    "Private :: Do Not Upload",
                    metadata.get_all("Classifier", []),
                )
                self.assertIn(
                    "Typing :: Typed",
                    metadata.get_all("Classifier", []),
                )
                requirements = metadata.get_all("Requires-Dist", [])
                self.assertEqual(
                    ["pyserial>=3.5"],
                    [item for item in requirements if "extra ==" not in item],
                )
                self.assertEqual(
                    {"dev", "numpy", "usb"}, set(metadata.get_all("Provides-Extra"))
                )
                self.assertIn('libusb1<3.5,>=3.4; extra == "usb"', requirements)
                self.assertIsNone(metadata.get("License"))
                self.assertEqual("MIT", metadata.get("License-Expression"))

        wheel_descriptor_name = next(
            name for name in self.wheel_files if name.endswith(".dist-info/WHEEL")
        )
        wheel_descriptor = _metadata(self.wheel_files[wheel_descriptor_name])
        self.assertEqual("true", wheel_descriptor["Root-Is-Purelib"])
        self.assertEqual(["py3-none-any"], wheel_descriptor.get_all("Tag"))

    def test_console_metadata_targets_execute_from_the_built_wheel(self) -> None:
        entry_points_name = next(
            name
            for name in self.wheel_files
            if name.endswith(".dist-info/entry_points.txt")
        )
        parser = configparser.ConfigParser()
        parser.read_string(self.wheel_files[entry_points_name].decode("utf-8"))
        self.assertEqual(
            {
                "thingdone-daq": "thingdone_daq.cli:main",
                "thingdone-daq-demo": "thingdone_daq.demo:main",
                "thingdone-daq-soak": "thingdone_daq.soak:main",
            },
            dict(parser["console_scripts"]),
        )

        environment = os.environ.copy()
        environment["PYTHONPATH"] = os.pathsep.join(
            filter(
                None,
                (str(self.wheel_path), environment.get("PYTHONPATH")),
            )
        )
        cases = (
            (
                (
                    "import sys; from thingdone_daq import _usb_contract, usb_transport; "
                    "assert 'usb1' not in sys.modules; print(hex(_usb_contract.PID))"
                ),
                "0x4f2",
            ),
            (
                (
                    "import runpy; "
                    "runpy.run_module('thingdone_daq.protocol_upgrade', run_name='__main__')"
                ),
                "PASS runs=3 equality=exact final_state=STOPPED",
            ),
            (
                (
                    "from thingdone_daq.cli import main; "
                    "raise SystemExit(main(['info', '--simulate', '--json']))"
                ),
                '"device_state":"IDLE"',
            ),
            (
                (
                    "from thingdone_daq.demo import main; "
                    "raise SystemExit(main(['--frame-count','1',"
                    "'--parser-chunk-size','31']))"
                ),
                "PASS      validated 1 ADC + 1 GPIO frames",
            ),
            (
                (
                    "from thingdone_daq.soak import main; "
                    "raise SystemExit(main(['--conformance-check']))"
                ),
                'SOAK_CONFORMANCE {"commands":',
            ),
        )
        wheel_import_guard = (
            "import thingdone_daq; "
            "assert '.whl/' in thingdone_daq.__file__.replace('\\\\', '/'); "
        )
        for program, expected in cases:
            with self.subTest(expected=expected):
                completed = subprocess.run(
                    [sys.executable, "-c", wheel_import_guard + program],
                    cwd=PACKAGE_ROOT.parent,
                    env=environment,
                    capture_output=True,
                    check=False,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(
                    0,
                    completed.returncode,
                    completed.stdout + completed.stderr,
                )
                rendered = (
                    completed.stdout.replace(" ", "")
                    if expected.startswith('"')
                    else completed.stdout
                )
                self.assertIn(expected, rendered)
                self.assertEqual("", completed.stderr)

    def test_installed_distributions_select_usb_with_and_without_extra(self) -> None:
        for archive in (self.wheel_path, self.sdist_path):
            with self.subTest(archive=archive.name):
                self.check_installed_transports(archive)

    def check_installed_transports(self, archive: Path) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            cwd = Path(temporary)
            env = os.environ.copy()
            env.pop("PYTHONPATH", None)
            env.update(PYTHONNOUSERSITE="1", PIP_DISABLE_PIP_VERSION_CHECK="1")

            def run(*args: str | Path, success: bool = True) -> str:
                result = subprocess.run(
                    args,
                    cwd=cwd,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=120,
                    check=False,
                )
                self.assertEqual(
                    success, result.returncode == 0, result.stdout + result.stderr
                )
                return result.stdout if success else result.stderr

            venv = cwd / "venv"
            run(sys.executable, "-I", "-m", "venv", venv)
            scripts = venv / ("Scripts" if os.name == "nt" else "bin")
            python = scripts / ("python.exe" if os.name == "nt" else "python")
            cli = scripts / (
                "thingdone-daq.exe" if os.name == "nt" else "thingdone-daq"
            )
            run(python, "-I", "-m", "pip", "install", archive)
            run(
                python,
                "-I",
                "-c",
                dedent("""\
                import sys
                from importlib.util import find_spec
                from pathlib import Path
                import serial
                import thingdone_daq
                from thingdone_daq import SerialTransport, ThingDAQ
                assert Path(thingdone_daq.__file__).is_relative_to(sys.prefix)
                assert find_spec("usb1") is None
                def loopback(port, **kwargs):
                    return serial.serial_for_url(port, **kwargs)
                with SerialTransport("loop://", serial_factory=loopback) as port:
                    assert port.write(b"DAQ") == 3
                    assert port.read(3) == b"DAQ"
                with ThingDAQ.simulated(protocol_version=3) as daq:
                    assert daq.device_info.simulated
                """),
            )
            failure = json.loads(
                run(cli, "list", "--transport", "usb", "--json", success=False)
            )
            self.assertEqual("UsbBindingUnavailable", failure["error"]["type"])
            diagnostic = json.loads(run(cli, "usb-diagnose", "--fake-libusb", "--json"))
            self.assertEqual("simulation", diagnostic["evidence_kind"])
            self.assertEqual(2, diagnostic["claimed_interface"])
            self.assertTrue(diagnostic["interface_released"])

            def check_example() -> None:
                output = run(
                    python, "-I", "-m", "thingdone_daq.usb_example", "--fake-libusb"
                )
                self.assertIn("evidence_kind=simulation", output)
                self.assertRegex(
                    output, r"run_id=\d+ blocks=4 state=STOPPED pending_frames=0"
                )

            check_example()
            run(python, "-I", "-m", "pip", "install", f"{archive}[usb]")
            run(python, "-I", "-m", "pip", "check")
            check_example()
            run(
                python,
                "-I",
                "-c",
                dedent("""\
                import sys
                from unittest.mock import patch
                from thingdone_daq import ThingDAQ, V3DeviceState, discover
                from thingdone_daq.usb_simulator import SimulatedUsbBackend
                assert "usb1" not in sys.modules
                import usb1
                backend = SimulatedUsbBackend()
                with patch("thingdone_daq.discovery._default_port_enumerator", tuple):
                    device, = discover(transport="usb", usb_backend=backend)
                    for generation in (1, 2):
                        with ThingDAQ.open(device, transport="usb", usb_backend=backend) as daq:
                            assert daq.transport.generation == generation
                            assert daq.device_info.simulated
                            daq.configure()
                            daq.start()
                            assert daq.read_block().item_count > 0
                            assert daq.stop() == V3DeviceState.STOPPED
                            daq.validate_stream_health(daq.status())
                        assert not backend.claim.locked()
                        assert not daq.reader.is_running and not daq.transport._worker.is_alive()
                """),
            )

    def test_current_v3_guide_commands_execute_from_wheel_without_device_access(
        self,
    ) -> None:
        commands = sorted(
            {
                args
                for document in CURRENT_GUIDES
                for args in guide_cli_commands(document)
                if "--simulate" in args
                and "--simulator-version" in args
                and args[args.index("--simulator-version") + 1] == "3"
            }
        )
        self.assertGreaterEqual(len(commands), 9)
        guard = """
import socket, serial, sys
def forbidden(*args, **kwargs):
    raise AssertionError("offline guide accessed hardware/network")
socket.socket = socket.create_connection = forbidden
serial.Serial = serial.serial_for_url = forbidden
sys.path.insert(0, sys.argv[1])
import thingdone_daq
assert '.whl/' in thingdone_daq.__file__.replace('\\\\', '/')
from thingdone_daq.cli import main
raise SystemExit(main(sys.argv[2:]))
"""
        for args in commands:
            with self.subTest(command=args):
                completed = subprocess.run(
                    [sys.executable, "-I", "-c", guard, str(self.wheel_path), *args],
                    cwd=self.wheel_path.parent,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                self.assertEqual(
                    0, completed.returncode, completed.stdout + completed.stderr
                )
                self.assertEqual("", completed.stderr)
                if "--json" not in args:
                    self.assertIn("STOPPED", completed.stdout)
                    continue
                report = json.loads(completed.stdout)
                if args[0] == "probe":
                    self.assertEqual(3, report["info"]["protocol_version"])
                    self.assertEqual(
                        report["defaults"], report["capabilities"]["defaults"]
                    )
                    self.assertEqual(
                        report["defaults"], report["active_settings"]["settings"]
                    )
                    self.assertEqual(48, len(report["capabilities"]["configurations"]))
                    applied = report["active_settings"]
                elif args[0] == "configure":
                    applied = report["applied_configuration"]
                    self.assertEqual("STOPPED", report["state"])
                else:
                    self.assertEqual("capture", args[0])
                    self.assertEqual("STOPPED", report["final_state"])
                    self.assertGreater(report["summary"]["adc_blocks"], 0)
                    self.assertGreater(report["summary"]["gpio_blocks"], 0)
                    applied = report["configuration"]
                settings = applied["settings"]
                self.assertEqual(600_000_000, applied["clocks"]["cpu_clock_hz"])
                self.assertEqual(1_000_000, settings["adc_pair_rate_hz"])
                self.assertEqual(1_000_000, settings["gpio_sample_rate_hz"])
                self.assertEqual(
                    args[args.index("--gpio-policy") + 1].upper()
                    if "--gpio-policy" in args
                    else "RLE_AUTO",
                    settings["gpio_policy"],
                )
                self.assertEqual(
                    args[args.index("--adc-policy") + 1].upper()
                    if "--adc-policy" in args
                    else "PACK12",
                    settings["adc_policy"],
                )

    def test_no_private_or_publication_material_is_packaged(self) -> None:
        for archive_name, members in (
            ("wheel", self.wheel_files),
            ("sdist", self.sdist_files),
        ):
            for name, contents in members.items():
                with self.subTest(archive=archive_name, member=name):
                    path = PurePosixPath(name)
                    lowered_parts = {part.casefold() for part in path.parts}
                    self.assertTrue(FORBIDDEN_PATH_PARTS.isdisjoint(lowered_parts))
                    self.assertNotIn(path.name.casefold(), {".env", "calibration.json"})
                    self.assertNotIn(path.suffix.casefold(), FORBIDDEN_PRIVATE_SUFFIXES)
                    if path.suffix.casefold() in TEXT_MEMBER_SUFFIXES:
                        text = contents.decode("utf-8")
                        for command in PUBLICATION_COMMANDS:
                            self.assertIsNone(command.search(text))


if __name__ == "__main__":
    unittest.main()
