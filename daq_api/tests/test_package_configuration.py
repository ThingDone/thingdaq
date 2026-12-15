"""Tests for the public Python distribution configuration."""

from __future__ import annotations

import re
import unittest
from pathlib import Path
from typing import Any, ClassVar

import tomllib
from thingdone_daq import __version__

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
PYPROJECT_PATH = PACKAGE_ROOT / "pyproject.toml"
MANIFEST_PATH = PACKAGE_ROOT / "MANIFEST.in"
PACKAGE_README_PATH = PACKAGE_ROOT / "README.md"
PACKAGE_LICENSE_PATH = PACKAGE_ROOT / "LICENSE"
REPOSITORY_LICENSE_PATH = PACKAGE_ROOT.parent / "LICENSE"
TYPED_MARKER_PATH = PACKAGE_ROOT / "src/thingdone_daq/py.typed"
CHANGELOG_PATH = PACKAGE_ROOT / "CHANGELOG.md"


class PackageConfigurationTests(unittest.TestCase):
    pyproject: ClassVar[dict[str, Any]]

    @classmethod
    def setUpClass(cls) -> None:
        with PYPROJECT_PATH.open("rb") as pyproject_file:
            cls.pyproject = tomllib.load(pyproject_file)

    def test_distribution_is_ready_for_pypi(self) -> None:
        project = self.pyproject["project"]

        self.assertEqual("thingdone-daq", project["name"])
        self.assertEqual(
            {"file": "README.md", "content-type": "text/markdown"},
            project["readme"],
        )
        self.assertEqual(">=3.10,<3.15", project["requires-python"])
        self.assertNotIn("Private :: Do Not Upload", project["classifiers"])
        self.assertEqual(
            {"Documentation", "Repository", "Issues", "Changelog"},
            set(project["urls"]),
        )

    def test_semantic_version_has_one_runtime_source(self) -> None:
        project = self.pyproject["project"]
        dynamic = self.pyproject["tool"]["setuptools"]["dynamic"]

        self.assertNotIn("version", project)
        self.assertEqual(["version"], project["dynamic"])
        self.assertEqual(
            "thingdone_daq._version.__version__",
            dynamic["version"]["attr"],
        )
        self.assertIsNotNone(
            re.fullmatch(
                r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
                r"(?:[-+][0-9A-Za-z.-]+)?",
                __version__,
            )
        )

    def test_changelog_leads_with_the_runtime_version(self) -> None:
        headings = re.findall(
            r"^## (\S+)(?: |$)", CHANGELOG_PATH.read_text(), re.MULTILINE
        )

        self.assertTrue(headings)
        self.assertEqual(__version__, headings[0])
        self.assertEqual(len(headings), len(set(headings)))

    def test_build_backend_and_supported_python_versions_are_explicit(self) -> None:
        build_system = self.pyproject["build-system"]
        classifiers = self.pyproject["project"]["classifiers"]

        self.assertEqual("setuptools.build_meta", build_system["build-backend"])
        self.assertEqual(["setuptools==84.0.0"], build_system["requires"])
        for minor in range(10, 15):
            with self.subTest(minor=minor):
                self.assertIn(
                    f"Programming Language :: Python :: 3.{minor}",
                    classifiers,
                )
        self.assertIn("Typing :: Typed", classifiers)

    def test_runtime_and_optional_dependencies_are_separated(self) -> None:
        project = self.pyproject["project"]
        extras = project["optional-dependencies"]

        self.assertTrue(
            any(item.startswith("pyserial") for item in project["dependencies"])
        )
        self.assertTrue(any(item.startswith("numpy") for item in extras["numpy"]))

        for tool in ("build", "mypy", "pytest", "ruff", "twine"):
            with self.subTest(tool=tool):
                self.assertTrue(
                    any(item.startswith(tool) for item in extras["dev"]),
                    f"development extra is missing {tool}",
                )

        self.assertFalse(
            any(item.startswith("numpy") for item in project["dependencies"])
        )

    def test_control_demo_and_soak_console_entry_points_are_installed(self) -> None:
        scripts = self.pyproject["project"]["scripts"]

        self.assertEqual("thingdone_daq.cli:main", scripts["thingdone-daq"])
        self.assertEqual("thingdone_daq.demo:main", scripts["thingdone-daq-demo"])
        self.assertEqual("thingdone_daq.soak:main", scripts["thingdone-daq-soak"])

    def test_runtime_package_data_is_an_explicit_typed_only_allowlist(self) -> None:
        setuptools = self.pyproject["tool"]["setuptools"]

        self.assertFalse(setuptools["include-package-data"])
        self.assertEqual(
            ["py.typed"],
            setuptools["package-data"]["thingdone_daq"],
        )
        excluded_data = setuptools["exclude-package-data"]["*"]
        for pattern in (".env", "*.bin", "*.json", "*.key", "captures/*"):
            with self.subTest(pattern=pattern):
                self.assertIn(pattern, excluded_data)
        self.assertTrue(TYPED_MARKER_PATH.is_file())

    def test_source_manifest_excludes_non_runtime_inputs(self) -> None:
        manifest = MANIFEST_PATH.read_text(encoding="utf-8")

        self.assertIn("recursive-include src/thingdone_daq *.py", manifest)
        self.assertIn("include src/thingdone_daq/py.typed", manifest)
        self.assertIn("recursive-include examples *.py", manifest)
        for excluded in (
            "prune tests",
            "prune captures",
            "prune build",
            "prune dist",
            "prune credentials",
        ):
            with self.subTest(excluded=excluded):
                self.assertIn(excluded, manifest)

    def test_mit_license_and_public_package_identity_are_explicit(self) -> None:
        project = self.pyproject["project"]
        readme = PACKAGE_README_PATH.read_text(encoding="utf-8")
        package_license = PACKAGE_LICENSE_PATH.read_text(encoding="utf-8")
        repository_license = REPOSITORY_LICENSE_PATH.read_text(encoding="utf-8")

        self.assertEqual("MIT", project["license"])
        self.assertEqual(["LICENSE"], project["license-files"])
        self.assertEqual(repository_license, package_license)
        self.assertIn("Copyright (c) 2026 THING DONE LLC", package_license)
        self.assertIn("Teensy®", readme)
        self.assertIn("pip install thingdone-daq", readme)
        self.assertIn("from thingdone_daq import", readme)
        self.assertNotIn("[[", readme)
        self.assertTrue(readme.startswith("# thingdone-daq"))


if __name__ == "__main__":
    unittest.main()
