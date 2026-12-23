"""Offline packet builder. Run with python -m tools.release140_packet --help.

Supply independently retained full revision and seal digests. No rig requests.
"""

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

from firmware.tools import release140_admission as admission
from firmware.tools import release140_budget as budget
from firmware.tools import release140_freeze as freeze
from firmware.tools import release140_report as report
from firmware.tools.build_composite_usb import require_production
from firmware.tools.release140_bench import git, plan, read
from firmware.tools.release140_cases import fingerprint

ROOT = freeze.base.REPOSITORY_ROOT
VERSION = "1.4.0"
SDK = ("thingdone_daq-1.4.0-py3-none-any.whl", "thingdone_daq-1.4.0.tar.gz", "sdk.zip")
SUFFIX = {"serial": "", "composite": "-composite", "bare": "-composite-bare"}
sha = freeze.base.sha256


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def check_sdk(sources):
    with (
        zipfile.ZipFile(sources["sdk.zip"]) as sdk,
        zipfile.ZipFile(sources[SDK[0]]) as wheel,
        tarfile.open(sources[SDK[1]]) as sdist,
    ):
        runtime = {n: sdk.read(n) for n in sdk.namelist()}
        prefix = "thingdone_daq-1.4.0/src/"
        require(
            runtime
            == {n: wheel.read(n) for n in wheel.namelist() if n.endswith(".py")}
            == {
                m.name.removeprefix(prefix): sdist.extractfile(m).read()
                for m in sdist
                if m.isfile() and m.name.startswith(prefix) and m.name.endswith(".py")
            },
            "SDK distribution mismatch",
        )
        for metadata in (
            wheel.read("thingdone_daq-1.4.0.dist-info/METADATA"),
            sdist.extractfile("thingdone_daq-1.4.0/PKG-INFO").read(),
        ):
            require(b"Version: 1.4.0" in metadata.splitlines(), "SDK package version")


def check_profiles(profiles):
    from thingdone_daq._generated import protocol_v3_constants as v3
    from thingdone_daq.models_v3 import V3Settings

    for kind in ("serial", "composite"):
        pages = v3.SELECTABLE_CONFIGURATIONS
        if kind == "composite":
            pages = pages + v3.EXPERIMENTAL_CONFIGURATIONS
        require(
            profiles[kind]
            == [
                p.hex()
                for p in pages
                if V3Settings.from_bytes(p).cpu_profile == v3.CpuProfile.CPU_600MHZ
            ],
            "unapproved enabled settings",
        )


def inputs(path, seal, revision):
    sys.path.insert(0, str(ROOT / "firmware/tools"))
    try:
        from qualify_protocol_v3 import input_identity
    finally:
        sys.path.pop(0)
    require(
        re.fullmatch("[a-f0-9]{40}", revision) and sha(path) == seal,
        "candidate SHA or freeze seal",
    )
    f = read(path)
    require(f["revision"] == revision, "wrong candidate revision")
    if f["production"] == "HOLD":
        freeze.verify(path, seal, revision)
    else:
        for name, digest in f["files"].items():
            require(sha(ROOT / name) == digest, f"changed input {name}")
    require(
        git("merge-base", revision, "origin/main") == revision, "candidate outside main"
    )
    measured = [
        "firmware/src",
        "firmware/firmware.ino",
        "firmware/tools",
        "daq_api",
        "webusb",
        "protocol",
        "experiments",
        *[n for n in f["files"] if n.startswith("firmware/tests/")],
    ]
    for tip in ("origin/main", "HEAD"):
        require(
            not git("diff", "--name-only", revision, tip, "--", *measured),
            f"measured inputs changed on {tip}",
        )
    require(not git("status", "--porcelain", "--", *measured), "dirty measured inputs")
    require(
        f["inputs"] == input_identity() and f["inputs"]["sdk_version"] == VERSION,
        "SDK or runner identity",
    )
    worker = admission.native.bundle_files(ROOT)
    with zipfile.ZipFile(ROOT / f["worker"]) as z:
        require(
            sorted(z.namelist()) == sorted(worker)
            and all(z.read(k) == v for k, v in worker.items()),
            "native worker mismatch",
        )
    bundle = fingerprint({k: hashlib.sha256(v).hexdigest() for k, v in worker.items()})
    root = Path(f["roots"][0])
    sources = {n: root / ("dist" if n != "sdk.zip" else "") / n for n in SDK}
    for p in sources.values():
        require(sha(p) == f["files"][str(p.relative_to(ROOT))], "unsealed SDK")
    require(
        sha(sources["sdk.zip"]) == f["inputs"]["sdk_archive_sha256"],
        "SDK archive mismatch",
    )
    check_sdk(sources)
    check_profiles(f["profiles"])
    return f, bundle, sources


