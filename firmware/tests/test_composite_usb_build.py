"""Check that the private Arduino platform is the only target of a core patch."""

import json
import subprocess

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
    boards = platform / "boards.txt"
    properties = platform / "platform.txt"
    boards.touch()
    properties.touch()
    pin = builder.base.source_fingerprint([boards, properties, header], root=platform)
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
    monkeypatch.setattr(builder, "PATCHES", patches)
    monkeypatch.setattr(
        builder,
        "PATCH_HASHES",
        {"usb.patch": builder.base.sha256(patches / "usb.patch")},
    )
    header.write_text("#define EXAMPLE 2\n")
    monkeypatch.setattr(builder, "PATCHED_SHA256", builder.platform_hash(platform))
    header.write_text("#define EXAMPLE 1\n")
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
