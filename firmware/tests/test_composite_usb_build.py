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


def test_rejects_working_inside_shared_installation(installation):
    with pytest.raises(builder.base.BuildError, match="outside the installed"):
        builder.stage_workspace(installation / "Working", installation)
    assert not (installation / "Working").exists()
