"""Content-addressed, offline-first native USB experiments."""

import re
import subprocess
import tempfile
from pathlib import Path

from thingdone_daq.models_v3 import V3Rate

from firmware.tests.rig_native_usb_benchmark import case_settings
from firmware.tools.experiment_evidence import (
    canonical_json_text,
    load_json_object,
    sha256_file,
)
from firmware.tools.run_input_isolation import digest, verify_hex

ROOT = Path(__file__).resolve().parents[2]
BASE = "fddfd6ad15d01d004cd3942965784223f531aa91"
FLAGS = [
    "--profile",
    "composite",
    "--experimental-rates",
    "--buffer-profile",
    "frame-tail",
]
# Private builder manifest and public image. The published manifest redacts paths.
CONTROL = {
    "git_commit": BASE,
    "build_id": "thingdaq-786d3f00aba010c3",
    "manifest_sha256": "3a65aa9a0fbdba59a28543c23a35cee890f540afffda3fc0915d06c0c8b78c30",
    "hex_sha256": "c1a832ebb988abad187f063a0b0b110c9e10db9cad54b0ff596d88e034a56d7a",
}
DEFAULT_CELL = {
    "source": "hardware",
    "width": 8,
    "streams": "gpio",
    "codecs": "raw",
    "gpio_rate_hz": 8000000,
    "rate_profile": 6,
}


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


def fingerprint(obj):
    return digest(canonical_json_text(obj).encode())


def write_once(path, obj):
    with path.open("x", encoding="utf-8") as handle:
        handle.write(canonical_json_text(obj))


def slug(name):
    if not re.fullmatch("[a-z][a-z0-9-]{0,63}", name):
        raise ValueError("unsafe experiment name")
    return name


def image(path, profile):
    manifest = load_json_object(path)
    source = manifest["source"]
    data = path.with_name("firmware.ino.hex").read_bytes()
    if (
        sum(record["path"] == "firmware.ino.hex" for record in manifest["artifacts"])
        != 1
    ):
        raise ValueError("missing or ambiguous HEX record")
    verify_hex(data, manifest)
    usb = manifest["usb_profile"]
    if (
        source["firmware_inputs_clean"] is not True
        or source.get("firmware_input_changes")
        or usb["name"] != profile
        or usb.get("capacity_source")
        or source["build_id"] != "thingdaq-" + source["source_id"][:16]
    ):
        raise ValueError("unexpected or diagnostic firmware identity")
    return manifest, {
        "git_commit": source["git_commit"],
        "build_id": source["build_id"],
        "manifest_sha256": sha256_file(path),
        "hex_sha256": digest(data),
    }


def settings_for(cell, manifest):
    if (
        set(cell) not in (set(DEFAULT_CELL), set(DEFAULT_CELL) | {"checksum_mode"})
        or cell.get("checksum_mode", "adler32") not in ("adler32", "zero")
        or cell["source"] not in ("hardware", "synthetic")
        or cell["streams"] not in ("combined", "gpio")
        or cell["width"] not in (8, 16)
        or cell["codecs"] not in ("raw", "compressed")
    ):
        raise ValueError("unknown native case")
    settings = case_settings(cell)
    if (
        V3Rate.for_profile(settings.rate_profile).gpio_sample_rate_hz
        != cell["gpio_rate_hz"]
    ):
        raise ValueError("rate/page mismatch")
    if manifest is None:
        if cell != DEFAULT_CELL:
            raise ValueError("custom tuples require their build manifest")
        return settings
    usb = manifest["usb_profile"]
    if ("--gpio8-zero" in usb.get("research_flags", [])) != (
        cell.get("checksum_mode") == "zero"
    ):
        raise ValueError("checksum policy differs from build")
    pages = usb["experimental_rate_pages"]
    filters = pages["configuration_filters"].get(str(cell["rate_profile"]), {})
    if (
        usb["buffer_profile"] != "frame-tail"
        or pages["cpu_profile"] != settings.cpu_profile
        or settings.stream_mask not in pages["stream_masks"]
        or not any(
            p["rate_profile"] == cell["rate_profile"]
            and p["gpio_sample_rate_hz"] == cell["gpio_rate_hz"]
            for p in pages["rate_profiles"]
        )
        or any(getattr(settings, k, None) != v for k, v in filters.items())
    ):
        raise ValueError("case outside enabled firmware pages")
    return settings


