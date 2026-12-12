"""Offline composite USB fixtures."""

import pytest


@pytest.fixture
def offline_candidate(tmp_path, monkeypatch):
    """Bind synthetic jobs to this checkout without modifying the archived candidate."""
    from firmware.tools import collect_composite_benchmark as collector
    from firmware.tools import composite_usb_qualification as q

    candidate = q.evidence.load_json_object(q.CANDIDATE)
    sdk = q.ROOT / "daq_api/src/thingdone_daq"
    candidate["sdk"]["source_sha256"] = collector.source_fingerprint(
        list(sdk.rglob("*.py")), root=sdk
    )
    candidate["browser"]["source_sha256"] = collector.serve.provenance()[
        "source_sha256"
    ]
    path = tmp_path / q.CANDIDATE.name
    collector.write_json(path, candidate)
    monkeypatch.setattr(q, "CANDIDATE", path)
    monkeypatch.setattr(collector, "CANDIDATE", path)
    return path