def images(f, sources):
    kinds = set(f["manifests"])
    require(
        {"serial", "composite"} <= kinds <= SUFFIX.keys() and kinds == set(f["images"]),
        "unexpected selected images",
    )
    identities = {}
    for kind, name in f["manifests"].items():
        profile = "serial" if kind == "serial" else "composite"
        path = ROOT / name
        m, identity = admission.image(path, profile)
        usb = m["usb_profile"]
        require(
            identity.items() <= f["images"][kind].items()
            and identity["git_commit"] == f["revision"]
            and sha(path) == f["files"][name],
            "stale image",
        )
        require(
            m["public_protocol"]["firmware_version"] == [1, 4, 0]
            and m["public_protocol"]["protocol_version"] == 3,
            "incompatible firmware",
        )
        if kind == "bare":
            require(
                m["target"]["carrier"] == "bare"
                and usb["flexio4_mask"]
                and not usb.get("research_flags")
                and m["public_protocol"] == freeze.base.public_build_policy(),
                "unexpected bare profile",
            )
        else:
            freeze.selected_image(m, kind, f["revision"])
        if profile == "composite":
            require(usb["eligibility"] == f["identity"], "inconsistent allocation")
            if f["identity"]["production"]:
                require_production(m, usb["linked_descriptors"])
        require(path.parents[2].name == profile, "wrong budget root")
        budget.inspect(path.parents[3], profile)
        sources["firmware" + SUFFIX[kind] + ".ino.hex"] = path.with_name(
            "firmware.ino.hex"
        )
        identities[kind] = identity
    return identities


def schedule(root, f):
    rows = plan(root, f["revision"], False)["jobs"]

    def enabled(j):
        if j["profile"] == "flexio4" and "bare" in f["images"]:
            m = read(ROOT / f["manifests"]["bare"])
            return bool(
                m["usb_profile"]["flexio4_mask"]
                & (1 << (j["cells"][0]["rate_profile"] - 6))
            )
        return j["profile"] in ("usb", "serial") and (
            j["experiment"] != "rle" or j["name"].startswith("gpio8-8m-raw-")
        )

    return [j for j in rows if j["stage"] == "final" and enabled(j)]


def regrade(spec, row, identity, revision, bundle, rollback, board):
    directory = Path(spec["evidence"])
    meta = read(directory / "attempt.json")
    b = meta["binding"]
    require(
        meta["spec"] == spec
        and meta["revision"] == revision
        and meta["simulated"] is False
        and meta["attempt"] == row["attempt"],
        "stale or simulated attempt",
    )
    require(
        b["build"] == identity
        and b["bundle"] == bundle
        and b["board"] == board
        and b["recovery"] == rollback,
        "wrong image, worker, assignment or rollback",
    )
    data = read(directory / "job/summary.json")
    grade = report.physical(meta, data, [], {})
    require(
        grade["verdict"] == "PASS"
        and grade["restoration"] == "PASS"
        and grade["job_id"] == row["job_id"]
        and fingerprint(data) == row["evidence_sha256"],
        "failed or changed physical job",
    )
    if spec["experiment"] in ("flexio4", "rle") and spec["stimulus"] != "unstimulated":
        require(grade["rankable"], "missing independent verification")
    return grade["job_id"]


