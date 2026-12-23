"""Reconcile a pair of staged release builds with their linked memory budgets."""

import argparse
import json
import re
from pathlib import Path

if __package__:
    from . import build_firmware as base
    from .build_composite_usb import pinned_profile
    from .dump_usb_descriptors import inspect as descriptors
else:
    import build_firmware as base
    from build_composite_usb import pinned_profile
    from dump_usb_descriptors import inspect as descriptors

BANK = 32768
TOOLS = (
    Path.home()
    / ".arduino15/packages/teensy/tools/teensy-compile"
    / base.COMPILER_VERSION
    / "arm/bin"
)


def check(ok, message):
    if not ok:
        raise base.BuildError(message)


def margins(kind, code, banks, padding, stack, heap, irq):
    check(kind in ("serial", "composite"), "unknown profile")
    check(
        0 < code <= BANK and banks == 1 and padding == BANK - code,
        "ITCM bank count, size or padding",
    )
    result = {
        "itcm_margin": padding,
        "stack_margin": stack - BANK,
        "heap_margin": heap - pinned_profile(kind).minimum_heap_bytes,
    }
    if kind == "composite":
        check(type(irq) is int and irq > 0, "missing IRQ estimate")
        result["irq_margin"] = 256 - irq
    check(min(result.values()) >= 0, f"budget exceeded {result}")
    return result


def linked_sizes(elf, linker, memory):
    sizes = {}
    for line in base.run_command(
        [str(TOOLS / "arm-none-eabi-size"), "-A", str(elf)]
    ).stdout.splitlines():
        if line.startswith("."):
            name, size, address = line.split()
            sizes[name] = int(size)
            if name.startswith((".text.", ".data", ".ARM.exidx", ".bss")):
                match = re.search(
                    rf"^{re.escape(name)}\s+(0x\w+)\s+(0x\w+)", linker, re.MULTILINE
                )
                check(
                    match
                    and tuple(int(n, 16) for n in match.groups())
                    == (int(address), int(size)),
                    f"map/ELF mismatch {name}",
                )
    symbols = {}
    output = base.run_command([str(TOOLS / "arm-none-eabi-nm"), str(elf)]).stdout
    for key in ("_estack", "_ebss", "_itcm_block_count"):
        symbol = re.search(rf"^(\w+) \w {key}$", output, re.MULTILINE)
        value = re.search(rf"^\s*(0x\w+)\s+{key} =", linker, re.MULTILINE)
        check(
            symbol and value and int(symbol[1], 16) == int(value[1], 16),
            f"missing or inconsistent {key}",
        )
        symbols[key] = int(symbol[1], 16)
    code = sizes[".text.itcm"] + sizes[".ARM.exidx"]
    stack = symbols["_estack"] - symbols["_ebss"]
    ram = memory["ram1"]
    variables = sizes[".data"] + sizes[".bss"]
    check(
        code == ram["code_bytes"]
        and variables == ram["variables_bytes"]
        and stack == ram["free_for_locals_bytes"]
        and symbols["_ebss"] == base.DTCM_START + variables
        and symbols["_estack"] == base.DTCM_END - BANK
        and sizes[".bss.dma"] == memory["ram2"]["variables_bytes"],
        "RAM summary mismatch",
    )
    flash = {
        "code_bytes": sizes[".text.code"] + code,
        "data_bytes": sizes[".text.progmem"] + sizes[".data"],
        "headers_bytes": sizes[".text.headers"] + sizes[".text.csf"],
    }
    total = sum(flash.values())
    check(
        memory["flash"] == dict(flash, free_for_files_bytes=2031616 - total),
        "flash summary mismatch",
    )
    return total, code, stack, symbols["_itcm_block_count"]


