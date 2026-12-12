"""Frozen identities and ordering for the controlled 1 MS/s baseline."""

import json
from collections import defaultdict
from dataclasses import asdict
from itertools import product

import pytest
from thingdone_daq._generated import protocol_v3_constants as v3
from thingdone_daq.models_v3 import V3Settings

from firmware.tools import composite_usb_benchmark as benchmark


def test_builds_and_settings():
    plan = benchmark.make_plan()
    serial, composite = (plan["matched_builds"][p] for p in ("serial", "composite"))
    assert serial["source_revision"] == composite["source_revision"]
    assert serial["packet_bytes"] == composite["packet_bytes"] == 819200
    reference = plan["reference_only"]
    assert reference["source_revision"] != serial["source_revision"]
    assert len({row["firmware_sha256"] for row in (serial, composite, reference)}) == 3

    cells = plan["cells"].values()
    cases = set()
    for cell in cells:
        settings = V3Settings.from_bytes(bytes.fromhex(cell["v3_settings_hex"]))
        assert settings.gpio_sample_rate_hz == settings.adc_pair_rate_hz == 1000000
        assert settings.source == v3.Source.HARDWARE
        assert settings.checksum_algorithm == v3.ChecksumAlgorithm.ADLER32
        assert settings.cpu_profile == v3.CpuProfile.CPU_600MHZ
        assert cell["fixture_seed"] == {8: 805, 16: 1610}[settings.gpio_width_bits]
        cases.add(
            (
                settings.gpio_width_bits,
                int(settings.stream_mask),
                settings.gpio_policy.name,
                settings.adc_policy.name,
                cell["condition"],
            )
        )
    assert len(cases) == len(cells) == 32
    assert cases == {
        (w, s, g, a, c)
        for w, s, (g, a), c in product(
            (8, 16),
            (2, 3),
            (("RAW", "RAW"), ("RLE_AUTO", "PACK12")),
            (
                "native-serial",
                "native-vendor",
                "browser-vendor-off",
                "browser-vendor-on",
            ),
        )
    }


def test_schedule_pairs_and_excluded_windows():
    plan = benchmark.make_plan()
    conditions = plan["policy"]["conditions"]
    assert conditions["native-serial"]["build"] == "serial"
    assert {conditions[c]["build"] for c in conditions if c != "native-serial"} == {
        "composite"
    }
    assert {c for c in conditions if conditions[c]["display"]} == {"browser-vendor-on"}
    runs = plan["schedule"]
    assert len(runs) == 128
    by_cell, orders = defaultdict(list), defaultdict(list)
    for left, right in zip(runs[::2], runs[1::2], strict=True):
        assert left["pair_id"] == right["pair_id"]
        a, b = (plan["cells"][r["cell"]] for r in (left, right))
        assert a["v3_settings_hex"] == b["v3_settings_hex"]
        pair = (a["condition"], b["condition"])
        assert sorted(pair) in [
            sorted(p) for p in plan["policy"]["comparisons"].values()
        ]
        orders[(a["v3_settings_hex"], frozenset(pair))].append(pair)
        for run in (left, right):
            assert run["excluded_warmup_seconds"] == 5
            by_cell[run["cell"]].append(
                (run["phase"], run["repetition"], run["window_seconds"])
            )
    assert set(by_cell) == set(plan["cells"])
    assert all(
        windows == [("screen", 0, 30), *(("measured", n, 60) for n in (1, 2, 3))]
        for windows in by_cell.values()
    )
    for order in orders.values():
        assert order == [order[0], order[0][::-1]] * 2


def test_rejects_changed_freeze_before_planning(tmp_path):
    path = tmp_path / "changed.json"
    path.write_text("{}")
    with pytest.raises(ValueError, match="differs from frozen"):
        benchmark.pinned_input({"path": path, "sha256": "0" * 64})


def test_verify_retained_builds_rejects_swapped_image_and_unsupported_settings(
    tmp_path,
):
    plan = benchmark.make_plan()
    configurations = [
        V3Settings.from_bytes(bytes.fromhex(c["v3_settings_hex"]))
        for c in plan["cells"].values()
    ]
    profiles = {**plan["matched_builds"], "release-reference": plan["reference_only"]}
    for name, row in profiles.items():
        directory = tmp_path / name
        directory.mkdir()
        manifest = directory / "build-manifest.json"
        manifest.write_text(
            json.dumps(
                {
                    "public_protocol": {
                        "configurations": [asdict(s) for s in configurations]
                    }
                }
            )
        )
        artifact = directory / "firmware.ino.hex"
        artifact.write_text(name)
        row["manifest_sha256"] = benchmark.evidence.sha256_file(manifest)
        row["firmware_sha256"] = benchmark.evidence.sha256_file(artifact)
    benchmark.verify_retained_builds(plan, tmp_path)
    artifact = tmp_path / "release-reference/firmware.ino.hex"
    manifest = artifact.with_name("build-manifest.json")
    artifact.write_text("composite")
    with pytest.raises(ValueError, match="frozen SHA-256 mismatch"):
        benchmark.verify_retained_builds(plan, tmp_path)
    artifact.write_text("release-reference")
    manifest.write_text('{"public_protocol":{"configurations":[]}}')
    plan["reference_only"]["manifest_sha256"] = benchmark.evidence.sha256_file(manifest)
    with pytest.raises(ValueError, match="planned settings absent"):
        benchmark.verify_retained_builds(plan, tmp_path)
