"""Guard the qualification freeze independently of access to the bench or build cache."""

import json
from pathlib import Path

import pytest

from firmware.tools import composite_usb_candidate as candidate
from firmware.tools.experiment_evidence import load_json_object, sha256_file


def test_images_match_admission_checkpoint():
    frozen = load_json_object(candidate.CANDIDATE)
    builds, build_ref = candidate.historical_result("rate-local-validation")
    assert build_ref in frozen["evidence_inputs"]
    assert frozen["source_revision"] == builds["source_revision"]
    assert frozen["physical_windows_at_freeze"] == 0
    for role, rates in (
        ("acquisition_image", [2_000_000, 4_000_000]),
        ("serial_control_image", []),
    ):
        name = frozen["control"][role]
        image = frozen["firmware"][name]
        indexed = builds["builds"][name]
        assert image["manifest_sha256"] == indexed["manifest_sha256"]
        assert image["build_id"] == indexed["build_id"]
        (hex_file,) = (a for a in image["artifacts"] if a["path"] == "firmware.ino.hex")
        assert hex_file["sha256"] == indexed["hex_sha256"]
        assert (
            image["default_gpio_hz"]
            == frozen["control"]["gpio_default_hz"]
            == 1_000_000
        )
        assert image["opt_in_gpio_hz"] == indexed["opt_in_gpio_hz"] == rates
    # Current builders include EP0 fixes made after this qualification freeze.
    firmware, _ = candidate.historical_result("firmware")
    profiles = firmware["profiles"]
    rollback = frozen["firmware"][frozen["serial_rollback_image"]]
    assert rollback["patch_sha256"] == {}
    assert rollback["staged_core_sha256"] == profiles["serial"]["platform_sha256"]
    rates = frozen["firmware"][frozen["control"]["acquisition_image"]]
    assert rates["patch_sha256"] == firmware["patch_sha256"]
    assert rates["staged_core_sha256"] == profiles["composite"]["platform_sha256"]


def test_qualification_plan_preserves_required_controls():
    frozen = load_json_object(candidate.CANDIDATE)
    ref = frozen["qualification_plan"]
    assert candidate.ROOT / ref["path"] == candidate.PLAN
    assert ref["sha256"] == sha256_file(candidate.PLAN)
    plan = load_json_object(candidate.PLAN)
    matrix = plan["required_physical_acquisition_matrix"]
    assert matrix["platform"] == ["Windows", "Linux"]
    assert matrix["host_path"] == ["native-vendor", "browser-foreground"]
    assert matrix["gpio_width_bits"] == [8, 16]
    assert matrix["streams"] == ["digital-only", "combined"]
    assert matrix["workloads"]["high-transition"]["gpio_policy"] == "RAW"
    assert matrix["workloads"]["static"]["gpio_policy"] == "RLE_AUTO"
    tuning = load_json_object(candidate.ROOT / "experiments/composite-usb-tuning.json")
    for name in ("cadence_tolerance_ppm", "max_stop_seconds"):
        assert matrix[name] == tuning["buffer_tuning"][name]
    endurance = plan["endurance"]
    assert endurance["control_gpio_hz"] == matrix["control_gpio_hz"] == 1_000_000
    assert (
        endurance["separate_runs"] == 3 and endurance["measured_seconds_per_run"] == 600
    )
    assert endurance["excluded_warmup_seconds"] == 5
    assert endurance["phase07_admitted_higher_rate_cells"] == []
    assert "serial-rollback" in plan["required_physical"]
    assert "full-composite-cdc-acquisition" in plan["optional_observations"]


def test_refuse_replaced_build_manifest(tmp_path):
    builds, _ = candidate.historical_result("rate-local-validation")
    index = builds["builds"]["rates"]
    relative = Path("build-manifest.json")
    (tmp_path / relative).write_text("{}")
    with pytest.raises(ValueError, match="manifest SHA-256 mismatch"):
        candidate.freeze_build(tmp_path, relative, index, builds["source_revision"], {})


def test_linker_map_compares_everything_except_workspace_prefix(tmp_path):
    def make_map(label, address):
        output = tmp_path / label / "artifacts"
        output.mkdir(parents=True)
        manifest = output / "build-manifest.json"
        manifest.write_text(
            json.dumps(
                {"command": ["compile", "--build-path", str(output.parent / "build")]}
            )
        )
        (output / "firmware.ino.map").write_text(
            f"{address} {output.parent}/build/core/core.a\n"
        )
        return candidate.normalized_linker_map(manifest)

    frozen = make_map("frozen", "0x42")
    assert frozen == make_map("fresh", "0x42")
    assert frozen != make_map("moved-symbol", "0x43")


@pytest.mark.parametrize("difference", ["stage", "source_date_epoch", "artifacts"])
def test_rebuild_rejects_reused_stage_or_changed_identity(
    tmp_path, monkeypatch, difference
):
    frozen = load_json_object(candidate.CANDIDATE)
    image = frozen["firmware"]["rates"]
    for name in ("old", "new"):
        path = tmp_path / name
        path.mkdir()
        stage = "old" if difference == "stage" else name
        (path / "manifest.json").write_text(
            json.dumps(
                {
                    "command": [
                        "compile",
                        "--build-path",
                        str(tmp_path / stage / "build"),
                    ]
                }
            )
        )
    image["manifest_relative_to_working"] = "old/manifest.json"
    observed = dict(image)
    if difference == "source_date_epoch":
        observed[difference] += 1
    elif difference == "artifacts":
        observed[difference] = [dict(a, sha256="f" * 64) for a in image[difference]]
    monkeypatch.setattr(candidate, "inspect_build", lambda *_: observed)
    match = "independent staged build" if difference == "stage" else difference
    with pytest.raises(ValueError, match=match):
        candidate.verify_rebuild(
            tmp_path, "rates", tmp_path / "new/manifest.json", frozen
        )
