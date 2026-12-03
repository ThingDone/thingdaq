"""Consistency checks for the published Phase 08 checkpoint without the rig archive."""

from collections import Counter

import pytest

from firmware.tools import report_composite_qualification as publication


def test_published_envelope_matches_grade_and_candidate():
    results = publication.RESULTS
    envelope = publication.read(
        results / "composite-usb-qualification-rate-envelope.json"
    )
    report = publication.read(
        publication.q.artifact(results, envelope["qualification"])
    )
    publication.check_refs(publication.q.ROOT, report["evidence"])
    prior = publication.read(
        publication.q.artifact(publication.q.ROOT, envelope["phase07_envelope"])
    )
    candidate = publication.read(publication.q.CANDIDATE)
    plan = publication.q.pinned_input(candidate["qualification_plan"])
    local = set(plan["required_local"])
    assert set(report["cells"]) == local | set(plan["required_physical"]) | set(
        publication.q.required_matrix(plan)
    )
    assert Counter(v["status"] for v in report["cells"].values()) == Counter(
        report["required_gate_counts"]
    )
    assert all(
        v["status"] == ("passed" if k in local else "unverified")
        for k, v in report["cells"].items()
    )
    assert (
        envelope["candidate_sha256"]
        == report["candidate_sha256"]
        == publication.sha(publication.q.CANDIDATE)
    )
    assert envelope["promotion_eligible"] is report["promotion_eligible"] is False
    assert (
        envelope["recommendation"]
        == report["recommendation"]
        == "keep Serial as default"
    )
    assert envelope["control"] == prior["control"] == candidate["control"]
    assert (
        envelope["opt_in_gpio_hz"] == candidate["firmware"]["rates"]["opt_in_gpio_hz"]
    )
    assert (
        envelope["verified_capture_rates_hz"]
        == report["verified_capture_rates_hz"]
        == []
    )
    assert len(envelope["acquisition"]) == 4
    for row in envelope["acquisition"]:
        assert row["sustained_runs"] == row["measured_seconds"] == 0
        assert all(
            row[k] is None
            for k in (
                "max_verified_lossless_gpio_hz",
                "useful_payload_MB_s",
                "wire_MB_s",
                "cadence_error_ppm",
            )
        )
    assert all(
        delta is None for delta in envelope["matched_vendor_minus_serial"].values()
    )


def test_publication_rejects_tampered_nested_receipt(tmp_path):
    transcript = tmp_path / "loader.log"
    transcript.write_text("loader timed out")
    receipts = {
        "rig": [
            {"log": {"path": transcript.name, "sha256": publication.sha(transcript)}}
        ]
    }
    publication.check_refs(tmp_path, receipts)
    transcript.write_text("programming complete")
    with pytest.raises(ValueError, match="artifact hash mismatch"):
        publication.check_refs(tmp_path, receipts)
