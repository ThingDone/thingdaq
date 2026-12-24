"""USB release scope is separate from the allocation in the build manifest."""

import json
from collections import Counter
from dataclasses import replace
from pathlib import Path

import pytest

from firmware.tests.test_composite_usb_descriptors import (
    core_build,  # noqa: F401 - pinned ARM fixtures
    descriptor_objects,  # noqa: F401
    linked_core,  # noqa: F401
)
from firmware.tests.test_release140_packet import (
    REV,
    bind_summary,
    campaign,
    run,
    save,
    support,
)
from firmware.tools import build_composite_usb as usb
from firmware.tools import build_firmware as base
from firmware.tools import dump_usb_descriptors as dump
from firmware.tools import release140_freeze as freeze
from tools import release140_packet as packet

POLICY = "experiments/release-1.4.0-usb-policy.json"
POLICY_SHA256 = "e739709466dba50b101fcae7faf73cb2d0952d7b7b027dd8a3b3be5a403380f2"


def temporary():
    return {
        "scope": "temporary-composite",
        "version": "1.4.0",
        "policy_sha256": POLICY_SHA256,
        "production": False,
        "serial": {"vid": 0x16C0, "pid": 0x0483},
        "composite": {"vid": 0x16C0, "pid": 0x04F2},
    }


def test_temporary_policy_cannot_replace_allocation(monkeypatch):
    policy = base.REPOSITORY_ROOT / POLICY
    assert packet.sha(policy) == POLICY_SHA256
    monkeypatch.setattr(usb, "ALLOCATION", policy)
    contract = usb.pinned_profile("composite").descriptor_contract
    assert usb.eligibility(contract)["production"] is False
    with pytest.raises(base.BuildError, match="no production"):
        usb.eligibility(contract, production=True)
    # Even a matching filename and digest do not constitute issuer evidence.
    contract.update(
        identity_scope="production",
        allocation={"path": policy.name, "sha256": POLICY_SHA256},
    )
    with pytest.raises(base.BuildError, match="allocation"):
        usb.eligibility(contract, production=True)


@pytest.fixture(scope="module")
def serial_descriptors(core_build, descriptor_objects):  # noqa: F811
    objdump = core_build[-1].with_name("arm-none-eabi-objdump")
    return dump.inspect(descriptor_objects["serial"], objdump)


def seal_image(f, kind, manifest):
    path = save(Path(f["manifests"][kind]), manifest)
    f["files"][str(path)] = packet.sha(path)
    f["images"][kind] = packet.admission.image(path, kind)[1]


@pytest.fixture
def stock_pair(tmp_path, monkeypatch, serial_descriptors, linked_core):  # noqa: F811
    """Use real source IDs, linked core maps and HEX admission. Stub only budgets."""
    monkeypatch.setattr(packet.budget, "inspect", lambda root, kind: None)
    f = {
        "revision": REV,
        "internal": True,
        "production": "HOLD",
        "qualification_scope": packet.DELIVERY,
        "files": {},
        "images": {},
        "manifests": {},
    }
    for kind, linked in (
        ("serial", serial_descriptors),
        ("composite", linked_core[1]()),
    ):
        profile = usb.pinned_profile(kind)
        info = {
            "name": kind,
            "platform": profile.platform,
            "descriptor_contract": profile.descriptor_contract,
            "linked_descriptors": linked,
        }
        if kind == "composite":
            profile = replace(
                profile, experimental_rates=True, buffer_profile="frame-tail"
            )
            f["identity"] = usb.verify_identity(profile.descriptor_contract, linked)
            info.update(
                buffer_profile="frame-tail",
                buffer_settings=base.BUFFER_PROFILES["frame-tail"],
                experimental_rate_pages=base.enabled_rate_pages(False),
                eligibility=f["identity"],
            )
        inputs = (*base.SOURCE_INPUTS, *profile.extra_inputs)
        build = base.build_identity(
            {"SOURCE_DATE_EPOCH": "0"},
            inputs=inputs,
            platform_hash=base.profile_fingerprint(profile),
        )
        directory = tmp_path / kind / "teensy-core-test/artifacts"
        image = save(directory / "firmware.ino.hex", kind)
        f["files"][str(image)] = packet.sha(image)
        f["manifests"][kind] = str(directory / base.MANIFEST_NAME)
        seal_image(
            f,
            kind,
            {
                "target": {"carrier": "auto", "fqbn": profile.fqbn},
                "source": {
                    "git_commit": REV,
                    "firmware_inputs_clean": True,
                    "source_id": build.source_id,
                    "build_id": build.build_id,
                    "inputs": [
                        str(p.relative_to(base.REPOSITORY_ROOT))
                        for p in base.collect_source_files(inputs)
                    ],
                },
                "public_protocol": base.public_build_policy(),
                "usb_profile": info,
                "artifacts": [
                    {
                        "path": image.name,
                        "size_bytes": image.stat().st_size,
                        "sha256": packet.sha(image),
                    }
                ],
            },
        )
    return f


