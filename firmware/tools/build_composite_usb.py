#!/usr/bin/env python3
"""Build the Phase 02 firmware against a private copy of the installed Teensy core."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

if __package__:
    from . import build_firmware as base
else:
    import build_firmware as base

PLATFORM = Path("packages/teensy/hardware/avr") / base.CORE_VERSION
PATCHES = (
    base.SKETCH_DIRECTORY / "patches" / f"teensy-{base.CORE_VERSION}" / "composite-usb"
)
# build_firmware.source_fingerprint over boards.txt, platform.txt and cores/teensy4.
UPSTREAM_SHA256 = "36a34f2bc489ed39eafee2e760191ada53fc69e522b28dff8a6eb1aa2008d29e"
TEENSY_TOOLS = {
    "teensy-compile": base.COMPILER_VERSION,
    "teensy-tools": base.CORE_VERSION,
    "teensy-discovery": base.CORE_VERSION,
    "teensy-monitor": base.CORE_VERSION,
}


def patch_platform(platform: Path) -> None:
    """Apply the repository's ordered platform-relative patches to a fresh copy."""
    inputs = (
        platform / "boards.txt",
        platform / "platform.txt",
        platform / "cores/teensy4",
    )
    actual = base.source_fingerprint(base.collect_source_files(inputs), root=platform)
    if actual != UPSTREAM_SHA256:
        raise base.BuildError(
            f"unexpected Teensy platform SHA-256: {actual}, expected {UPSTREAM_SHA256}"
        )
    patches = sorted(PATCHES.glob("*.patch"))
    if patches:
        # Working/ may itself be inside a Git checkout. Apply relative to the
        # private platform root, independent of that checkout and its index.
        environment = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        environment["GIT_CEILING_DIRECTORIES"] = str(platform.parent)
        base.run_command(
            [
                "git",
                "-C",
                str(platform),
                "apply",
                "--whitespace=nowarn",
                *map(str, patches),
            ],
            environment=environment,
        )


def stage_workspace(working: Path, installed: Path) -> Path:
    """Create a fresh build root; concurrent invocations never share writable files."""
    working, installed = working.resolve(), installed.resolve()
    if working.is_relative_to(installed):
        raise base.BuildError(
            "Working directory must be outside the installed Arduino data"
        )
    working.mkdir(parents=True, exist_ok=True)
    workspace = Path(tempfile.mkdtemp(prefix="teensy-core-", dir=working))
    data = workspace / "data"
    platform = data / PLATFORM
    shutil.copytree(installed / PLATFORM, platform)
    patch_platform(platform)

    for tool, version in TEENSY_TOOLS.items():
        relative = Path("packages/teensy/tools") / tool / version
        shutil.copytree(installed / relative, data / relative)
    shutil.copytree(installed / "packages/builtin", data / "packages/builtin")
    for name in (
        "package_index.json",
        "package_teensy_index.json",
        "library_index.json",
    ):
        shutil.copy2(installed / name, data / name)
        signature = installed / f"{name}.sig"
        if signature.is_file():
            shutil.copy2(signature, data / signature.name)

    (workspace / "tmp").mkdir()
    config = {
        "directories": {
            "data": str(data),
            "downloads": str(workspace / "downloads"),
            "user": str(workspace / "sketchbook"),
        },
        "build_cache": {"path": str(workspace / "cache")},
        "board_manager": {
            "additional_urls": ["https://www.pjrc.com/teensy/package_teensy_index.json"]
        },
    }
    # JSON is valid YAML and safely quotes arbitrary absolute paths.
    (workspace / "arduino-cli.yaml").write_text(json.dumps(config, indent=2) + "\n")
    return workspace


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--working", type=Path, required=True, help="Phase 01 Working directory"
    )
    parser.add_argument("--arduino-data", type=Path, default=Path.home() / ".arduino15")
    parser.add_argument("--arduino-cli", default="arduino-cli")
    args = parser.parse_args()
    try:
        workspace = stage_workspace(args.working, args.arduino_data)
        print(f"Staged platform: {workspace / 'data' / PLATFORM}", flush=True)
        base.build(args.arduino_cli, workspace=workspace)
    except (OSError, base.BuildError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
