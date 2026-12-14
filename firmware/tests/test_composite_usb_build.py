"""Check that the private Arduino platform is the only target of a core patch."""

import json
import subprocess
import sys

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
    (core / "usb.c").touch()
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


def test_serial_profile_uses_pristine_core(tmp_path, installation):
    workspace = builder.stage_workspace(
        tmp_path / "Working", installation, profile="serial"
    )
    assert (
        builder.platform_hash(workspace / "data" / builder.PLATFORM)
        == builder.UPSTREAM_SHA256
    )


@pytest.mark.parametrize("name", ["serial", "composite"])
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
    if name == "composite":
        args.extend(["--profile", name])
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
    assert profile.platform["patches"] == (builder.PATCH_HASHES if composite else {})
    platform = workspace / "data" / builder.PLATFORM
    expected_hash = builder.PATCHED_SHA256 if composite else builder.UPSTREAM_SHA256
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


@pytest.mark.parametrize(
    "drift", ["shared core", "wrong personality", "multiple personalities"]
)
def test_compile_database_proves_staged_selection(tmp_path, installation, drift):
    workspace = builder.stage_workspace(tmp_path / "Working", installation)
    profile = builder.build_profile(workspace, installation, "composite")
    core = workspace / "data" / builder.PLATFORM / "cores/teensy4"
    build = workspace / "build"
    build.mkdir()
    units = [
        core / "usb.c",
        core / "usb_desc.c",
        build / "sketch/src/teensy_usb.cpp",
        build / "sketch/firmware.ino.cpp",
    ]
    flag = "-DUSB_THINGDAQ_COMPOSITE"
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
        rows[0]["arguments"].append("-DUSB_SERIAL")
        error = "unexpected USB compile definitions"
    database.write_text(json.dumps(rows))
    with pytest.raises(builder.base.BuildError, match=error):
        builder.base.staged_compile_definitions(workspace, profile)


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