def test_internal_pair_stays_unallocated(tmp_path, stock_pair):
    f = stock_pair
    path = save(tmp_path / "freeze.json", f)
    assert freeze.verify(path, packet.sha(path), REV) == f
    assert packet.images(f, {}) == f["images"]
    assert f["identity"]["production"] is False
    m = packet.read(Path(f["manifests"]["composite"]))
    with pytest.raises(base.BuildError, match="no production"):
        usb.require_production(m, m["usb_profile"]["linked_descriptors"])
    f["identity"] = {"production": True}
    with pytest.raises(ValueError, match="inconsistent allocation"):
        packet.images(f, {})


@pytest.fixture
def policy_copy(tmp_path):
    path = tmp_path / POLICY
    path.parent.mkdir()
    path.write_bytes((base.REPOSITORY_ROOT / POLICY).read_bytes())
    return path


def test_changed_policy_bytes_in_sealed_inputs(tmp_path, stock_pair, policy_copy):
    stock_pair["files"][str(policy_copy)] = POLICY_SHA256
    seal = save(tmp_path / "freeze.json", stock_pair)
    digest = packet.sha(seal)
    assert freeze.verify(seal, digest, REV) == stock_pair
    with policy_copy.open("ab") as stream:
        stream.write(b" ")
    with pytest.raises(base.BuildError, match="changed input"):
        freeze.verify(seal, digest, REV)


def test_independent_freeze_seal(tmp_path, stock_pair):
    path = save(tmp_path / "freeze.json", stock_pair)
    seal = packet.sha(path)
    stock_pair.update(internal=False, production="TEMPORARY", usb_release=temporary())
    save(path, stock_pair)
    with pytest.raises(base.BuildError, match="freeze digest"):
        freeze.verify(path, seal, REV)
    with pytest.raises(ValueError, match="freeze seal"):
        packet.inputs(path, seal, REV)


@pytest.fixture
def candidate(stock_pair):
    stock_pair.update(
        internal=False, production="TEMPORARY", pending=[], usb_release=temporary()
    )
    stock_pair["files"][POLICY] = POLICY_SHA256
    return stock_pair


def test_fresh_temporary_freeze(tmp_path, candidate):
    path = save(tmp_path / "freeze.json", candidate)
    verified = freeze.verify(path, packet.sha(path), REV)
    assert verified == candidate
    assert verified["identity"]["production"] is False
    assert packet.images(verified, {}) == candidate["images"]


def test_pinned_policy_is_checked_on_disk(tmp_path, policy_copy, monkeypatch):
    monkeypatch.setattr(base, "REPOSITORY_ROOT", tmp_path)
    assert freeze.temporary_usb_release() == temporary()
    with policy_copy.open("ab") as stream:
        stream.write(b" ")
    with pytest.raises(base.BuildError, match="changed USB policy"):
        freeze.temporary_usb_release()


def test_unallocated_images_cannot_claim_go(candidate):
    del candidate["usb_release"]
    candidate["production"] = "GO"
    with pytest.raises(base.BuildError, match="no production"):
        packet.images(candidate, {})


@pytest.mark.parametrize("field", ["vid", "pid", "serial_source", "bos"])
def test_temporary_requires_stock_serial(tmp_path, candidate, field):
    manifest = packet.read(Path(candidate["manifests"]["serial"]))
    linked = manifest["usb_profile"]["linked_descriptors"]
    if field == "serial_source":
        linked["strings"][field] = "fixed"
    elif field == "bos":
        linked[field] = {}
    else:
        linked["device"][field] += 1
    seal_image(candidate, "serial", manifest)
    path = save(tmp_path / "freeze.json", candidate)
    with pytest.raises((base.BuildError, ValueError), match="Serial|linked"):
        packet.images(candidate, {})
    with pytest.raises(base.BuildError, match="Serial|linked"):
        freeze.verify(path, packet.sha(path), REV)


