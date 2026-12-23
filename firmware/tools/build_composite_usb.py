#!/usr/bin/env python3
"""Build ThingDAQ firmware against a private copy of the installed Teensy core."""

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
SERIAL_SHA256 = "6319a53f6918bc71d55f5fcc44509748e682b9b6c7cf46762d64ba330cf4fd1c"
PATCHED_SHA256 = "aa494ff1b17e12468225436ccf4cba11cf20d1e0237488e9dc6e0b5de2a4be09"
COMMON_PATCHES = PATCHES.parent / "common"
COMMON_HASHES = {
    "0001-ep0-completion.patch": "b3f0eb51e0331b9baf1e46aa1fc1922f199b5c4f31f7a1a9c9e314656b80dfef",
}
PATCH_HASHES = {
    "0007-ep0-failure.patch": "4284196ff2186bf48c02440f92262f23b1d14b5ab73cf582969dab7a79b7e5f5",
    "0006-thingdaq-diagnostics.patch": "54512412b01c823eb70f69710b56ebbe635b1342f2b6c8dd5e88478af6ae5073",
    "0005-thingdaq-cdc-queries.patch": "a8ffbfc1fc444f3be0f499dff3f6cbcee6e04097d077adb4669e1b3eb6bb74ea",
    "0004-thingdaq-session.patch": "b9ba2e0d0fba3e6c57016c96b8fb8c48e8dc149fd1ff0d842f6b42d1b500a61a",
    "0003-thingdaq-bulk.patch": "4db03f6e24eaca72b6cd25b86d1c570360a983e2d440138391591defd8dba0d0",
    "0001-thingdaq-descriptors.patch": "ae6cddd79daa8464f6c945f74e7e6ca8f464b66a790c8f9d468418b80d8ebdc0",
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


ALLOCATION = DESCRIPTOR_CONFIG.with_name("thingdaq-usb-allocation.json")


def eligibility(contract, *, production=False):
    """Only a reviewed, digest-pinned project assignment can enable release."""
    scope = contract["identity_scope"]
    evidence = contract["allocation"]
    if (
        scope == "internal-experiment"
        and evidence is None
        and (contract["vid"], contract["pid"]) == (0x16C0, 0x04F2)
    ):
        reason = "HOLD: no production VID/PID allocation for ThingDAQ 16c0:04f2"
        if production:
            raise base.BuildError(reason)
        return {"production": False, "reason": reason}
    if (
        scope == "production"
        and ALLOCATION.is_file()
        and evidence == {"path": ALLOCATION.name, "sha256": base.sha256(ALLOCATION)}
    ):
        record = json.loads(ALLOCATION.read_bytes())
        if (
            isinstance(record, dict)
            and all(
                record.get(key) == value
                for key, value in {
                    "product": "ThingDAQ",
                    "scope": "production",
                    "vid": contract["vid"],
                    "pid": contract["pid"],
                }.items()
            )
            and all(
                isinstance(record.get(k), str) and record[k].strip()
                for k in ("issuer", "reference")
            )
        ):
            return {"production": True, "reference": record["reference"]}
    raise base.BuildError(
        "HOLD: missing or mismatched ThingDAQ USB allocation or identity scope"
    )


def verify_identity(c, linked, *, production=False):
    verdict = eligibility(c, production=production)
    if (
        c["revision"] != 2
        or c["webusb"]["landing_url"] != "https://daq.thingdone.com/app/"
    ):
        raise base.BuildError("unexpected Composite descriptor revision or landing URL")
    device = linked["device"]
    common = {key: c["device_" + key] for key in ("class", "subclass", "protocol")}
    common.update(
        bcd_usb=c["bcd_usb"],
        ep0_max_packet_bytes=c["ep0_max_packet_bytes"],
        configuration_count=1,
    )
    expected = {
        **common,
        **{k: c[k] for k in ("vid", "pid", "bcd_device", "serial_string_index")},
    }
    if (
        device != expected
        or linked["qualifier"] != common
        or linked["strings"]
        != {k: c[k] for k in ("manufacturer", "product", "serial_source")}
        or c["serial_string_index"] != 3
    ):
        raise base.BuildError("linked device or string identity mismatch")
    for speed in ("full_speed", "high_speed"):
        config = linked[speed]
        if (
            config["value"] != c["configuration_value"]
            or config["associations"] != [c["cdc_iad"]]
            or len(config["interfaces"]) != 3
        ):
            raise base.BuildError("linked configuration mismatch")
        for name, actual in zip(
            ("cdc_control", "cdc_data", "vendor_bulk"),
            config["interfaces"],
            strict=True,
        ):
            interface = c["interfaces"][name]
            endpoints = [
                {**ep, "max_packet_bytes": c["max_packet_bytes"][ep["transfer"]][speed]}
                for ep in interface["endpoints"]
            ]
            if {**actual, "endpoints": interface["endpoints"]} != {
                **interface,
                "endpoint_count": len(endpoints),
            }:
                raise base.BuildError("linked interface mismatch")
            if [
                {k: v for k, v in ep.items() if k != "interval"}
                for ep in actual["endpoints"]
            ] != endpoints:
                raise base.BuildError("linked endpoints mismatch")
    web, ms = c["webusb"], c["ms_os_20"]
    caps = linked["bos"]["capabilities"]
    os_set = linked["ms_os_20"]
    config = os_set["configuration"]
    fn = config["function"]
    if (
        len(caps) != 2
        or caps[0].get("version") != 256
        or caps[0]["vendor_code"] != web["vendor_code"]
        or caps[0]["landing_page_index"] != web["landing_page_index"]
        or web["get_url_index"] != 2
        or linked["landing_url"] != web["landing_url"]
        or caps[1].get("windows_version") != 0x06030000
        or os_set["windows_version"] != 0x06030000
        or caps[1]["descriptor_set_bytes"] != os_set["total_bytes"]
        or caps[1]["alternate_enumeration"] != 0
        or caps[1]["vendor_code"] != ms["vendor_code"]
        or ms["descriptor_index"] != 7
        or config["value"] != ms["configuration_subset_value"]
        or fn["first_interface"] != ms["first_interface"]
        or fn["compatible_id"] != ms["compatible_id"]
        or fn["sub_compatible_id"]
        or fn["registry_property"]
        != {
            "name": "DeviceInterfaceGUIDs",
            "type": 7,
            "values": [ms["device_interface_guid"]],
        }
    ):
        raise base.BuildError("linked WebUSB or WinUSB identity mismatch")
    return verdict


def require_production(manifest, linked):
    """Recompute the source identity before release tooling accepts an image."""
    profile = pinned_profile("composite")
    contract = profile.descriptor_contract
    verdict = verify_identity(contract, linked, production=True)
    usb = manifest["usb_profile"]
    if (
        usb["name"] != "composite"
        or usb["descriptor_contract"] != contract
        or usb["linked_descriptors"] != linked
        or usb["eligibility"] != verdict
        or any(usb["platform"][k] != v for k, v in profile.platform.items())
        or "capacity_source" in usb
        or "static_bank" in usb
    ):
        raise base.BuildError("HOLD: stale or ineligible Composite identity manifest")
    profile = replace(
        profile,
        experimental_rates="experimental_rate_pages" in usb,
        flexio4_mask=usb.get("flexio4_mask", 0),
        buffer_profile=usb.get("buffer_profile"),
        **{
            flag: "--" + flag.replace("_", "-") in usb.get("research_flags", [])
            for flag in base.GPIO_FLAGS
        },
    )
    files = base.collect_source_files((*base.SOURCE_INPUTS, *profile.extra_inputs))
    expected = base._source_id(
        files,
        base.profile_fingerprint(profile),
        manifest["target"]["carrier"],
        root=base.REPOSITORY_ROOT,
    )
    source = manifest["source"]
    if (
        source["source_id"] != expected
        or source["build_id"] != f"thingdaq-{expected[:16]}"
    ):
        raise base.BuildError("HOLD: Composite build ID differs from pinned inputs")
    return verdict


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


def patch_series(profile: str) -> tuple[str, dict[Path, str]]:
    """Pin the complete series in application order, including the shared fix."""
    if profile == "upstream":
        return UPSTREAM_SHA256, {}
    if profile not in ("serial", "composite"):
        raise base.BuildError(f"unknown USB build profile {profile!r}")
    series = [(COMMON_PATCHES, COMMON_HASHES)]
    if profile == "composite":
        series.insert(0, (PATCHES, PATCH_HASHES))
    patches = {}
    for directory, expected in series:
        hashes = {p: base.sha256(p) for p in sorted(directory.glob("*.patch"))}
        if {p.name: digest for p, digest in hashes.items()} != expected:
            raise base.BuildError(
                f"incomplete or changed Teensy patch series: {hashes}"
            )
        patches.update(hashes)
    return (PATCHED_SHA256 if profile == "composite" else SERIAL_SHA256), patches


def patch_platform(platform: Path, profile: str = "composite") -> None:
    """Accept only the entire upstream or the entire expected patched tree."""
    expected, patches = patch_series(profile)
    actual = platform_hash(platform)
    if actual == expected:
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
            "--whitespace=error-all",
            *map(str, patches),
        ],
        environment=environment,
    )
    actual = platform_hash(platform)
    if actual != expected:
        raise base.BuildError(
            f"incomplete patched platform: {actual}, expected {expected}"
        )


