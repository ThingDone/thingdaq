"""Internal 1.4.0 selection. Physical qualification and USB allocation remain open."""

import json
from dataclasses import replace
from pathlib import Path

from . import build_firmware as base
from .build_composite_usb import pinned_profile, verify_identity
from .release140_budget import check


def selected_image(manifest, kind, revision):
    source = manifest["source"]
    usb = manifest["usb_profile"]
    profile = pinned_profile(kind)
    check(
        source["git_commit"] == revision
        and source["firmware_inputs_clean"] is True
        and manifest["target"]["carrier"] == "auto"
        and manifest["target"]["fqbn"] == profile.fqbn
        and manifest["public_protocol"] == base.public_build_policy()
        and usb["name"] == kind
        and not {
            "capacity_source",
            "research_flags",
            "flexio4_mask",
            "flexio4_pages",
            "static_bank",
        }.intersection(usb),
        "mixed revision or excluded profile",
    )
    if kind == "serial":
        return base.serial_source_id(manifest)
    check(
        kind == "composite"
        and usb["buffer_profile"] == "frame-tail"
        and usb["buffer_settings"] == base.BUFFER_PROFILES["frame-tail"]
        and usb["experimental_rate_pages"] == base.enabled_rate_pages(False)
        and usb["descriptor_contract"] == profile.descriptor_contract
        and usb["eligibility"]
        == verify_identity(profile.descriptor_contract, usb["linked_descriptors"]),
        "unexpected Composite capabilities",
    )
    profile = replace(profile, experimental_rates=True, buffer_profile="frame-tail")
    files = base.collect_source_files((*base.SOURCE_INPUTS, *profile.extra_inputs))
    expected = base._source_id(
        files, base.profile_fingerprint(profile), "auto", root=base.REPOSITORY_ROOT
    )
    check(
        source["source_id"] == expected
        and source["build_id"] == f"thingdaq-{expected[:16]}",
        "stale Composite identity",
    )
    return expected


def verify(path: Path, digest: str, revision: str):
    """The caller retains the seal digest separately from the candidate."""
    check(base.sha256(path) == digest, "freeze digest mismatch")
    data = json.loads(path.read_text())
    check(
        data["revision"] == revision and data["production"] == "HOLD",
        "unexpected freeze",
    )
    for name, expected in data["files"].items():
        check(
            base.sha256(base.REPOSITORY_ROOT / name) == expected,
            f"changed input {name}",
        )
    for kind in ("serial", "composite"):
        name = data["manifests"][kind]
        check(name in data["files"], "unsealed manifest")
        manifest = base.REPOSITORY_ROOT / name
        image = json.loads(manifest.read_text())
        selected_image(image, kind, revision)
        for row in image["artifacts"]:
            artifact = str(Path(name).with_name(row["path"]))
            check(data["files"][artifact] == row["sha256"], "mixed artifact")
    return data
