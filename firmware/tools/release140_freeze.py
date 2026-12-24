"""Verify internal and temporary 1.4.0 freezes independently of qualification."""

import hashlib
import json
from dataclasses import replace
from pathlib import Path

from . import build_firmware as base
from .build_composite_usb import pinned_profile, verify_identity
from .experiment_evidence import canonical_json_text, load_json_object
from .release140_budget import check

VERSION = "1.4.0"
USB_POLICY = "experiments/release-1.4.0-usb-policy.json"
USB_POLICY_SHA256 = "e739709466dba50b101fcae7faf73cb2d0952d7b7b027dd8a3b3be5a403380f2"


def temporary_usb_release():
    """Project only public fields from the exact policy Bill reviewed."""
    raw = (base.REPOSITORY_ROOT / USB_POLICY).read_bytes()
    check(hashlib.sha256(raw).hexdigest() == USB_POLICY_SHA256, "changed USB policy")
    policy = json.loads(raw)
    check(policy["version"] == VERSION, "wrong USB policy version")
    return {
        **{k: policy[k] for k in ("scope", "version", "serial", "composite")},
        "production": False,
        "policy_sha256": USB_POLICY_SHA256,
    }


def usb_release(data):
    """Require explicit opt-in on a fresh, sealed stock pair. Allocation stays separate."""
    if data.get("production") != "TEMPORARY" and "usb_release" not in data:
        return None
    expected = temporary_usb_release()
    check(
        data.get("production") == "TEMPORARY"
        and data.get("internal") is False
        and data.get("pending") == []
        and data["identity"]["production"] is False
        and set(data["images"]) == set(data["manifests"]) == {"serial", "composite"}
        and data["files"].get(USB_POLICY) == USB_POLICY_SHA256
        and canonical_json_text(data.get("usb_release"))
        == canonical_json_text(expected),
        "invalid temporary USB freeze or unsealed policy",
    )
    return expected


def selected_image(manifest, kind, revision, *, release=None):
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
    if release is not None:
        linked = usb["linked_descriptors"]
        device = linked["device"]
        check(
            ".".join(map(str, manifest["public_protocol"]["firmware_version"]))
            == release["version"]
            and {k: device[k] for k in ("vid", "pid")} == release[kind]
            and device["serial_string_index"] == 3
            and linked["strings"]["serial_source"] == "usb_init_serialnumber"
            and ("bos" in linked) == (kind == "composite")
            and usb["descriptor_contract"] == profile.descriptor_contract
            and all(usb["platform"].get(k) == v for k, v in profile.platform.items()),
            f"unexpected linked {kind} identity or platform",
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
    data = load_json_object(path)
    check(
        data["revision"] == revision and data["production"] in ("HOLD", "TEMPORARY"),
        "unexpected freeze",
    )
    release = usb_release(data)
    for name, expected in data["files"].items():
        check(
            base.sha256(base.REPOSITORY_ROOT / name) == expected,
            f"changed input {name}",
        )
    for kind in ("serial", "composite"):
        name = data["manifests"][kind]
        check(name in data["files"], "unsealed manifest")
        manifest = base.REPOSITORY_ROOT / name
        image = load_json_object(manifest)
        selected_image(image, kind, revision, release=release)
        if release is not None and kind == "composite":
            check(
                image["usb_profile"]["eligibility"] == data["identity"],
                "inconsistent allocation",
            )
        for row in image["artifacts"]:
            artifact = str(Path(name).with_name(row["path"]))
            check(data["files"][artifact] == row["sha256"], "mixed artifact")
    return data