def qualify(w, cid, f, q, bundle, ids, errors):
    controls = read(w / "controls/results.json")
    trials = read(w / "trials/selection.json")
    if not (f["identity"]["production"] is True and q["production"] is True):
        errors["08"] = f["identity"].get("reason", "no production allocation")
    if (
        controls["baseline"] != "PASS"
        or controls["transitions"] != "PASS"
        or not controls["physical_jobs"]
        or controls["physical_jobs"] != controls["verified_restorations"]
    ):
        errors["10"] = (
            "baseline, first START transitions or control recovery unverified"
        )
    if (trials["best_repeatable_hz"]["gpio8_raw"] or 0) < 8000000:
        errors["11"] = "no independent GPIO8 RAW 8 MS/s repeats"
    if not f["assignment"] or f["production"] != "GO" or f["internal"] or f["pending"]:
        errors["12"] = "internal freeze or missing assignment and rollback binding"
    if f["assignment"]:
        owner = f["assignment"]
        require(
            owner["exclusive"] is True
            and owner["authorized"] is True
            and owner["restore"] is True
            and owner["flash"] is True,
            "unverified assignment",
        )
        _, original = admission.image(Path(owner["serial_manifest"]), "serial")
        require(
            original == owner["original_serial"] == q["rollback_reference"]
            and all(original["hex_sha256"] != i["hex_sha256"] for i in ids.values()),
            "unbound rollback",
        )
    jobs = schedule(w / "freeze" / cid / "campaign", f)
    require(
        jobs
        and jobs == json.loads((ROOT / f["case_plan"]).read_text())
        and [j["slot"] for j in jobs] == [r["slot"] for r in q["cases"]],
        "missing or changed mandatory slots",
    )
    seen = set()
    tested = set()
    for spec, row in zip(jobs, q["cases"], strict=True):
        if (
            row["verdict"] != "PASS"
            or row["restoration"] != "PASS"
            or not row["attempt"]
        ):
            errors["13"] = "mandatory physical jobs or restorations incomplete"
            continue
        kind = {"serial": "serial", "usb": "composite", "flexio4": "bare"}[
            spec["profile"]
        ]
        job = regrade(
            spec,
            row,
            ids[kind],
            f["revision"],
            bundle,
            q["rollback_reference"],
            digest(f["assignment"]["hardware_serial"].encode()),
        )
        require(job and job not in seen, "reused job")
        seen.add(job)
        tested.add(kind)
    if (
        tested != set(ids)
        or q["verdict"] != "GO"
        or q["physical_passes"] != len(jobs)
        or q["physical_attempts"] != len(jobs)
    ):
        errors.setdefault("13", "qualification or counts failed")
    return sorted(seen)


def evaluate(w, cid, revision, seal, qualification):
    errors = {}
    verdict = {
        "candidate_id": cid,
        "revision": revision,
        "freeze_sha256": seal,
        "qualification_sha256": qualification,
        "reasons": errors,
    }
    sources = {}
    phase = "12"
    try:
        f, bundle, sources = inputs(w / "freeze" / cid / "freeze.json", seal, revision)
        verdict["images"] = images(f, sources)
        verdict["inventory"] = {
            n: f["files"][str(p.relative_to(ROOT))] for n, p in sources.items()
        }
        phase = "13"
        path = w / "final" / cid / "qualification.json"
        require(sha(path) == qualification, "qualification seal mismatch")
        q = read(path)
        require(
            q["candidate_id"] == cid
            and q["revision"] == revision
            and q["freeze_sha256"] == seal
            and q["worker_sha256"] == sha(ROOT / f["worker"])
            and q["plan_sha256"] == sha(ROOT / f["case_plan"]),
            "stale qualification",
        )
        for row in q["cases"]:
            if "offline" in row:
                for name, expected in row["offline"]["sha256"].items():
                    require(
                        sha(Path(row["offline"]["path"]) / name) == expected,
                        "changed offline evidence",
                    )
        errors.update(q.get("corrective_phases", {}))
        verdict.update(
            worker_sha256=q["worker_sha256"],
            slots=[r["slot"] for r in q["cases"]],
            measured_seconds=q["measured_seconds"],
            physical_passes=q["physical_passes"],
            exclusions=q["exclusions"],
        )
        verdict["jobs"] = qualify(w, cid, f, q, bundle, verdict["images"], errors)
    except (
        OSError,
        RuntimeError,
        ValueError,
        KeyError,
        IndexError,
        TypeError,
        subprocess.CalledProcessError,
        tarfile.TarError,
        zipfile.BadZipFile,
    ) as exc:
        errors[phase] = str(exc)
    verdict.update(
        verdict="HOLD" if errors else "GO", earliest_phase=min(errors, default=None)
    )
    return verdict, sources


