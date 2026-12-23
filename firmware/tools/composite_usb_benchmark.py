"""Expand the controlled 1 MS/s benchmark plan without opening a device."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from thingdone_daq._generated import protocol_v3_constants as v3
from thingdone_daq.models_v3 import V3Capabilities, V3Settings

from firmware.tools import experiment_evidence as evidence
from firmware.tools.composite_usb_probe import ROOT, settings_cases
from firmware.tools.composite_usb_workloads import workload_cells

POLICY = ROOT / "experiments/composite-usb-benchmark.json"


def checkpoint_path(name):
    # Phase 06 predates the HTTPS landing page. Keep the original bytes pinned.
    if name == "experiments/composite-usb.json":
        return ROOT / "experiments/composite-usb-rev1.json"
    return ROOT / name


def pinned_input(ref):
    path = checkpoint_path(ref["path"])
    if evidence.sha256_file(path) != ref["sha256"]:
        raise ValueError(f"benchmark input differs from frozen SHA-256: {path}")
    return evidence.load_json_object(path)


def make_plan():
    policy = evidence.load_json_object(POLICY)
    experiment = pinned_input(policy["inputs"]["experiment"])
    checkpoint = pinned_input(policy["inputs"]["matched_builds"])
    release = pinned_input(policy["inputs"]["reference_only"])
    builds = {}
    for name, profile in checkpoint["profiles"].items():
        hex_file = next(
            a for a in profile["artifacts"] if a["path"] == "firmware.ino.hex"
        )
        builds[name] = {
            "source_revision": checkpoint["git_commit"],
            "build_id": profile["build_id"],
            "manifest_sha256": profile["manifest_sha256"],
            "firmware_sha256": hex_file["sha256"],
            "packet_bytes": profile["metrics"]["packet_bytes"],
        }

    settings = settings_cases(
        experiment,
        V3Capabilities.canonical(),
        source=v3.Source.HARDWARE,
        cpu_profile=v3.CpuProfile.CPU_600MHZ,
        seed=policy["stimulus"]["fixture_seed_modifier"],
    )
    timing = policy["timing"]
    cells, schedule = {}, []
    for i, case in enumerate(settings):
        # The seed describes an offline replay, never an observation at the pins.
        case["fixture_seed"] = case.pop("pattern_seed")
        for condition in policy["conditions"]:
            cell = f"{case['v3_settings_hex']}-{condition}"
            cells[cell] = {**case, "condition": condition}

        for rep in range(timing["measured_repetitions"] + 1):
            phase = "measured" if rep else "screen"
            seconds = timing["measured_seconds" if rep else "screen_seconds"]
            # Counterbalance both the first arm per case and the order across repetitions.
            for comparison, pair in policy["comparisons"].items():
                for condition in reversed(pair) if (i + rep) % 2 else pair:
                    schedule.append(
                        {
                            "cell": f"{case['v3_settings_hex']}-{condition}",
                            "pair_id": f"{case['v3_settings_hex']}-{comparison}-{rep}",
                            "phase": phase,
                            "repetition": rep,
                            "excluded_warmup_seconds": timing[
                                "excluded_warmup_seconds_per_run"
                            ],
                            "window_seconds": seconds,
                        }
                    )
    return {
        "schema_version": 1,
        "kind": "composite-usb-benchmark-plan",
        "policy": policy,
        "policy_sha256": evidence.sha256_file(POLICY),
        "matched_builds": builds,
        "reference_only": {
            "version": release["version"],
            "source_revision": release["source_revision"],
            "build_id": release["identity"]["build_id"],
            "manifest_sha256": release["build_manifest"]["sha256"],
            "firmware_sha256": release["firmware"]["sha256"],
        },
        "cells": cells,
        "workload_cells": workload_cells(cells),
        "schedule": schedule,
    }


def read_frozen_build(directory, identity):
    """Verify the exact bytes that will be retained or sent to a worker."""
    manifest_path = directory / "build-manifest.json"
    firmware_path = directory / "firmware.ino.hex"
    manifest, firmware = manifest_path.read_bytes(), firmware_path.read_bytes()
    for path, data, key in (
        (manifest_path, manifest, "manifest_sha256"),
        (firmware_path, firmware, "firmware_sha256"),
    ):
        if hashlib.sha256(data).hexdigest() != identity[key]:
            raise ValueError(f"frozen SHA-256 mismatch: {path}")
    return manifest, firmware


def verify_retained_builds(plan, directory):
    """Bind the three local HEX files and advertised settings to their frozen manifests."""
    required = {cell["v3_settings_hex"] for cell in plan["cells"].values()}
    profiles = {**plan["matched_builds"], "release-reference": plan["reference_only"]}
    for name, identity in profiles.items():
        manifest_bytes, _ = read_frozen_build(directory / name, identity)
        manifest = json.loads(manifest_bytes)
        supported = {
            V3Settings(**row).to_bytes().hex()
            for row in manifest["public_protocol"]["configurations"]
        }
        if required - supported:
            raise ValueError(f"planned settings absent from {name}/build-manifest.json")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="plan JSON file")
    parser.add_argument(
        "--firmware-directory",
        type=Path,
        help="verify the retained serial, composite and release-reference files before saving",
    )
    args = parser.parse_args()
    plan = make_plan()
    if args.firmware_directory:
        verify_retained_builds(plan, args.firmware_directory)
    evidence.atomic_write_text(args.output, evidence.canonical_json_text(plan))
    print(
        f"{len(plan['cells'])} baseline cells, {len(plan['schedule'])} scheduled windows, "
        f"{len(plan['workload_cells'])} speed-specific workload cells"
    )


if __name__ == "__main__":
    main()
