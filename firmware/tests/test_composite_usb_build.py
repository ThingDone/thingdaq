"""Check that the private Arduino platform is the only target of a core patch."""

import json
import subprocess
import sys
from dataclasses import replace

import pytest

from firmware.tools import build_composite_usb as builder


@pytest.fixture
def installation(tmp_path, monkeypatch):
    installed = tmp_path / "installation"
    platform = installed / builder.PLATFORM
    core = platform / "cores/teensy4"
    core.mkdir(parents=True)
    header = core / "usb_desc.h"
    header.write_text("#define EXAMPLE 1\n")
    usb = core / "usb.c"
    usb.write_text("// upstream\n")
    (core / "usb_serial.c").touch()
    (core / "usb_desc.c").touch()
    boards = platform / "boards.txt"
    properties = platform / "platform.txt"
    boards.touch()
    properties.touch()
    pin = builder.platform_hash(platform)
    monkeypatch.setattr(builder, "UPSTREAM_SHA256", pin)
    for tool, version in builder.TEENSY_TOOLS.items():
        (installed / "packages/teensy/tools" / tool / version).mkdir(parents=True)
    (installed / "packages/builtin").mkdir()
    for index in ("package_index", "package_teensy_index", "library_index"):
        (installed / f"{index}.json").write_text("{}")
    common = tmp_path / "common"
    common.mkdir()
    fix = common / "completion.patch"
    fix.write_text(
        "--- a/cores/teensy4/usb.c\n+++ b/cores/teensy4/usb.c\n"
        "@@ -1 +1 @@\n-// upstream\n+// corrected\n"
    )
    monkeypatch.setattr(builder, "COMMON_PATCHES", common)
    monkeypatch.setattr(builder, "COMMON_HASHES", {fix.name: builder.base.sha256(fix)})
    usb.write_text("// corrected\n")
    monkeypatch.setattr(builder, "SERIAL_SHA256", builder.platform_hash(platform))
    patches = tmp_path / "patches"
    patches.mkdir()
    (patches / "usb.patch").write_text(
        "--- a/cores/teensy4/usb_desc.h\n+++ b/cores/teensy4/usb_desc.h\n"
        "@@ -1 +1 @@\n-#define EXAMPLE 1\n+#define EXAMPLE 2\n"
    )
    discovery = core / "usb_thingdaq_discovery.inc"
    (patches / "discovery.patch").write_text(
        "--- /dev/null\n+++ b/cores/teensy4/usb_thingdaq_discovery.inc\n"
        "@@ -0,0 +1 @@\n+// discovery\n"
    )
    monkeypatch.setattr(builder, "PATCHES", patches)
    monkeypatch.setattr(
        builder,
        "PATCH_HASHES",
        {p.name: builder.base.sha256(p) for p in patches.glob("*.patch")},
    )
    header.write_text("#define EXAMPLE 2\n")
    discovery.write_text("// discovery\n")
    monkeypatch.setattr(builder, "PATCHED_SHA256", builder.platform_hash(platform))
    header.write_text("#define EXAMPLE 1\n")
    usb.write_text("// upstream\n")
    discovery.unlink()
    return installed


def test_private_stage_patches_only_its_copy(tmp_path, installation):
    # Maestro's real Working directory is nested inside the main checkout.
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    workspace = builder.stage_workspace(tmp_path / "Working", installation)
    header = builder.PLATFORM / "cores/teensy4/usb_desc.h"
    assert (workspace / "data" / header).read_text() == "#define EXAMPLE 2\n"
    assert (installation / header).read_text() == "#define EXAMPLE 1\n"
    config = json.loads((workspace / "arduino-cli.yaml").read_text())
    assert config["directories"] == {
        "data": str(workspace / "data"),
        "downloads": str(workspace / "downloads"),
        "user": str(workspace / "sketchbook"),
    }
    assert config["build_cache"]["path"] == str(workspace / "cache")


def test_drift_is_rejected_before_patching(tmp_path, installation):
    (installation / builder.PLATFORM / "boards.txt").write_text("changed")
    with pytest.raises(
        builder.base.BuildError, match="unexpected Teensy platform SHA-256"
    ):
        builder.stage_workspace(tmp_path / "Working", installation)


