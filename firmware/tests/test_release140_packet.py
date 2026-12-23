"""Packet fixtures replace hardware and compiler boundaries with local records."""

import json
import subprocess

import pytest

from tools import release140_packet as packet

REV = "a" * 40
SECRET = "/home/private/serial=1234"


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(packet.encode(data))
    return path


@pytest.mark.parametrize(
    "tip,changed",
    [
        ("origin/main", "usb1/__init__.py"),
        ("HEAD", "firmware/soak/validator.py"),
        ("HEAD", "firmware/tests/test_frozen.py"),
    ],
)
def test_packet_checks_worker_and_frozen_tests(tmp_path, monkeypatch, tip, changed):
    path = save(
        tmp_path / "freeze.json",
        {
            "revision": REV,
            "production": "HOLD",
            "files": {"firmware/tests/test_frozen.py": "hash"},
        },
    )
    worker = {"usb1/__init__.py": b"binding", "firmware/soak/validator.py": b"worker"}
    monkeypatch.setattr(packet.freeze, "verify", lambda *a: None)
    monkeypatch.setattr(packet.admission.native, "bundle_files", lambda root: worker)

    def git(command, *args):
        if command == "merge-base":
            return REV
        if command == "diff" and tip in args:
            assert changed in args
            return changed
        return ""

    monkeypatch.setattr(packet, "git", git)
    with pytest.raises(ValueError, match=f"measured inputs changed on {tip}") as error:
        packet.inputs(path, packet.sha(path), REV)
    assert REV in str(error.value) and changed in str(error.value)


def campaign(w, monkeypatch, bare=False):
    monkeypatch.setattr(packet, "ROOT", w)
    save(
        w / "controls/results.json",
        {
            "baseline": "PASS",
            "transitions": "PASS",
            "physical_jobs": 8,
            "verified_restorations": 8,
        },
    )
    save(
        w / "trials/selection.json",
        {"best_repeatable_hz": {"gpio8_raw": 8000000, "gpio8_rle": None}},
    )
    sources = {n: save(w / n, n) for n in packet.SDK}
    ids = {}
    manifests = {}
    for kind, suffix in packet.SUFFIX.items():
        if kind == "bare" and not bare:
            continue
        name = f"firmware{suffix}.ino.hex"
        sources[name] = save(w / name, kind)
        ids[kind] = {
            "build_id": "thingdaq-" + packet.sha(sources[name])[:16],
            "hex_sha256": packet.sha(sources[name]),
            "serial": SECRET,
        }
        manifests[kind] = str(save(w / kind, {"usb_profile": {"flexio4_mask": 1}}))
    rollback = {"hex_sha256": "old"}
    monkeypatch.setattr(packet.admission, "image", lambda *a: ({}, rollback))
    f = {
        "identity": {"production": True},
        "production": "GO",
        "revision": REV,
        "internal": False,
        "pending": [],
        "assignment": {
            "exclusive": True,
            "authorized": True,
            "restore": True,
            "flash": True,
            "hardware_serial": "1",
            "original_serial": rollback,
            "serial_manifest": SECRET,
        },
        "images": ids,
        "manifests": manifests,
        "files": {n: packet.sha(p) for n, p in sources.items()},
        "worker": str(save(w / "worker", 1)),
    }
    specs = packet.schedule(w / "freeze/id/campaign", f)
    f["case_plan"] = str(save(w / "selected", specs))
    cases = []
    for i, spec in enumerate(specs):
        kind = {"serial": "serial", "usb": "composite", "flexio4": "bare"}[
            spec["profile"]
        ]
        directory = w / spec["evidence"]
        binding = {
            "board": packet.digest(b"1"),
            "build": ids[kind],
            "recovery": rollback,
            "bundle": "worker",
        }
        save(
            directory / "attempt.json",
            {
                "binding": binding,
                "spec": spec,
                "attempt": str(i),
                "simulated": False,
                "revision": REV,
            },
        )
        data = {
            "job_id": str(i),
            "verdict": "PASS",
            "restoration": "PASS",
            "rankable": True,
        }
        save(directory / "job/summary.json", data)
        cases.append(
            dict(
                slot=spec["slot"],
                attempt=str(i),
                evidence_sha256=packet.fingerprint(data),
                **data,
            )
        )
    q = {
        "candidate_id": "id",
        "revision": REV,
        "production": True,
        "freeze_sha256": "seal",
        "worker_sha256": packet.sha(w / "worker"),
        "plan_sha256": packet.sha(w / "selected"),
        "physical_attempts": len(specs),
        "physical_passes": len(specs),
        "measured_seconds": 1,
        "exclusions": ["disabled adaptive RLE"],
        "rollback_reference": rollback,
        "cases": cases,
        "verdict": "GO",
    }
    monkeypatch.setattr(packet, "inputs", lambda *a: (f, "worker", sources))
    monkeypatch.setattr(packet, "images", lambda *a: ids)
    monkeypatch.setattr(packet.report, "physical", lambda meta, data, *a: data)
    return f, q