def inspect(root, kind):
    paths = list((root / kind).glob("teensy-core-*/artifacts/build-manifest.json"))
    check(len(paths) == 1, f"expected one {kind} build under {root}")
    path = paths[0]
    manifest = json.loads(path.read_text())
    artifacts = {row["path"]: row for row in manifest["artifacts"]}
    files = {}
    for suffix in ("elf", "map", "hex", "eep"):
        file = path.with_name("firmware.ino." + suffix)
        row = artifacts[file.name]
        check(
            file.stat().st_size == row["size_bytes"]
            and base.sha256(file) == row["sha256"],
            f"artifact mismatch {file}",
        )
        files[suffix] = file
    memory = base.parse_memory_usage((root / (kind + ".log")).read_text())
    check(memory == manifest["memory_usage"], "size log/manifest mismatch")
    usb = manifest["usb_profile"]
    profile = pinned_profile(kind)
    check(
        usb["name"] == kind and manifest["target"]["fqbn"] == profile.fqbn,
        "wrong build",
    )
    check(
        descriptors(files["elf"], TOOLS / "arm-none-eabi-objdump")
        == usb["linked_descriptors"],
        "USB descriptor mismatch",
    )
    check(
        manifest["target"]["core_version"] == base.CORE_VERSION
        and base.COMPILER_VERSION in manifest["compiler"]["identity"]
        and manifest["release_policy"]["supported_rate_profile_mask"]
        == 1 << base.BOARD_DEFAULTS["rate_profile"]
        and "capacity_source" not in usb,
        "wrong toolchain or release policy",
    )
    binary = manifest["binary_inspection"]
    linker = files["map"].read_text()
    flash, code, stack, banks = linked_sizes(files["elf"], linker, memory)
    nm = base.run_command(
        [
            str(TOOLS / "arm-none-eabi-nm"),
            "--print-size",
            "--size-sort",
            "--demangle",
            str(files["elf"]),
        ]
    ).stdout
    packet = base.packet_buffer_usage(nm)
    managed = base.managed_memory_usage(nm, cdc_tx_bytes=profile.cdc_tx_bytes)
    measured = {
        "packet_buffers": packet,
        "auxiliary_input_resources": base.auxiliary_input_resource_contract(),
        "auxiliary_input_workspace": base.auxiliary_input_workspace_usage(nm),
        "gpio_paired_join_state": base.gpio_paired_join_state_usage(nm),
        "managed_memory": managed,
        "adc_dma_buffers": base.adc_dma_buffer_usage(nm),
        "gpio_raw_dma_buffers": base.gpio_raw_dma_buffer_usage(nm),
        "gpio_packed_buffers": base.gpio_packed_buffer_usage(nm),
        "linker_memory": base.linker_map_memory_usage(
            linker, memory, minimum_heap_bytes=profile.minimum_heap_bytes
        ),
    }
    for key, value in measured.items():
        check(binary[key] == value, f"disagreeing {key}")
    symbols = base.parse_nm_symbols(nm)
    ep0, size, _ = symbols["usb_descriptor_buffer"]
    check(
        size == profile.descriptor_buffer_bytes
        and usb["ep0_dma_buffer"] == {"address": ep0, "bytes": size},
        "EP0 mismatch",
    )
    irq = None
    extra = {}
    if kind == "composite":
        settings = base.BUFFER_PROFILES["frame-tail"]
        flags = usb.get("research_flags", [])
        known = ["--" + flag.replace("_", "-") for flag in base.GPIO_FLAGS]
        check(flags == [f for f in known if f in flags], "invalid qualification flags")
        indexed, rle, indexed_rle = (f in flags for f in known)
        check(
            usb["buffer_settings"] == settings
            and usb["experimental_rate_pages"]
            == base.enabled_rate_pages(indexed, rle, indexed_rle),
            "wrong rate or buffer profile",
        )
        diag = base.composite_diagnostic_budget(
            symbols,
            path.parents[1] / "build",
            slots=settings["slots"],
            copy_bytes=settings["copy_bytes"],
        )
        check(diag == usb["diagnostic_budget"], "IRQ summary mismatch")
        irq = diag["diagnostic_irq_estimate_bytes"]
        capture = base.experimental_capture_budgets(
            packet,
            measured["gpio_raw_dma_buffers"],
            measured["auxiliary_input_resources"],
            indexed=indexed or indexed_rle,
        )
        capture["deadline_stop_tcd"] = base.dma_allocation_usage(
            nm,
            {"terminal": ("thingdaq::gpio_capture::deadline_stop_descriptor", 32)},
            owner="high-rate GPIO deadline stop",
            alignment=base.GPIO_RAW_DMA_BUFFER_ALIGNMENT,
        )["allocations"]["terminal"]
        check(capture == binary["experimental_capture_budgets"], "capture mismatch")
        extra = {
            "irq": irq,
            "stop_descriptor": capture["deadline_stop_tcd"]["bytes"],
            **{
                k.rsplit("::", 1)[-1]: v["bytes"]
                for k, v in diag["allocations"].items()
            },
        }
    elif "experimental_rate_pages" in usb:
        raise base.BuildError("Serial experimental page")
    heap = memory["ram2"]["free_for_heap_bytes"]
    padding = memory["ram1"]["padding_bytes"]
    headroom = margins(kind, code, banks, padding, stack, heap, irq)
    pages = packet["total_frames"]
    page = packet["total_bytes"] // pages
    payload = (
        (page - base.V3_CONTRACT["extension_plan"]["frame_overhead_bytes"]) // 32 * 32
    )
    check(
        payload == base.V3_CONTRACT["extension_plan"]["firmware_page_bytes"],
        "unexpected page",
    )
    # Both queues are statically asserted equal to linked packet capacity.
    # Reserve a disjoint page for RLE selection, even when all frames fall back.
    # Count logical bytes for both streams before any compression.
    rates = [base.V3_CONTRACT["defaults"]]
    if kind == "composite":
        rates += usb["experimental_rate_pages"]["rate_profiles"]
    filters = usb.get("experimental_rate_pages", {}).get("configuration_filters", {})
    peak = 0
    depth = measured["auxiliary_input_resources"]["raw_ring_depth_per_bank"]
    raw_ring_us = []
    for row in rates:
        limits = filters.get(str(row["rate_profile"]), {})
        width = limits.get("gpio_width_bits", 16) // 8
        demand = row["gpio_sample_rate_hz"] * width
        raw_ring_us.append(
            depth * (payload // width) * 1_000_000 // row["gpio_sample_rate_hz"]
        )
        if limits.get("stream_mask", 3) & 1:
            demand += 4 * row["adc_pair_rate_hz"]
        peak = max(peak, demand)
    if "flexio4_mask" in usb:
        packed = base.flexio4_pages(usb["flexio4_mask"])
        check(
            kind == "composite"
            and manifest["target"]["carrier"] == "bare"
            and usb.get("flexio4_pages") == packed,
            "packed profile mismatch",
        )
        for row in packed:
            check(
                row["dma_requests"] * 8 == payload
                and row["frame_bytes"] == payload // 2 + 60,
                "packed frame geometry",
            )
            raw_ring_us.append(depth * payload * 1_000_000 // row["hz"])
            # A packed frame still leases one complete packet page.
            peak = max(peak, row["hz"])
    metrics = dict(
        flash=flash,
        itcm=code,
        banks=banks,
        padding=padding,
        stack=stack,
        heap=heap,
        ep0=size,
        queue_depth=pages,
        gpio_ring_depth=depth,
        gpio_raw_ring_us=min(raw_ring_us),
        shared_codec_scratch=page,
        raw_pool_us=(pages - 1) * payload * 1_000_000 // peak,
        **headroom,
        **extra,
        **{row["owner"]: row["bytes"] for row in managed["allocations"]},
    )
    return {
        "commit": manifest["source"]["git_commit"],
        "elf_sha256": artifacts[files["elf"].name]["sha256"],
        "metrics": metrics,
    }


def report(root, controls=None):
    result = {}
    for kind in ("serial", "composite"):
        image = inspect(root, kind)
        before = inspect(controls, kind)["metrics"] if controls else image["metrics"]
        image["delta"] = {key: n - before[key] for key, n in image["metrics"].items()}
        result[kind] = image
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--controls", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(report(args.root, args.controls), indent=2, sort_keys=True))
    except (base.BuildError, KeyError, OSError, TypeError, ValueError) as error:
        parser.error(f"invalid budget evidence: {error}")