def test_unpinned_recipe_override_is_rejected(tmp_path, installation):
    (installation / builder.PLATFORM / "platform.local.txt").write_text(
        "build.usbtype=USB_SERIAL"
    )
    with pytest.raises(
        builder.base.BuildError, match="unexpected Teensy platform SHA-256"
    ):
        builder.stage_workspace(tmp_path / "Working", installation, profile="serial")


def test_rejects_working_inside_shared_installation(installation):
    with pytest.raises(builder.base.BuildError, match="outside the installed"):
        builder.stage_workspace(installation / "Working", installation)
    assert not (installation / "Working").exists()


def test_reapplying_requires_complete_patched_tree(tmp_path, installation):
    workspace = builder.stage_workspace(tmp_path / "Working", installation)
    platform = workspace / "data" / builder.PLATFORM
    builder.patch_platform(platform)
    assert builder.platform_hash(platform) == builder.PATCHED_SHA256
    (platform / "boards.txt").write_text("partially modified")
    with pytest.raises(
        builder.base.BuildError, match="unexpected Teensy platform SHA-256"
    ):
        builder.patch_platform(platform)


def test_rejects_partially_applied_series(installation):
    # Only the header patch landed. Recovery must detect the missing discovery file.
    platform = installation / builder.PLATFORM
    (platform / "cores/teensy4/usb_desc.h").write_text("#define EXAMPLE 2\n")
    with pytest.raises(
        builder.base.BuildError, match="unexpected Teensy platform SHA-256"
    ):
        builder.patch_platform(platform)
    assert not (platform / "cores/teensy4/usb_thingdaq_discovery.inc").exists()


def test_incomplete_patch_series_rejected(tmp_path, installation):
    (builder.PATCHES / "usb.patch").write_text("")
    with pytest.raises(
        builder.base.BuildError, match="incomplete or changed Teensy patch series"
    ):
        builder.stage_workspace(tmp_path / "Working", installation)


@pytest.mark.parametrize("name", ["serial", "composite"])
def test_common_patch_and_staged_drift_fail_closed(tmp_path, installation, name):
    workspace, profile = builder.stage_profile(tmp_path / "Working", installation, name)
    platform = workspace / "data" / builder.PLATFORM
    builder.patch_platform(platform, name)
    assert profile.platform["staged_sha256"] == builder.platform_hash(platform)
    usb = platform / "cores/teensy4/usb.c"
    assert usb.read_text() == "// corrected\n"
    assert (
        installation / builder.PLATFORM / "cores/teensy4/usb.c"
    ).read_text() == "// upstream\n"
    usb.write_text("// drift\n")
    with pytest.raises(builder.base.BuildError, match="staged platform SHA-256"):
        builder.build_profile(workspace, installation, name)
    (builder.COMMON_PATCHES / "completion.patch").write_text("changed")
    with pytest.raises(builder.base.BuildError, match="changed Teensy patch series"):
        builder.stage_workspace(tmp_path / "Working", installation, profile=name)


def test_real_pins_and_variant_identity():
    assert (
        builder.UPSTREAM_SHA256
        == "36a34f2bc489ed39eafee2e760191ada53fc69e522b28dff8a6eb1aa2008d29e"
    )
    assert (
        len({builder.UPSTREAM_SHA256, builder.SERIAL_SHA256, builder.PATCHED_SHA256})
        == 3
    )
    for name in ("upstream", "serial", "composite"):
        _, patches = builder.patch_series(name)
        assert len(patches) == {"upstream": 0, "serial": 1, "composite": 8}[name]