def plan(
    experiment="control",
    manifest_path=None,
    *,
    cell=None,
    board=None,
    cpus=None,
    serial=None,
):
    slug(experiment)
    cell = DEFAULT_CELL if cell is None else cell
    head = git("rev-parse", "HEAD")
    branch = git("branch", "--show-current")
    build = CONTROL
    manifest = None
    if manifest_path:
        manifest, build = image(manifest_path, "composite")
    if experiment == "control":
        if (
            build != CONTROL
            or cell != DEFAULT_CELL
            or (
                manifest is not None
                and git("rev-parse", "HEAD:daq_api/src")
                != git("rev-parse", BASE + ":daq_api/src")
            )
        ):
            raise ValueError("control differs from v1.3.1")
    elif not manifest or build["git_commit"] != head:
        raise ValueError("candidate must match this checkout")
    if experiment != "control":
        from firmware.tools.stream131_build import inspect_build

        expected = dict(inspect_build(manifest_path), kind="candidate", commit=head)
        if expected != load_json_object(manifest_path.with_name("inspection.json")):
            raise ValueError("unverified or diagnostic candidate")
    settings = settings_for(cell, manifest)
    common = {
        "schema_version": 1,
        "experiment": experiment,
        "baseline_sha": BASE,
        "branch": branch,
        "branch_sha": head,
        "build": build.copy(),
        "build_flags": [
            *FLAGS,
            *(manifest["usb_profile"].get("research_flags", []) if manifest else []),
        ],
        "sdk_tree": git("rev-parse", "HEAD:daq_api/src"),
        "runner_tree": git("rev-parse", "HEAD:firmware/tools"),
        "worker_blob": git(
            "rev-parse", "HEAD:firmware/tests/rig_native_usb_benchmark.py"
        ),
        "board": board or "unassigned",
        "recovery": serial,
        "stimulus": "unstimulated" if cell["source"] == "hardware" else "synthetic",
        "cell": cell.copy(),
        "settings_hex": settings.to_bytes().hex(),
        "transport": "usb",
        "cpus": cpus,
        "in_transfers": 8,
        "transfer_bytes": 16384,
        "read_size": 65536,
        "warmup": 5,
    }
    cases = []
    windows = [(10, 1), (60, 1), (60, 2)]
    if experiment in ("gpio8", "zero"):
        from firmware.tools.stream131 import gpio8_budget

        budget = gpio8_budget(cell["gpio_rate_hz"])
        mode = {}
        if experiment == "zero":
            mode = {"checksum_mode": cell["checksum_mode"]}
            binary = manifest["binary_inspection"]
            usb = manifest["usb_profile"]
            common["geometry"] = {
                "cpu_hz": 600000000,
                "link_mbps": 480,
                "frame_bytes": 4092,
                "samples": 4032,
                "layout_sha256": fingerprint(
                    [
                        manifest["target"]["fqbn"],
                        usb["buffer_settings"],
                        usb["experimental_rate_pages"],
                        usb["linked_descriptors"]["high_speed"],
                        *[
                            binary[k]
                            for k in (
                                "gpio_raw_dma_buffers",
                                "gpio_packed_buffers",
                                "adc_dma_buffers",
                                "packet_buffers",
                                "experimental_capture_budgets",
                            )
                        ],
                    ]
                ),
            }
        if not budget["admitted"] or cell != dict(
            DEFAULT_CELL,
            rate_profile=cell["rate_profile"],
            gpio_rate_hz=cell["gpio_rate_hz"],
            **mode,
        ):
            raise ValueError(budget.get("reason", "expected hardware GPIO8 RAW"))
        common["memory"] = expected["memory"]
        common["irq_bytes"] = expected["irq_bytes"]
        windows.append((600, 1))
    for duration, repetition in windows:
        spec = dict(common, duration=duration, repetition=repetition)
        cases.append(dict(spec, case_id=fingerprint(spec)))
    return cases


def attempt_dir(working, case):
    parent = working.resolve()
    for part in ("runs", slug(case["experiment"]), case["case_id"]):
        if not re.fullmatch("[a-z0-9-]+", part) or (parent / part).is_symlink():
            raise ValueError("unsafe attempt directory")
        parent = parent / part
        parent.mkdir(mode=0o700, exist_ok=True)
    path = Path(tempfile.mkdtemp(dir=parent, prefix="attempt-"))
    write_once(path / "case.json", case)
    return path


def native_args(case):
    cell = case["cell"]
    return (
        ["--checksum-mode", cell["checksum_mode"]] if "checksum_mode" in cell else []
    ) + [
        arg
        for key in (
            "transport",
            "source",
            "streams",
            "width",
            "codecs",
            "gpio_rate_hz",
            "in_transfers",
            "transfer_bytes",
            "warmup",
            "duration",
            "repetition",
        )
        for arg in ("--" + key.replace("_", "-"), str(cell.get(key, case.get(key))))
    ]


def commands(sub):
    from firmware.tools.stream131_build import build
    from firmware.tools.stream131_campaign import campaign
    from firmware.tools.stream131_report import command

    command(sub)
    from firmware.tools.stream131_zero import paired

    pair = sub.add_parser("paired", help="compare two matched indexed GPIO8 builds")
    pair.add_argument("--manifest", type=Path, help="Adler control")
    pair.add_argument("--zero-manifest", type=Path)
    pair.add_argument("--working", type=Path, required=True)
    pair.add_argument(
        "--live",
        action="store_true",
        help="omit both manifests to track retained jobs only",
    )
    pair.set_defaults(handler=paired)
    cmd = sub.add_parser(
        "run", help="exercise fixtures or explicitly request an assigned rig"
    )
    cmd.add_argument("--working", required=True, type=Path)
    cmd.add_argument("--live", action="store_true")
    cmd.add_argument("--manifest", type=Path)
    cmd.add_argument("--cell", type=Path, help="native case JSON for a candidate image")
    cmd.add_argument("--experiment", default="control")
    cmd.set_defaults(handler=campaign)
    build_cmd = sub.add_parser(
        "build", help="check a private frame-tail Composite build"
    )
    build_cmd.add_argument("--gpio8-index", action="store_true")
    build_cmd.add_argument("--gpio8-zero", action="store_true")
    build_cmd.set_defaults(handler=build)
    cmd = sub.add_parser("plan", help="print immutable cases without contacting a rig")
    cmd.add_argument("--experiment", default="control")
    cmd.add_argument("--manifest", type=Path)
    cmd.add_argument("--cell", type=Path, help="native case JSON for a candidate image")
    cmd.set_defaults(
        handler=lambda args: print(
            canonical_json_text(
                plan(
                    args.experiment,
                    args.manifest,
                    cell=load_json_object(args.cell) if args.cell else None,
                )
            ),
            end="",
        )
    )