@pytest.mark.parametrize(
    "fault", ["internal", "scope", "unsealed", "policy", "bare", "numeric"]
)
def test_temporary_candidate_cannot_authorize_itself(tmp_path, candidate, fault):
    if fault == "internal":
        candidate["internal"] = True
    elif fault == "scope":
        del candidate["usb_release"]["scope"]
    elif fault == "unsealed":
        del candidate["files"][POLICY]
    elif fault == "bare":
        candidate["manifests"]["bare"] = candidate["manifests"]["composite"]
        candidate["images"]["bare"] = candidate["images"]["composite"]
    elif fault == "numeric":
        candidate["usb_release"]["production"] = 0
    else:
        candidate["usb_release"]["policy_sha256"] = "0" * 64
    path = save(tmp_path / "freeze.json", candidate)
    with pytest.raises(base.BuildError):
        freeze.verify(path, packet.sha(path), REV)
    with pytest.raises((base.BuildError, ValueError)):
        packet.images(candidate, {})


@pytest.mark.parametrize(
    "fault",
    [
        "version",
        "vid",
        "pid",
        "full_speed",
        "high_speed",
        "serial_source",
        "landing_url",
        "winusb",
    ],
)
def test_temporary_rejects_resealed_composite(tmp_path, candidate, fault):
    m = packet.read(Path(candidate["manifests"]["composite"]))
    linked = m["usb_profile"]["linked_descriptors"]
    if fault == "version":
        m["public_protocol"]["firmware_version"] = [1, 3, 1]
    elif fault in ("vid", "pid"):
        linked["device"][fault] += 1
    elif fault == "serial_source":
        linked["strings"][fault] = "fixed"
    elif fault == "landing_url":
        linked[fault] = "https://example.org/"
    elif fault == "winusb":
        linked["ms_os_20"]["configuration"]["function"]["first_interface"] = 1
    else:
        vendor = linked[fault]["interfaces"][2]
        assert vendor["number"] == 2
        assert [e["address"] for e in vendor["endpoints"]] == [0x05, 0x85]
        endpoint = vendor["endpoints"][0 if fault == "full_speed" else 1]
        assert endpoint["max_packet_bytes"] == (64 if fault == "full_speed" else 512)
        endpoint["max_packet_bytes"] ^= 1
    seal_image(candidate, "composite", m)
    with pytest.raises(base.BuildError, match="mixed revision|linked"):
        freeze.selected_image(m, "composite", REV)
    with pytest.raises((ValueError, base.BuildError), match="incompatible|linked"):
        packet.images(candidate, {})
    path = save(tmp_path / "freeze.json", candidate)
    with pytest.raises(base.BuildError):
        freeze.verify(path, packet.sha(path), REV)


@pytest.fixture
def delivery(tmp_path, monkeypatch, policy_copy):
    f, q = campaign(tmp_path, monkeypatch, scope=packet.DELIVERY, trials=())
    f.update(
        identity=usb.eligibility(usb.pinned_profile("composite").descriptor_contract),
        production="TEMPORARY",
        usb_release=temporary(),
    )
    f["files"][POLICY] = packet.sha(policy_copy)
    q.update(production=False, usb_release=temporary())
    return f, q


@pytest.mark.parametrize("record", ["freeze", "qualification"])
@pytest.mark.parametrize(
    "fault", ["absent", "scope", "version", "policy_sha256", "production", "vid", "pid"]
)
def test_temporary_needs_matching_explicit_scope(tmp_path, delivery, record, fault):
    f, q = delivery
    target = f if record == "freeze" else q
    if fault == "absent":
        del target["usb_release"]
    elif fault == "scope":
        del target["usb_release"]["scope"]
    elif fault == "version":
        target["usb_release"]["version"] = "1.4.1"
    elif fault in ("vid", "pid"):
        target["usb_release"]["composite"][fault] += 1
    elif fault == "policy_sha256":
        target["usb_release"]["policy_sha256"] = "0" * 64
    else:
        target["usb_release"]["production"] = True
    v, sources = run(tmp_path, q)
    assert v["verdict"] == "HOLD" and "08" in v["reasons"]
    with pytest.raises(ValueError, match="not eligible"):
        packet.render(v, sources)


def test_rewritten_policy_cannot_be_approved_by_matching_records(
    tmp_path, delivery, policy_copy
):
    f, q = delivery
    # Keep parsed content identical and update every self-reported digest.
    with policy_copy.open("ab") as stream:
        stream.write(b" ")
    digest = packet.sha(policy_copy)
    assert digest != POLICY_SHA256
    f["files"][POLICY] = digest
    f["usb_release"]["policy_sha256"] = q["usb_release"]["policy_sha256"] = digest
    v, _ = run(tmp_path, q)
    assert v["verdict"] == "HOLD" and "08" in v["reasons"]