def test_reproducible_profile_identity(tmp_path, installation, monkeypatch):
    base = builder.base
    # Synthetic patches live under tmp_path. Hash them relative to that test root.
    monkeypatch.setattr(base, "REPOSITORY_ROOT", tmp_path)

    def identity(profile):
        inputs = tuple(p for p in profile.extra_inputs if p.suffix == ".patch")
        return base.build_identity(
            {"SOURCE_DATE_EPOCH": "0"},
            inputs=(*inputs, installation / builder.PLATFORM / "boards.txt"),
            platform_hash=base.profile_fingerprint(profile),
        ).build_id

    builds = {}
    for name in ("upstream", "serial", "composite"):
        first, profile = builder.stage_profile(tmp_path / "Working", installation, name)
        second, repeated = builder.stage_profile(
            tmp_path / "Working", installation, name
        )
        assert first != second and profile == repeated
        assert identity(profile) == identity(repeated)
        builds[name] = identity(profile)
    rates = replace(profile, experimental_rates=True)
    tail = replace(rates, buffer_profile="frame-tail")
    assert len({*builds.values(), identity(rates), identity(tail)}) == 5
    assert identity(
        replace(profile, platform={"staged_sha256": "00" * 32})
    ) != identity(profile)
    (builder.COMMON_PATCHES / "completion.patch").write_text("changed")
    assert identity(profile) != builds["composite"]


@pytest.mark.parametrize("name", ["upstream", "serial", "composite"])
@pytest.mark.parametrize("carrier", ["auto", "bare", "rev-c"])
def test_build_entry_selects_profile(
    tmp_path, installation, monkeypatch, name, carrier
):
    working = tmp_path / "Working"
    args = [
        "build_composite_usb",
        "--working",
        str(working),
        "--arduino-data",
        str(installation),
    ]
    if name != "serial":
        args.extend(["--profile", name])
    if name == "composite":
        args.extend(["--experimental-rates", "--buffer-profile", "frame-tail"])
    if carrier != "auto":
        args.extend(["--carrier", carrier])
    monkeypatch.setattr(sys, "argv", args)
    builds = []

    def capture_build(cli, *, workspace, profile, carrier):
        builds.append((workspace, profile, carrier))

    monkeypatch.setattr(builder.base, "build", capture_build)
    assert builder.main() == 0
    [(workspace, profile, selected_carrier)] = builds
    assert selected_carrier == carrier
    assert workspace.parent == working
    assert profile.name == name
    composite = name == "composite"
    assert profile.fqbn == (
        builder.base.FQBN.replace("usb=serial", "usb=thingdaq")
        if composite
        else builder.base.FQBN
    )
    assert profile.usb_type == ("USB_THINGDAQ_COMPOSITE" if composite else "USB_SERIAL")
    assert profile.session_lease_ms == (5000 if composite else None)
    assert profile.cdc_tx_bytes == (6144 if composite else 8192)
    assert profile.experimental_rates == composite
    assert profile.buffer_profile == ("frame-tail" if composite else None)
    hashes = {} if name == "upstream" else builder.COMMON_HASHES.copy()
    if composite:
        hashes.update(builder.PATCH_HASHES)
    assert profile.platform["patches"] == hashes
    assert {
        p.name: builder.base.sha256(p)
        for p in profile.extra_inputs
        if p.suffix == ".patch"
    } == hashes
    platform = workspace / "data" / builder.PLATFORM
    expected_hash = {
        "serial": builder.SERIAL_SHA256,
        "composite": builder.PATCHED_SHA256,
        "upstream": builder.UPSTREAM_SHA256,
    }[name]
    assert (
        profile.platform["staged_sha256"]
        == builder.platform_hash(platform)
        == expected_hash
    )
    for path, digest in profile.platform["staged_files"].items():
        assert builder.base.sha256(platform / path) == digest
    assert (
        builder.platform_hash(installation / builder.PLATFORM)
        == builder.UPSTREAM_SHA256
    )


@pytest.mark.parametrize(("keepalive", "lease"), [(0, 5000), (1000, 1000), (1, 2**31)])
def test_invalid_session_timing_rejected(
    tmp_path, installation, monkeypatch, keepalive, lease
):
    config = json.loads(builder.DESCRIPTOR_CONFIG.read_text())
    config["vendor_session"].update(host_keepalive_ms=keepalive, lease_ms=lease)
    invalid = tmp_path / "experiment.json"
    invalid.write_text(json.dumps(config))
    monkeypatch.setattr(builder, "DESCRIPTOR_CONFIG", invalid)
    workspace = builder.stage_workspace(tmp_path / "Working", installation)
    with pytest.raises(builder.base.BuildError, match="keepalive/lease"):
        builder.build_profile(workspace, installation, "composite")


