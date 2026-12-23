"""Candidate identity must survive an independent disk read."""

import json

import pytest

from firmware.tools.release140_freeze import base, selected_image, verify


@pytest.mark.parametrize("name", ["image.hex", "sdk.zip", "runner.py"])
def test_mutation(tmp_path, name):
    file = tmp_path / name
    file.write_bytes(b"tested")
    seal = tmp_path / "freeze.json"
    seal.write_text(
        json.dumps(
            {
                "revision": "a",
                "production": "HOLD",
                "files": {str(file): base.sha256(file)},
            }
        )
    )
    digest = base.sha256(seal)
    with pytest.raises(base.BuildError, match="unexpected freeze"):
        verify(seal, digest, "b")
    file.write_bytes(b"changed")
    with pytest.raises(base.BuildError, match="changed input"):
        verify(seal, digest, "a")


@pytest.mark.parametrize(
    "field", ["static_bank", "research_flags", "flexio4_mask", "capacity_source"]
)
def test_excludes_research_and_stale_identity(field):
    from firmware.tools.build_composite_usb import pinned_profile

    policy = base.public_build_policy()
    image = {
        "source": {
            "git_commit": "a",
            "firmware_inputs_clean": True,
            "source_id": "old",
        },
        "usb_profile": dict(name="serial", **{field: 1}),
        "public_protocol": policy,
        "target": {"carrier": "auto", "fqbn": pinned_profile("serial").fqbn},
    }
    with pytest.raises(base.BuildError, match="excluded"):
        selected_image(image, "serial", "a")
    del image["usb_profile"][field]
    image["usb_profile"]["platform"] = pinned_profile("serial").platform
    with pytest.raises(base.BuildError, match="mixed"):
        selected_image(image, "serial", "b")
    with pytest.raises(base.BuildError, match="current firmware inputs"):
        selected_image(image, "serial", "a")
