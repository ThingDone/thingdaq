"""Run the pinned Composite builder in disposable private staging."""

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from firmware.tools import build_composite_usb as composite
from firmware.tools import build_firmware as base
from firmware.tools.stream131_cases import (
    FLAGS,
    ROOT,
    git,
    load_json_object,
    sha256_file,
    write_once,
)


def inspect_build(path):
    m = load_json_object(path)
    usb = m["usb_profile"]
    binary = m["binary_inspection"]
    memory = m["memory_usage"]
    profile = composite.pinned_profile("composite")
    base.validate_memory_headroom(memory, minimum_heap_bytes=profile.minimum_heap_bytes)
    if (
        m["target"]["core_version"] != base.CORE_VERSION
        or base.COMPILER_VERSION not in m["compiler"]["identity"].split()
        or m["target"]["fqbn"] != profile.fqbn
        or usb["name"] != "composite"
        or usb["buffer_profile"] != "frame-tail"
        or usb.get("capacity_source")
        or not usb["linked_descriptors"]["high_speed"]["interfaces"]
        or not usb["linked_descriptors"]["full_speed"]["interfaces"]
    ):
        raise ValueError("wrong toolchain or USB personality")
    hashes = {}
    for record in m["artifacts"]:
        name = record["path"]
        artifact = path.with_name(name)
        if (
            name in hashes
            or artifact.is_symlink()
            or sha256_file(artifact) != record["sha256"]
            or artifact.stat().st_size != record["size_bytes"]
        ):
            raise ValueError("artifact mismatch")
        hashes[name] = record["sha256"]
    if not {"firmware.ino." + ext for ext in ("elf", "hex", "map")} <= hashes.keys():
        raise ValueError("incomplete linked image")
    irq = usb["diagnostic_budget"]
    pages = usb["experimental_rate_pages"]["rate_profiles"]
    page = base.V3_CONTRACT["gpio8_research"]["rate_profile"]
    indexed = any(p["rate_profile"] == page for p in pages)
    flags = ["--gpio8-index"]
    flex = "flexio4_research" in usb
    if flex or "gpio4_research" in usb:
        key = "flexio4_research" if flex else "gpio4_research"
        if usb[key] != base.V3_CONTRACT[key] or (flex and "gpio4_research" in usb):
            raise ValueError("invalid GPIO4 profile")
        if m["target"]["carrier"] != "bare":
            raise ValueError("GPIO4 requires direct inputs")
        flags.extend(["--gpio4-packed", "--carrier", "bare"])
    if flex:
        flags.append("--flexio4")
    if (usb.get("research_flags") or indexed) and (
        usb.get("research_flags") != flags
        or usb["experimental_rate_pages"] != base.enabled_rate_pages(True, flex)
    ):
        raise ValueError("indexed page or research flags differ from contract")
    budgets = binary["experimental_capture_budgets"]
    if (
        not pages
        or {p["rate_profile"] for p in pages}
        != {r["rate_profile"] for r in budgets["layouts"]}
        or irq["diagnostic_irq_estimate_bytes"] > irq["diagnostic_irq_budget_bytes"]
        or irq["diagnostic_irq_budget_bytes"] > 256
        or memory["flash"]["free_for_files_bytes"] < 0
        or not binary["linker_memory"]["sections"]
    ):
        raise ValueError("incomplete pages or resource budget exceeded")
    dma = [budgets["deadline_stop_tcd"]]
    for group in ("gpio_raw_dma_buffers", "adc_dma_buffers"):
        dma.extend(binary[group]["allocations"].values())
    if any(row["alignment_bytes"] < 32 or int(row["address"], 16) % 32 for row in dma):
        raise ValueError("misaligned DMA")
    return {
        "artifacts": hashes,
        "manifest_sha256": sha256_file(path),
        "memory": memory,
        "itcm_banks": (memory["ram1"]["code_bytes"] + 32767) // 32768,
        "irq_bytes": irq["diagnostic_irq_estimate_bytes"],
        "pages": pages,
        "dma_alignment_bytes": 32,
        "linked_descriptors": usb["linked_descriptors"],
    }


def build(args):
    scratch = ROOT / "benchmark-scratch"
    scratch.mkdir(exist_ok=True)
    if not shutil.which("arduino-cli") or (
        base.CORE_VERSION,
        base.COMPILER_VERSION,
    ) != ("1.62.0", "15.2.1"):
        raise ValueError("missing CLI or unexpected Teensy pins")
    head = git("rev-parse", "HEAD")
    dirty = bool(git("status", "--porcelain"))
    with tempfile.TemporaryDirectory(prefix="stream131-stage-", dir=scratch) as staging:
        subprocess.run(
            [
                sys.executable,
                "firmware/tools/build_composite_usb.py",
                *FLAGS,
                *(["--gpio8-index"] if args.gpio8_index else []),
                *(["--gpio4-packed", "--carrier", "bare"] if args.gpio4_packed else []),
                *(["--flexio4"] if args.flexio4 else []),
                "--working",
                staging,
            ],
            cwd=ROOT,
            check=True,
        )
        (path,) = Path(staging).glob("teensy-core-*/artifacts/build-manifest.json")
        report = inspect_build(path)
        source = load_json_object(path)["source"]
        if source["git_commit"] != head or git("rev-parse", "HEAD") != head:
            raise ValueError("checkout changed during build")
        diagnostic = (
            dirty
            or bool(git("status", "--porcelain"))
            or not source["firmware_inputs_clean"]
        )
        kind = "diagnostic" if diagnostic else "candidate"
        dest = Path(tempfile.mkdtemp(prefix="stream131-" + kind + "-", dir=scratch))
        for name in [*report["artifacts"], path.name]:
            shutil.copyfile(path.with_name(name), dest / name)
        write_once(dest / "inspection.json", dict(report, kind=kind, commit=head))
    print(dest / "build-manifest.json")