@pytest.mark.parametrize("name", ["serial", "composite"])
@pytest.mark.parametrize(
    "drift", ["shared core", "wrong personality", "multiple personalities"]
)
def test_compile_database_proves_staged_selection(tmp_path, installation, name, drift):
    workspace, profile = builder.stage_profile(tmp_path / "Working", installation, name)
    core = workspace / "data" / builder.PLATFORM / "cores/teensy4"
    build = workspace / "build"
    build.mkdir()
    units = [
        core / "usb.c",
        core / "usb_desc.c",
        build / "sketch/src/teensy_usb.cpp",
        build / "sketch/firmware.ino.cpp",
    ]
    flag = "-D" + profile.usb_type
    rows = [
        {"file": str(unit), "arguments": ["cc", flag, "-c", str(unit)]}
        for unit in units
    ]
    database = build / "compile_commands.json"
    database.write_text(json.dumps(rows))
    assert builder.base.staged_compile_definitions(workspace, profile) == {
        unit.name: [flag] for unit in units
    }
    if drift == "shared core":
        shared_unit = str(installation / builder.PLATFORM / "cores/teensy4/usb.c")
        rows[0] = {"file": shared_unit, "arguments": ["cc", flag, "-c", shared_unit]}
        error = "missing a staged USB core"
    else:
        if drift == "wrong personality":
            rows[0]["arguments"].remove(flag)
        rows[0]["arguments"].append(
            "-DUSB_SERIAL" if name == "composite" else "-DUSB_THINGDAQ_COMPOSITE"
        )
        error = "unexpected USB compile definitions"
    database.write_text(json.dumps(rows))
    with pytest.raises(builder.base.BuildError, match=error):
        builder.base.staged_compile_definitions(workspace, profile)


# Teensy size summaries from the v1.3.1 frame-tail composite build: ITCM text
# spilled into a second 32 KiB bank (rejected), then fit in one after repair.
TWO_BANK_COMPOSITE_SUMMARY = """Memory Usage on Teensy 4.0:
  FLASH: code:161956, data:29676, headers:9068   free for files:1830916
   RAM1: variables:458688, code:32840, padding:32696   free for local variables:64
   RAM2: variables:520160  free for malloc/new:4128
"""
ONE_BANK_COMPOSITE_SUMMARY = """Memory Usage on Teensy 4.0:
  FLASH: code:161892, data:29676, headers:9132   free for files:1830916
   RAM1: variables:458688, code:32712, padding:56   free for local variables:32832
   RAM2: variables:520160  free for malloc/new:4128
"""
ONE_BANK_SERIAL_SUMMARY = """Memory Usage on Teensy 4.0:
  FLASH: code:153924, data:28036, headers:8500   free for files:1841156
   RAM1: variables:458528, code:32632, padding:136   free for local variables:32992
   RAM2: variables:520192  free for malloc/new:4096
"""


@pytest.mark.parametrize(
    ("profile", "summary", "banks", "error"),
    [
        ("composite", TWO_BANK_COMPOSITE_SUMMARY, 2, "only 64 bytes for locals"),
        ("composite", ONE_BANK_COMPOSITE_SUMMARY, 1, None),
        ("serial", ONE_BANK_SERIAL_SUMMARY, 1, None),
    ],
    ids=["composite-two-bank", "composite-one-bank", "serial-one-bank"],
)
def test_itcm_bank_spill_is_rejected_by_profile_gate(profile, summary, banks, error):
    memory = builder.base.parse_memory_usage(summary)
    ram1 = memory["ram1"]
    # The summary pads ITCM code to whole 32 KiB banks taken from RAM1.
    assert ram1["code_bytes"] + ram1["padding_bytes"] == banks * 32768
    floor = builder.pinned_profile(profile).minimum_heap_bytes
    assert memory["ram2"]["free_for_heap_bytes"] >= floor
    if error is None:
        builder.base.validate_memory_headroom(memory, minimum_heap_bytes=floor)
    else:
        with pytest.raises(builder.base.BuildError, match=error):
            builder.base.validate_memory_headroom(memory, minimum_heap_bytes=floor)