def stage_workspace(
    working: Path, installed: Path, *, profile: str = "composite"
) -> Path:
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
    require_upstream(platform_hash(platform))
    patch_platform(platform, profile)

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


def pinned_profile(name: str) -> base.StagedUsbProfile:
    """Derive the expected build inputs without requiring an installed toolchain."""
    expected, patches = patch_series(name)
    provenance = {
        "upstream_sha256": UPSTREAM_SHA256,
        "staged_sha256": expected,
        "patches": {path.name: digest for path, digest in patches.items()},
    }
    if name == "composite":
        config = json.loads(DESCRIPTOR_CONFIG.read_text())
        verdict = eligibility(config["usb_descriptors"])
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
            extra_inputs=(
                Path(__file__).resolve(),
                DESCRIPTOR_CONFIG,
                Path(__file__).with_name("dump_usb_descriptors.py").resolve(),
                *([ALLOCATION] if verdict["production"] else []),
                *patches,
            ),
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
        extra_inputs=(Path(__file__).resolve(), *patches),
        minimum_heap_bytes=base.MINIMUM_RAM2_FREE_FOR_HEAP_BYTES,
        descriptor_buffer_bytes=98,
    )


def build_profile(workspace: Path, installed: Path, name: str) -> base.StagedUsbProfile:
    profile = pinned_profile(name)
    platform = workspace / "data" / PLATFORM
    staged_hash = platform_hash(platform)
    expected = profile.platform["staged_sha256"]
    if staged_hash != expected:
        raise base.BuildError(
            f"{name} staged platform SHA-256: {staged_hash}, expected {expected}"
        )
    upstream = installed / PLATFORM
    require_upstream(platform_hash(upstream))
    staged_files = list(PLATFORM_FILES)
    if name == "composite":
        staged_files.append("cores/teensy4/usb_thingdaq_discovery.inc")
    return replace(
        profile,
        platform={
            **profile.platform,
            "upstream_files": {
                path: base.sha256(upstream / path) for path in PLATFORM_FILES
            },
            "staged_files": {
                path: base.sha256(platform / path) for path in staged_files
            },
        },
    )