def encode(data):
    return (json.dumps(data, indent=2, sort_keys=True) + "\n").encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def render(v, sources):
    require(v["verdict"] == "GO" and not v["reasons"], "not eligible")
    require(re.fullmatch("[0-9a-f]{40}", v["revision"]), "unsafe revision")
    assets = {n: sources[n].read_bytes() for n in SDK}
    public = {}
    for kind, record in v["images"].items():
        suffix = SUFFIX[kind]
        name = f"firmware{suffix}.ino.hex"
        assets[name] = sources[name].read_bytes()
        require(
            re.fullmatch("thingdaq-[0-9a-f]{16}", record["build_id"])
            and digest(assets[name]) == record["hex_sha256"],
            "invalid build ID or HEX",
        )
        public[kind] = {
            "build_id": record["build_id"],
            "path": name,
            "sha256": record["hex_sha256"],
        }
        assets[f"build-manifest{suffix}.json"] = encode(
            dict(version=VERSION, protocol=3, revision=v["revision"], **public[kind])
        )
    require(
        {n: digest(b) for n, b in assets.items() if n in SDK or n.endswith(".hex")}
        == v["inventory"],
        "changed SDK or HEX",
    )
    assets["release-validation.json"] = encode(
        {
            "verdict": "GO",
            "physical_jobs": len(v["jobs"]),
            "restorations": len(v["jobs"]),
            "images": public,
        }
    )
    assets["release-manifest.json"] = encode(
        {
            "version": VERSION,
            "revision": v["revision"],
            "sha256": {n: digest(b) for n, b in assets.items()},
        }
    )
    assets["SHA256SUMS"] = "".join(
        f"{digest(b)}  {n}\n" for n, b in sorted(assets.items())
    ).encode()
    return assets


def verify(directory, expected):
    require(
        {p.name for p in directory.iterdir()} == set(expected),
        "packet inventory mismatch",
    )
    for name, data in expected.items():
        path = directory / name
        require(
            not path.is_symlink() and path.read_bytes() == data,
            f"checksum mismatch {name}",
        )


def write(out, v, sources):
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    if v["verdict"] == "GO":
        try:
            assets = render(v, sources)
            stage = out / ".staging"
            stage.mkdir()
            for name, data in assets.items():
                (stage / name).write_bytes(data)
            verify(stage, assets)
            stage.rename(out / "assets")
            v["checksums_sha256"] = digest(assets["SHA256SUMS"])
        except (ValueError, OSError, KeyError) as exc:
            v.update(verdict="HOLD", reasons={"14": str(exc)}, earliest_phase="14")
    (out / "verdict.json").write_bytes(encode(v))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("working", type=Path)
    parser.add_argument("candidate")
    parser.add_argument("revision")
    parser.add_argument("freeze_sha256")
    parser.add_argument("qualification_sha256")
    args = parser.parse_args()
    if not re.fullmatch("[A-Za-z0-9][A-Za-z0-9._-]*", args.candidate):
        parser.error("invalid candidate ID")
    w = args.working.resolve()
    v, sources = evaluate(
        w, args.candidate, args.revision, args.freeze_sha256, args.qualification_sha256
    )
    out = w / "release" / args.candidate
    write(out, v, sources)
    print(v["verdict"], out, v["reasons"])
    return 0 if v["verdict"] == "GO" else 1


if __name__ == "__main__":
    sys.exit(main())