def test_profile_heap_floors_follow_the_ep0_allocation():
    serial = builder.pinned_profile("serial").minimum_heap_bytes
    composite = builder.pinned_profile("composite").minimum_heap_bytes
    assert serial == builder.base.MINIMUM_RAM2_FREE_FOR_HEAP_BYTES
    assert composite == serial - 128
    memory = builder.base.parse_memory_usage(ONE_BANK_COMPOSITE_SUMMARY)
    memory["ram2"]["free_for_heap_bytes"] = composite
    builder.base.validate_memory_headroom(memory, minimum_heap_bytes=composite)
    with pytest.raises(builder.base.BuildError, match=f"requires at least {serial}"):
        builder.base.validate_memory_headroom(memory, minimum_heap_bytes=serial)


def test_composite_heap_budget_is_scoped():
    memory = {
        "ram1": {"free_for_locals_bytes": 32768},
        "ram2": {"free_for_heap_bytes": 3968},
    }
    with pytest.raises(builder.base.BuildError, match="requires at least 4096"):
        builder.base.validate_memory_headroom(memory)
    builder.base.validate_memory_headroom(memory, minimum_heap_bytes=3968)
    memory["ram2"]["free_for_heap_bytes"] -= 1
    with pytest.raises(builder.base.BuildError, match="requires at least 3968"):
        builder.base.validate_memory_headroom(memory, minimum_heap_bytes=3968)


