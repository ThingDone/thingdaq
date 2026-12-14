#!/usr/bin/env python3
"""Build the Phase 02 firmware against a private copy of the installed Teensy core."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from dataclasses import replace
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
PATCHED_SHA256 = "35d821d6f892d3763196d7b5b08e3aea0ebc6b789f448a2331b64ada2993034d"
PATCH_HASHES = {
    "0006-thingdaq-diagnostics.patch": "54512412b01c823eb70f69710b56ebbe635b1342f2b6c8dd5e88478af6ae5073",
    "0005-thingdaq-cdc-queries.patch": "a8ffbfc1fc444f3be0f499dff3f6cbcee6e04097d077adb4669e1b3eb6bb74ea",
    "0004-thingdaq-session.patch": "b9ba2e0d0fba3e6c57016c96b8fb8c48e8dc149fd1ff0d842f6b42d1b500a61a",
    "0003-thingdaq-bulk.patch": "4db03f6e24eaca72b6cd25b86d1c570360a983e2d440138391591defd8dba0d0",
    "0001-thingdaq-descriptors.patch": "16b98895783f43ece1bf716ab2979dbfa3f6ead07a8f0dec62383a0678f0fe1b",
    "0002-thingdaq-ep0.patch": "59bf2544e38a0a0e209995c7eb36545a5b75c02fb78724b7a11aa459cecaa495",
}
DESCRIPTOR_CONFIG = base.REPOSITORY_ROOT / "experiments/composite-usb.json"
PLATFORM_FILES = (
    "boards.txt",
    "platform.txt",
    "cores/teensy4/usb.c",
    "cores/teensy4/usb_serial.c",
    "cores/teensy4/usb_desc.c",
    "cores/teensy4/usb_desc.h",
)
TEENSY_TOOLS = {
    "teensy-compile": base.COMPILER_VERSION,
    "teensy-tools": base.CORE_VERSION,
    "teensy-discovery": base.CORE_VERSION,
    "teensy-monitor": base.CORE_VERSION,
}


def platform_hash(platform: Path) -> str:
    inputs = (
        platform / "boards.txt",
        platform / "platform.txt",
        platform / "cores/teensy4",
        # Arduino merges local recipe/menu overrides into the effective platform.
        *platform.glob("*.local.txt"),
    )
    return base.source_fingerprint(base.collect_source_files(inputs), root=platform)


def require_upstream(actual: str) -> None:
    if actual != UPSTREAM_SHA256:
        raise base.BuildError(
            f"unexpected Teensy platform SHA-256: {actual}, expected upstream {UPSTREAM_SHA256}"
        )


def patch_platform(platform: Path) -> None:
    """Accept only the entire upstream or the entire expected patched tree."""
    hashes = {p.name: base.sha256(p) for p in sorted(PATCHES.glob("*.patch"))}
    if hashes != PATCH_HASHES:
        raise base.BuildError(f"incomplete or changed Teensy patch series: {hashes}")
    actual = platform_hash(platform)
    if actual == PATCHED_SHA256:
        return
    require_upstream(actual)
    environment = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    environment["GIT_CEILING_DIRECTORIES"] = str(platform.resolve().parent)
    base.run_command(
        [
            "git",
            "-C",
            str(platform),
            "apply",
            "--whitespace=nowarn",
            *(str(PATCHES / name) for name in sorted(hashes)),
        ],
        environment=environment,
    )
    actual = platform_hash(platform)
    if actual != PATCHED_SHA256:
        raise base.BuildError(
            f"incomplete patched platform: {actual}, expected {PATCHED_SHA256}"
        )


def stage_workspace(
    working: Path, installed: Path, *, profile: str = "composite"
) -> Path:
    """Create a fresh build root; concurrent invocations never share writable files."""
    if profile not in ("serial", "composite"):
        raise base.BuildError(f"unknown USB build profile {profile!r}")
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
    require_upstream(platform_hash(platform))
    if profile == "composite":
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


def build_profile(workspace: Path, installed: Path, name: str) -> base.StagedUsbProfile:
    platform = workspace / "data" / PLATFORM
    composite = name == "composite"
    staged_hash = platform_hash(platform)
    expected = PATCHED_SHA256 if composite else UPSTREAM_SHA256
    if staged_hash != expected:
        raise base.BuildError(
            f"{name} staged platform SHA-256: {staged_hash}, expected {expected}"
        )
    upstream = installed / PLATFORM
    staged_files = list(PLATFORM_FILES)
    if composite:
        staged_files.append("cores/teensy4/usb_thingdaq_discovery.inc")
    provenance = {
        "upstream_sha256": UPSTREAM_SHA256,
        "upstream_files": {
            path: base.sha256(upstream / path) for path in PLATFORM_FILES
        },
        "staged_sha256": staged_hash,
        "staged_files": {path: base.sha256(platform / path) for path in staged_files},
        "patches": PATCH_HASHES if composite else {},
    }
    if composite:
        config = json.loads(DESCRIPTOR_CONFIG.read_text())
        session = config["vendor_session"]
        keepalive, lease = session["host_keepalive_ms"], session["lease_ms"]
        if not (
            type(keepalive) is int
            and type(lease) is int
            and 0 < keepalive < lease < 2**31
        ):
            raise base.BuildError("invalid vendor keepalive/lease intervals")
        return base.StagedUsbProfile(
            name=name,
            fqbn=base.FQBN.replace("usb=serial", "usb=thingdaq"),
            usb_type="USB_THINGDAQ_COMPOSITE",
            platform=provenance,
            descriptor_contract=config["usb_descriptors"],
            session_lease_ms=lease,
            cdc_tx_bytes=3 * 2048,
            extra_inputs=(Path(__file__).resolve(), DESCRIPTOR_CONFIG, PATCHES),
            # The Serial EP0 array occupies 128 bytes after DMA alignment, composite 256.
            minimum_heap_bytes=base.MINIMUM_RAM2_FREE_FOR_HEAP_BYTES - 128,
            descriptor_buffer_bytes=256,
        )
    return base.StagedUsbProfile(
        name=name,
        fqbn=base.FQBN,
        usb_type="USB_SERIAL",
        platform=provenance,
        descriptor_contract=None,
        extra_inputs=(),
        minimum_heap_bytes=base.MINIMUM_RAM2_FREE_FOR_HEAP_BYTES,
        descriptor_buffer_bytes=98,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    base.add_carrier_argument(parser)
    parser.add_argument(
        "--working", type=Path, required=True, help="Phase 01 Working directory"
    )
    parser.add_argument("--profile", choices=("serial", "composite"), default="serial")
    parser.add_argument("--arduino-data", type=Path, default=Path.home() / ".arduino15")
    parser.add_argument("--arduino-cli", default="arduino-cli")
    parser.add_argument(
        "--capacity",
        action="store_true",
        help="build the unpaced synthetic GPIO diagnostic",
    )
    parser.add_argument(
        "--buffer-profile",
        choices=base.BUFFER_PROFILES,
        help="build a single-factor Phase 07 composite variant",
    )
    parser.add_argument(
        "--experimental-rates",
        action="store_true",
        help="enable opt-in 600 MHz digital-rate capability pages",
    )
    args = parser.parse_args()
    if args.experimental_rates and args.profile != "composite":
        parser.error("--experimental-rates requires --profile composite")
    if args.buffer_profile and args.profile != "composite":
        parser.error("--buffer-profile requires --profile composite")
    try:
        workspace = stage_workspace(
            args.working, args.arduino_data, profile=args.profile
        )
        print(f"Staged platform: {workspace / 'data' / PLATFORM}", flush=True)
        profile = build_profile(workspace, args.arduino_data, args.profile)
        profile = replace(
            profile,
            buffer_profile=args.buffer_profile,
            experimental_rates=args.experimental_rates,
        )
        if args.capacity:
            profile = replace(
                profile,
                capacity=True,
                extra_inputs=profile.extra_inputs or (Path(__file__).resolve(),),
            )
        base.build(
            args.arduino_cli,
            workspace=workspace,
            profile=profile,
            carrier=args.carrier,
        )
    except (OSError, base.BuildError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
