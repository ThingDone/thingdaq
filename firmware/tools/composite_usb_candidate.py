"""Verify the experimental USB candidate against the retained Phase 07 builds.

Run python -m firmware.tools.composite_usb_candidate --working <playbook Working>.
Use --print to emit the reconstructed manifest for comparison or a new freeze.
"""

import argparse
import json
import runpy
import subprocess
from pathlib import Path

from firmware.tools import build_composite_usb as builder
from firmware.tools import dump_usb_descriptors as descriptors
from firmware.tools import freeze_soak_candidate as freeze
from firmware.tools.composite_usb_benchmark import checkpoint_path
from firmware.tools.experiment_evidence import load_json_object, sha256_file
from webusb import serve

ROOT = builder.base.REPOSITORY_ROOT
CHECKPOINT = "ec8541949b3be22dde86bf80fa50ab83141bc9e6"
CANDIDATE = ROOT / "experiments/composite-usb-candidate.json"
PLAN = ROOT / "experiments/composite-usb-qualification-plan.json"


def historical_result(name):
    path = f"doc/results/composite-usb-{name}.json"
    data = subprocess.check_output(["git", "show", f"{CHECKPOINT}:{path}"], cwd=ROOT)
    return json.loads(data), {"path": path, "sha256": freeze.sha256_bytes(data)}


def freeze_build(working, relative, index, source_revision, toolchain):
    path = working / relative
    if sha256_file(path) != index["manifest_sha256"]:
        raise ValueError(f"build manifest SHA-256 mismatch: {relative}")
    image = inspect_build(path, toolchain)
    if image["source_revision"] != source_revision:
        raise ValueError(f"firmware source mismatch: {relative}")
    return {
        **image,
        "manifest_relative_to_working": relative.as_posix(),
        "manifest_sha256": index["manifest_sha256"],
    }


def inspect_build(path, toolchain):
    manifest = load_json_object(path)
    source = manifest["source"]
    if not source["firmware_inputs_clean"]:
        raise ValueError(f"dirty firmware source: {path}")
    artifacts = freeze.manifest_artifacts(path.parent, manifest)
    usb = manifest["usb_profile"]
    platform = usb["platform"]
    workspace = path.parent.parent
    if (
        builder.platform_hash(workspace / "data" / builder.PLATFORM)
        != platform["staged_sha256"]
    ):
        raise ValueError(f"staged core mismatch: {path}")
    # Resolve the compiler within the retained workspace even if it has moved.
    compiler = (
        workspace
        / "data/packages/teensy/tools/teensy-compile"
        / builder.base.COMPILER_VERSION
        / "arm/bin/arm-none-eabi-g++"
    )
    for key, executable in (
        ("compiler", compiler),
        ("arduino_cli", Path(manifest["arduino_cli"]["path"])),
    ):
        if (
            manifest[key]["identity"] != toolchain[key]["identity"]
            or sha256_file(executable) != toolchain[key]["executable_sha256"]
        ):
            raise ValueError(f"{key} differs from the pinned toolchain")
    elf = path.parent / "firmware.ino.elf"
    objdump = compiler.with_name("arm-none-eabi-objdump")
    arrays = descriptors.linked_arrays(elf, objdump)
    if descriptors.inspect(elf, objdump) != usb["linked_descriptors"]:
        raise ValueError(f"linked USB descriptors differ: {path}")
    return {
        "source_revision": source["git_commit"],
        "source_id": source["source_id"],
        "build_id": source["build_id"],
        "source_date_epoch": source["timestamp_epoch"],
        "artifacts": artifacts,
        "fqbn": manifest["target"]["fqbn"],
        "core_version": manifest["target"]["core_version"],
        "upstream_core_sha256": platform["upstream_sha256"],
        "staged_core_sha256": platform["staged_sha256"],
        "patch_sha256": platform["patches"],
        "descriptor_device": usb["linked_descriptors"]["device"],
        "descriptor_bytes_sha256": {
            name: freeze.sha256_bytes(data) for name, data in arrays.items()
        },
        "default_gpio_hz": manifest["public_protocol"]["defaults"][
            "gpio_sample_rate_hz"
        ],
        "opt_in_gpio_hz": [
            row["gpio_sample_rate_hz"]
            for row in usb.get("experimental_rate_pages", {}).get("rate_profiles", [])
        ],
    }