@pytest.mark.parametrize(
    ("usb_type", "pid", "accepted"),
    [
        ("USB_SERIAL", 0x0483, True),
        ("USB_SERIAL", 0x04F2, False),
        ("USB_THINGDAQ_COMPOSITE", 0x04F2, True),
        ("USB_THINGDAQ_COMPOSITE", 0x0483, False),
    ],
)
def test_adapter_pid_assertion_follows_selected_profile(
    tmp_path, usb_type, pid, accepted
):
    fw = builder.base.SKETCH_DIRECTORY
    (tmp_path / "usb_desc.h").write_text(
        f"#define VENDOR_ID 0x16C0U\n#define PRODUCT_ID {pid}U\n"
    )
    result = subprocess.run(
        [
            "g++",
            "-std=c++17",
            "-fsyntax-only",
            "-DARDUINO_TEENSY40",
            "-D__IMXRT1062__",
            "-DTHINGDAQ_HOST_REGISTER_TEST",
            "-D" + usb_type,
            "-I",
            str(tmp_path),
            "-I",
            str(fw / "tests/fakes/usb"),
            "-I",
            str(fw / "tests/fakes/teensy40"),
            str(fw / "src/teensy_usb.cpp"),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert (result.returncode == 0) == accepted, result.stderr
    if not accepted:
        assert "PID changed" in result.stderr


def test_composite_diagnostic_memory_and_irq_gates(tmp_path):
    base = builder.base
    vendor = "thingdaq::usb::vendor::(anonymous namespace)::"
    symbols = {
        vendor + "progress": (base.DTCM_START, 64, "b"),
        vendor + "run_progress": (base.OCRAM_START, 80, "b"),
        "thingdaq_usb_irq_cycles": (base.DTCM_START + 64, 8, "B"),
        "thingdaq::usb::(anonymous namespace)::vendor_io_cycles": (
            base.DTCM_START + 72,
            8,
            "b",
        ),
        vendor + "rx_td": (base.DTCM_START + 96, 64, "b"),
        vendor + "tx_td": (base.DTCM_START + 160, 64, "b"),
        vendor + "rx_data": (base.OCRAM_START + 96, 1024, "b"),
        vendor + "tx_data": (base.OCRAM_START + 1120, 2048, "b"),
    }
    (tmp_path / "core").mkdir()
    (tmp_path / "sketch/src").mkdir(parents=True)
    (tmp_path / "sketch/src/vendor_bulk.cpp.su").write_text(
        "bulk.cpp:10:5:const BulkProgress& vendor::bulkProgress()\t0\tstatic\n"
    )
    (tmp_path / "sketch/src/vendor_session.cpp.su").write_text(
        "session.cpp:10:5:unsigned vendor::thingdaq_vendor_request(unsigned)\t56\tstatic\n"
    )
    (tmp_path / "sketch/src/teensy_usb.cpp.su").write_text(
        "teensy_usb.cpp:10:5:uint64_t vendor::bulkIoCycles()\t0\tstatic\n"
    )
    core = tmp_path / "core/usb.c.su"
    core.write_text("usb.c:10:6:usb_isr\t40\tstatic\n")
    budget = base.composite_diagnostic_budget(symbols, tmp_path)
    assert budget["diagnostic_irq_estimate_bytes"] == 236
    misplaced = {**symbols, vendor + "rx_td": (base.OCRAM_START, 64, "b")}
    with pytest.raises(base.BuildError, match="rx_td"):
        base.composite_diagnostic_budget(misplaced, tmp_path)
    for report, error in (
        ("usb_isr\t64\tstatic", "budget exceeded"),
        ("usb_isr\t40\tdynamic", "unbounded"),
        ("usb_init\t8\tstatic", "missing"),
    ):
        core.write_text(f"usb.c:10:6:{report}\n")
        with pytest.raises(base.BuildError, match=error):
            base.composite_diagnostic_budget(symbols, tmp_path)


def test_experimental_raw_budgets_and_capacity_gates():
    base = builder.base
    packet = {"total_frames": 200, "total_bytes": 819200}
    resources = base.auxiliary_input_resource_contract()
    bank = {"RING": {"bytes": 32384}}
    raw = {
        "mode_views": {
            "INPUT": {"PRIMARY": bank, "AUXILIARY": bank},
            "DISABLED": {"PRIMARY": {"RING": {"bytes": 64768}}},
        }
    }
    budgets = base.experimental_capture_budgets(packet, raw, resources)
    rows = budgets["layouts"]
    assert len(rows) == 9 and budgets["physical_worst_case_execution_cycles"] is None
    eight = [r for r in rows if r["gpio_hz"] == 8_000_000]
    assert [
        (r["gpio_width_bits"], r["stream_mask"], r["gpio_descriptor_deadline_cycles"])
        for r in eight
    ] == [(8, 2, 302400)]
    fast = next(
        r
        for r in rows
        if (r["gpio_hz"], r["gpio_width_bits"], r["stream_mask"]) == (4_000_000, 16, 3)
    )
    assert fast["gpio_descriptor_deadline_cycles"] == 302400
    assert fast["raw_service_slack_us_after_lookahead"] == 1008
    assert fast["shared_cpu_cycles_per_raw_frame_average"] == 201600
    assert fast["empty_packet_pool_capacity_us"] == 67200
    bank["RING"]["bytes"] = 4 * 2016 * 4 - 1
    with pytest.raises(base.BuildError, match="linked raw ring"):
        base.experimental_capture_budgets(packet, raw, resources)


def test_production_assignment(tmp_path, monkeypatch):
    contract = builder.pinned_profile("composite").descriptor_contract.copy()
    with pytest.raises(builder.base.BuildError, match="HOLD: no production"):
        builder.eligibility(contract, production=True)
    path = tmp_path / "fixture.json"
    monkeypatch.setattr(builder, "ALLOCATION", path)
    contract["identity_scope"] = "production"
    with pytest.raises(builder.base.BuildError, match="HOLD"):
        builder.eligibility(contract, production=True)
    record = {
        "product": "ThingDAQ",
        "scope": "production",
        "issuer": "fixture",
        "reference": "test-only",
        "vid": contract["vid"],
        "pid": contract["pid"],
    }
    path.write_text(json.dumps(record))
    contract["allocation"] = {"path": path.name, "sha256": builder.base.sha256(path)}
    assert builder.eligibility(contract, production=True)["production"]
    contract["pid"] += 1
    with pytest.raises(builder.base.BuildError, match="mismatched"):
        builder.eligibility(contract)