def test_temporary_cannot_claim_allocated_production(tmp_path, delivery):
    f, q = delivery
    f.update(production="GO", identity={"production": True})
    q["production"] = True
    v, _ = run(tmp_path, q)
    assert v["verdict"] == "HOLD" and "08" in v["reasons"]


def test_historical_hold_even_with_passing_jobs(tmp_path, delivery):
    f, q = delivery
    del f["usb_release"], q["usb_release"], f["files"][POLICY]
    f.update(production="HOLD", internal=True)
    v, _ = run(tmp_path, q)
    assert v["verdict"] == "HOLD" and "usb_release" not in v
    assert v["reasons"] == {
        "08": f["identity"]["reason"],
        "12": "internal freeze or missing assignment and rollback binding",
    }


def test_independent_qualification_seal(tmp_path, delivery):
    _, q = delivery
    path = save(tmp_path / "final/id/qualification.json", q)
    digest = packet.sha(path)
    save(path, dict(q, production=True))
    v, _ = packet.evaluate(tmp_path, "id", REV, "seal", digest)
    assert v["verdict"] == "HOLD"
    assert "qualification seal" in v["reasons"]["13"]


@pytest.mark.parametrize("fault", ["internal", "pending", "restoration"])
def test_temporary_keeps_other_gates(tmp_path, delivery, fault):
    f, q = delivery
    if fault == "internal":
        f["internal"] = True
    elif fault == "pending":
        f["pending"] = ["unresolved"]
    else:
        q["cases"][0]["restoration"] = "FAIL"
    v, _ = run(tmp_path, q)
    assert v["verdict"] == "HOLD"
    assert ("13" if fault == "restoration" else "12") in v["reasons"]


@pytest.mark.parametrize("allocation", ["temporary", "allocated"])
@pytest.mark.parametrize("fault", [None, "revision", "image", "worker"])
def test_delivery_comparisons_match_freeze(
    tmp_path, monkeypatch, request, allocation, fault
):
    if allocation == "temporary":
        f, q = request.getfixturevalue("delivery")
    else:
        f, q = campaign(tmp_path, monkeypatch, scope=packet.DELIVERY, trials=())
    if fault:
        support(tmp_path, f, trials=(), comparison_fault=fault)
    name = "controls/results.json"
    result = packet.read(tmp_path / name)
    bind_summary(tmp_path, q, name, result)
    assert Counter(r["job"]["stage"] for r in result["jobs"]) == {
        "control": 8,
        "candidate": 22,
    }
    verdict, sources = run(tmp_path, q)
    if fault:
        assert verdict["verdict"] == "HOLD"
        assert "10" in verdict["reasons"]
        with pytest.raises(ValueError, match="not eligible"):
            packet.render(verdict, sources)
    else:
        assert verdict["verdict"] == "GO", verdict
        validation = json.loads(
            packet.render(verdict, sources)["release-validation.json"]
        )
        assert validation["physical_jobs"] == validation["restorations"] == 29


def check_public_identity(verdict, sources, expected):
    assert verdict["verdict"] == "GO" and not verdict["reasons"], verdict["reasons"]
    assets = packet.render(verdict, sources)
    assert verdict.get("usb_release") == expected
    names = (
        "build-manifest.json",
        "build-manifest-composite.json",
        "release-manifest.json",
        "release-validation.json",
    )
    labels = {name: json.loads(assets[name]).get("usb_release") for name in names}
    assert labels == dict.fromkeys(names, expected)


def test_allocated_packet_has_no_temporary_label(tmp_path, monkeypatch):
    _, q = campaign(tmp_path, monkeypatch, scope=packet.DELIVERY, trials=())
    check_public_identity(*run(tmp_path, q), expected=None)


def test_temporary_packet_discloses_scope(tmp_path, delivery):
    _, q = delivery
    check_public_identity(*run(tmp_path, q), expected=temporary())


def test_render_discloses_temporary_verdict(tmp_path, monkeypatch):
    # The public projection must reject any unreviewed fields in the verdict.
    _, q = campaign(tmp_path, monkeypatch, scope=packet.DELIVERY, trials=())
    verdict, sources = run(tmp_path, q)
    verdict["usb_release"] = temporary()
    check_public_identity(verdict, sources, expected=temporary())
    verdict["usb_release"]["private_path"] = str(tmp_path)
    with pytest.raises(ValueError, match="public USB release"):
        packet.render(verdict, sources)