def run(w, q):
    path = save(w / "final/id/qualification.json", q)
    return packet.evaluate(w, "id", REV, "seal", packet.sha(path))


@pytest.mark.parametrize("bare", [False, True])
def test_packet(tmp_path, monkeypatch, bare):
    _, q = campaign(tmp_path, monkeypatch, bare)
    v, s = run(tmp_path, q)
    assert v["verdict"] == "GO", v
    out = tmp_path / "output"
    packet.write(out, v, s)
    assets = out / "assets"
    expected = packet.render(v, s)
    assert len(expected) == (12 if bare else 10)
    assert SECRET.encode() not in b"".join(expected.values())
    assert ("firmware-composite-bare.ino.hex" in expected) == bare
    packet.verify(assets, expected)
    subprocess.run(["sha256sum", "-c", "SHA256SUMS"], cwd=assets, check=True)
    with pytest.raises(FileExistsError):
        packet.write(out, v, s)
    (assets / "release-validation.json").write_text(SECRET)
    with pytest.raises(ValueError, match="checksum"):
        packet.verify(assets, expected)


@pytest.mark.parametrize(
    "fault",
    [
        "allocation",
        "recovery",
        "reuse",
        "missing",
        "source",
        "simulation",
        "failed rate",
        "image",
        "sdk",
        "leak",
        "bare",
    ],
)
def test_hold(tmp_path, monkeypatch, fault):
    f, q = campaign(tmp_path, monkeypatch, fault == "bare")
    row = q["cases"][0]
    if fault == "allocation":
        f["identity"]["production"] = False
    elif fault == "recovery":
        row["restoration"] = None
    elif fault == "reuse":
        monkeypatch.setattr(packet, "regrade", lambda *a: "same")
    elif fault == "missing":
        q["cases"].pop()
    elif fault == "source":
        q["revision"] = "old"
    elif fault == "simulation":
        path = tmp_path / "freeze/id/campaign/jobs" / row["slot"] / "attempt.json"
        save(path, dict(packet.read(path), simulated=True))
    elif fault in ("failed rate", "bare"):
        profile = "flexio4" if fault == "bare" else "usb"
        i = next(
            i
            for i, j in enumerate(json.loads((tmp_path / "selected").read_text()))
            if j["profile"] == profile and j["experiment"] in ("rle", "flexio4")
        )
        q["cases"][i]["verdict"] = "FAIL"
    elif fault == "leak":
        f["images"]["serial"]["build_id"] = SECRET
    v, s = run(tmp_path, q)
    if fault in ("image", "sdk"):
        s["sdk.zip" if fault == "sdk" else "firmware.ino.hex"].write_bytes(b"altered")
    out = tmp_path / "out"
    packet.write(out, v, s)
    assert v["verdict"] == "HOLD" and v["earliest_phase"]
    assert list(out.iterdir()) == [out / "verdict.json"]


@pytest.mark.parametrize("version,protocol", [([1, 3, 1], 3), ([1, 4, 0], 2)])
def test_version_pair(tmp_path, monkeypatch, version, protocol):
    path = save(tmp_path / "manifest", {})
    identity = {"git_commit": REV}
    manifest = {
        "usb_profile": {},
        "public_protocol": {"firmware_version": version, "protocol_version": protocol},
    }
    monkeypatch.setattr(packet.admission, "image", lambda *a: (manifest, identity))
    kinds = ["serial", "composite"]
    f = {
        "revision": REV,
        "files": {str(path): packet.sha(path)},
        "manifests": dict.fromkeys(kinds, str(path)),
        "images": dict.fromkeys(kinds, identity),
    }
    with pytest.raises(ValueError, match="incompatible"):
        packet.images(f, {})


def test_falsely_advertised_page():
    with pytest.raises(ValueError, match="unapproved"):
        packet.check_profiles({"serial": ["12MS/s"]})