def stage_profile(
    working: Path, installed: Path, name: str
) -> tuple[Path, base.StagedUsbProfile]:
    workspace = stage_workspace(working, installed, profile=name)
    print(f"Staged platform: {workspace / 'data' / PLATFORM}", flush=True)
    return workspace, build_profile(workspace, installed, name)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    base.add_carrier_argument(parser)
    parser.add_argument(
        "--working", type=Path, required=True, help="private build parent directory"
    )
    parser.add_argument(
        "--profile", choices=("serial", "composite", "upstream"), default="serial"
    )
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
    parser.add_argument(
        "--flexio4-mask",
        type=lambda s: int(s, 0),
        default=0,
        help="bare FlexIO2 input, bits 0..4 select pages 6..10",
    )
    parser.add_argument("--gpio8-index", action="store_true", help="enable 12 MS/s RAW")
    parser.add_argument(
        "--gpio8-rle", action="store_true", help="enable 8 MS/s RLE_AUTO"
    )
    parser.add_argument(
        "--gpio12-rle", action="store_true", help="enable 12 MS/s RLE_AUTO"
    )
    parser.add_argument(
        "--static-bank",
        nargs=2,
        type=int,
        metavar=("SERIAL", "FIXTURE"),
        help="bare vendor research image, 0 0 for no-drive",
    )
    args = parser.parse_args()
    if args.flexio4_mask and (
        args.carrier != "bare" or not 1 <= args.flexio4_mask <= 31
    ):
        parser.error("FlexIO4 requires --carrier bare and mask 1..31")
    if (args.flexio4_mask or any(getattr(args, flag) for flag in base.GPIO_FLAGS)) and (
        not args.experimental_rates
        or args.buffer_profile != "frame-tail"
        or args.capacity
    ):
        parser.error(
            "GPIO8 qualification needs paced frame-tail Composite experimental rates"
        )
    if args.experimental_rates and args.profile != "composite":
        parser.error("--experimental-rates requires --profile composite")
    if args.buffer_profile and args.profile != "composite":
        parser.error("--buffer-profile requires --profile composite")
    try:
        workspace, profile = stage_profile(
            args.working, args.arduino_data, args.profile
        )
        profile = replace(
            profile,
            buffer_profile=args.buffer_profile,
            experimental_rates=args.experimental_rates,
            flexio4_mask=args.flexio4_mask,
            gpio8_index=args.gpio8_index,
            gpio8_rle=args.gpio8_rle,
            gpio12_rle=args.gpio12_rle,
            static_bank=tuple(args.static_bank) if args.static_bank else None,
            capacity=args.capacity,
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