def make_candidate(working):
    builds, build_ref = historical_result("rate-local-validation")
    envelope, envelope_ref = historical_result("rate-envelope")
    admission, admission_ref = historical_result("rate-admission")
    tools, tool_ref = historical_result("descriptor-build")
    control = envelope["control"]
    if (
        control["ranked_candidate"] is not None
        or admission["surviving_candidates"] != 0
    ):
        raise ValueError("review the measured shortlist before freezing settings")
    firmware = {}
    for profile in (control["acquisition_image"], control["serial_control_image"]):
        index = builds["builds"][profile]
        relative = Path(builds["retained_directory"]) / index["manifest"]
        firmware[profile] = freeze_build(
            working, relative, index, builds["source_revision"], tools["toolchain"]
        )

    # These hashes use the same inputs and algorithm as physical window requests.
    sdk = ROOT / "daq_api/src/thingdone_daq"
    page = serve.provenance()
    config_paths = (
        "experiments/composite-usb.json",
        "experiments/composite-usb-benchmark.json",
        "experiments/composite-usb-tuning.json",
    )
    # Record versions from the same source tree whose files we hash.
    subprocess.run(
        [
            "git",
            "diff",
            "--quiet",
            CHECKPOINT,
            "--",
            "daq_api/src/thingdone_daq",
            "daq_api/pyproject.toml",
            "webusb/public",
            "webusb/serve.py",
            "webusb/package.json",
            "webusb/package-lock.json",
            "protocol/fixtures-v3",
            *config_paths,
        ],
        cwd=ROOT,
        check=True,
    )
    sdk_version = runpy.run_path(str(sdk / "_version.py"))["__version__"]

    release_ref = load_json_object(ROOT / config_paths[1])["inputs"]["reference_only"]
    if sha256_file(ROOT / release_ref["path"]) != release_ref["sha256"]:
        raise ValueError(
            "supported release reference differs from the benchmark policy"
        )
    return {
        "schema_version": 1,
        "kind": "composite-usb-experimental-candidate",
        "source_revision": builds["source_revision"],
        "evidence_revision": CHECKPOINT,
        "evidence_inputs": [build_ref, envelope_ref, admission_ref, tool_ref],
        "hardware_serial": admission["board_serial"],
        "toolchain": tools["toolchain"],
        "package_archive_sha256": tools["package_archive_sha256"],
        "firmware": firmware,
        "control": control,
        "serial_rollback_image": control["serial_control_image"],
        "supported_release_reference": release_ref,
        "physical_windows_at_freeze": envelope["physical"]["windows"],
        "sdk": {
            "source_revision": CHECKPOINT,
            "version": sdk_version,
            "source_sha256": builder.base.source_fingerprint(
                list(sdk.rglob("*.py")), root=sdk
            ),
        },
        "browser": {
            "source_revision": CHECKPOINT,
            "version": load_json_object(ROOT / "webusb/package.json")["version"],
            "source_sha256": page["source_sha256"],
        },
        "configuration_sha256": {
            path: sha256_file(checkpoint_path(path)) for path in config_paths
        },
        "qualification_plan": {
            "path": PLAN.relative_to(ROOT).as_posix(),
            "sha256": sha256_file(PLAN),
        },
    }


def staged_build_root(manifest):
    command = load_json_object(manifest)["command"]
    build = Path(command[command.index("--build-path") + 1])
    if not build.is_absolute() or build.name != "build":
        raise ValueError(f"unexpected staged build path: {build}")
    return build.parent


def normalized_linker_map(manifest):
    # GNU ld embeds the absolute staging directory in object and archive paths.
    return (
        (manifest.parent / "firmware.ino.map")
        .read_bytes()
        .replace(str(staged_build_root(manifest)).encode() + b"/", b"<workspace>/")
    )


def verify_rebuild(working, profile, manifest, candidate):
    """Compare a fresh staged build to its already-verified frozen counterpart."""
    expected = candidate["firmware"][profile]
    original = working / expected["manifest_relative_to_working"]
    manifest = manifest.resolve()
    if staged_build_root(manifest) == staged_build_root(original):
        raise ValueError(f"{profile}: expected an independent staged build")
    observed = inspect_build(manifest, candidate["toolchain"])
    # The checkout can advance while the effective source ID stays frozen.
    for name, value in observed.items():
        if name not in ("source_revision", "artifacts") and value != expected[name]:
            raise ValueError(f"{profile}: rebuilt {name} differs")

    def binaries(image):
        return [a for a in image["artifacts"] if a["path"] != "firmware.ino.map"]

    if binaries(observed) != binaries(expected) or len(observed["artifacts"]) != len(
        expected["artifacts"]
    ):
        raise ValueError(f"{profile}: rebuilt binary artifacts differ")
    if normalized_linker_map(original) != normalized_linker_map(manifest):
        raise ValueError(f"{profile}: rebuilt linker map differs")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--working", type=Path, required=True)
    parser.add_argument("--print", dest="emit", action="store_true")
    parser.add_argument(
        "--rebuilds",
        type=Path,
        nargs=2,
        metavar=("RATES_MANIFEST", "SERIAL_MANIFEST"),
        help="compare two independently rebuilt images with the frozen candidate",
    )
    args = parser.parse_args()
    candidate = make_candidate(args.working)
    if (args.rebuilds or not args.emit) and candidate != load_json_object(CANDIDATE):
        parser.exit(1, "Candidate differs from frozen inputs.\n")
    if args.rebuilds:
        for profile, manifest in zip(("rates", "serial"), args.rebuilds):
            verify_rebuild(args.working, profile, manifest, candidate)
    if args.emit:
        print(json.dumps(candidate, indent=2, sort_keys=True))
    elif args.rebuilds:
        print(
            "Verified both rebuilds, linked descriptors, binary artifacts and normalized maps."
        )
    else:
        print("Verified candidate, Serial rollback and qualification plan.")


if __name__ == "__main__":
    main()
