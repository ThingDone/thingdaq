"""A private fake rig. Exercise the full prepared archive and retained CLI."""

import json
import os
import pwd
import time
from pathlib import Path

import pytest
import requests

from firmware.tests.test_release140_grade import (
    SERIAL,
    STIMULUS_WORDS,
    gpio8_worker_totals,
    status_change,
)
from firmware.tests.test_release140_grade import capture as worker_capture  # noqa: F401
from firmware.tests.test_release140_plan import usb140_assignment
from firmware.tests.test_rig_http_retry import reply
from firmware.tools import release140_admission as admission
from firmware.tools import release140_bench as bench
from firmware.tools import release140_cases as cases
from firmware.tools import run_input_isolation as rig
from firmware.tools.release140_bench import git
from firmware.tools.release140_plan import plan
from firmware.tools.release140_report import report

ARGS = ["--stage", "candidate", "--case", "usb-8m"]
REV = "1" * 40


def image(root, profile, revision, *, data=None):
    folder = root / profile
    folder.mkdir()
    if data is None:
        data = profile.encode()
    (folder / "firmware.ino.hex").write_bytes(data)
    path = folder / "build-manifest.json"
    bench.native.save(
        path,
        {
            "source": {
                "git_commit": revision,
                "source_id": rig.digest(data),
                "build_id": "thingdaq-" + rig.digest(data)[:16],
                "firmware_inputs_clean": True,
            },
            "usb_profile": {
                "name": profile,
                "experimental_rate_pages": {
                    "rate_profiles": [
                        {"gpio_sample_rate_hz": 8000000, "rate_profile": 6}
                    ]
                },
            },
            "artifacts": [
                {
                    "path": "firmware.ino.hex",
                    "size_bytes": len(data),
                    "sha256": rig.digest(data),
                }
            ],
        },
    )
    return path


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    repo = tmp_path / "checkout"
    repo.mkdir()
    monkeypatch.setattr(bench.native, "ROOT", repo)
    monkeypatch.setattr(admission, "ROOT", repo)
    monkeypatch.setattr(
        bench.native,
        "usb_binding_files",
        lambda: {"usb1/__init__.py": (repo / "usb1/__init__.py").read_bytes()},
    )
    # Git hooks can export the caller's repository and index.
    for name in git("rev-parse", "--local-env-vars").splitlines():
        monkeypatch.delenv(name, raising=False)
    git("init", "-q")
    assert Path(git("rev-parse", "--show-toplevel")) == repo
    git("config", "user.name", "Offline test")
    git("config", "user.email", "offline@example.invalid")
    for name in (
        "firmware/tests/rig_native_usb_benchmark.py",
        "firmware/tools/rig_board_adapter.py",
        "firmware/soak/validator.py",
        "usb1/__init__.py",
    ):
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"fake")
    git("add", ".")
    git("commit", "-qm", "worker")
    (repo / "README.md").write_text("plan")
    git("add", ".")
    git("commit", "-qm", "plan")
    return repo


@pytest.fixture
def service(tmp_path, monkeypatch, request, checkout):
    capture = request.getfixturevalue("worker_capture")
    revision = git("rev-parse", "HEAD")
    original = image(tmp_path, "serial", revision)
    candidate = image(tmp_path, "composite", revision)
    recovery = admission.image(original, "serial")[1]
    owner = {
        "original_serial": recovery,
        "hardware_serial": SERIAL,
        "board": rig.BOARD,
        "owner": pwd.getpwuid(os.getuid()).pw_name,
        "authorized": True,
        "exclusive": True,
        "pins": "unstimulated",
        "flash": True,
        "restore": True,
        "expires_at": time.time() + 3600,
        "service": "http://fake",
        "serial_manifest": str(original),
    }
    if getattr(request, "param", None) == "USB140":
        owner.update(usb140_assignment())
    bench.native.save(tmp_path / "assignment.json", owner)
    bench.native.save(
        tmp_path / "bindings.json", {"candidate": {"usb": str(candidate)}}
    )
    monkeypatch.setenv("FW_RIG_AUTH", "fake")
    monkeypatch.delenv("FW_RIG_SERVICE", raising=False)
    calls = []
    state = {"calls": calls, "owner": owner}

    def get(url, **kwargs):
        calls.append(url)
        if url.endswith("/version"):
            return reply(
                body={
                    "job_limits": {"cpus_max": 2},
                    "job_options": ["usb", "cpus", "vcc_logging"],
                }
            )
        assert url.endswith("/health")
        return reply(
            body={
                "status": "healthy",
                "checks": {
                    "coordinator_mode": "normal",
                    "worker_thread_alive": True,
                    "docker_reachable": True,
                    "hub_reachable": True,
                },
            }
        )

    def post(url, **kwargs):
        calls.append(url)
        job = next((tmp_path / "jobs").glob("*/job"))
        if url.endswith("/start"):
            meta = bench.read(job.parent / "attempt.json")
            assert bench.read(job.parent / "seal.json") == admission.verify(meta)
            assert (job / "submission.json").exists()
            state["tag"] = kwargs["json"]["agent_name"]
            if state.get("pause"):
                assert kwargs["json"]["vcc_logging"] is False
            else:
                assert "vcc_logging" not in kwargs["json"]
            if state.get("late"):
                return reply(500)
            if state.get("expire"):
                bench.native.save(
                    tmp_path / "assignment.json", dict(owner, expires_at=1)
                )
                return reply(599)
            return reply(body={"test_id": "owned"})
        assert kwargs["json"]["test_id"] == "owned"
        if url.endswith("/status"):
            return reply(body={"status": "success"})
        assert url.endswith("/results")
        if state.pop("interrupt", False):
            raise requests.ConnectionError("interrupted")
        request = bench.read(job / "request.json")
        _, summary, raw = capture
        raw["board"]["build_id"] = request["build_id"]
        row = summary["evidence"][0]
        row.update(
            case=request["cases"][0],
            request_sha256=bench.read(job / "provenance.json")["request_sha256"],
        )
        if state.get("defect"):
            gpio8_worker_totals(raw)
            status_change(raw, state["defect"])
        if state.get("simulated"):
            raw["board"]["simulated"] = True
        rollback = dict(summary["rollback"][0], **recovery, info_serial=SERIAL)
        if state.get("failed"):
            row["result"] = "FAIL"
        stdout = "EVIDENCE " + json.dumps(row)
        if not state.get("missing"):
            stdout += "\nROLLBACK " + json.dumps(rollback)
        return reply(
            body={
                "results": {
                    "test_id": "owned",
                    "exit_code": 0,
                    "program_success": True,
                    "completed": True,
                    "resources": {
                        "cpus": 2,
                        "cpus_requested": 2,
                        "cpu_throttled_periods": 0,
                        "container_seconds": 25,
                    },
                    "usb": {"requested": True},
                    **({"vcc_logging": state["pause"]} if state.get("pause") else {}),
                    "stdout": stdout,
                }
            }
        )

    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(rig.time, "sleep", lambda _: None)
    monkeypatch.setattr(rig, "recover_submission", lambda *a: None)
    assert bench.main(["plan", "--root", str(tmp_path)]) == 0
    return state


def run(root):
    return bench.main(["run", "--root", str(root), *ARGS])


@pytest.mark.parametrize(
    "transport,suffix,count",
    [("serial", "ccc054958b7f55a3", 2), ("usb", "786d3f00aba010c3", 6)],
)
def test_control_schedule_binds_v131_only(tmp_path, service, transport, suffix, count):
    document = bench.read(tmp_path / "plan.json")
    controls = [
        row
        for row in document["jobs"]
        if row["stage"] == "control" and row["transport"] == transport
    ]
    assert len(controls) == count
    root = tmp_path / "control"
    root.mkdir()
    profile = "serial" if transport == "serial" else "composite"
    revision = "fddfd6ad15d01d004cd3942965784223f531aa91"
    path = image(root, profile, revision, data=f"v1.3.1-{profile}".encode())
    manifest = bench.read(path)
    source = manifest["source"]
    source.update(source_id=suffix + "0" * 48, build_id="thingdaq-" + suffix)
    bench.native.save(path, manifest)
    bench.native.save(tmp_path / "bindings.json", {"control": {transport: str(path)}})
    for spec in controls:
        binding = admission.bind(tmp_path, spec, document["revision"])
        assert binding["build"]["build_id"] == source["build_id"]
    for substitution in (
        {"git_commit": document["revision"]},
        {"source_id": "0" * 64, "build_id": "thingdaq-" + "0" * 16},
    ):
        bench.native.save(path, dict(manifest, source=dict(source, **substitution)))
        with pytest.raises(ValueError, match="wrong control"):
            admission.bind(tmp_path, controls[0], document["revision"])
    assert "http://fake/start" not in service["calls"]


def test_new_endurance_binding_requires_probe_evidence(tmp_path, service):
    document = bench.read(tmp_path / "plan.json")
    path = tmp_path / "bindings.json"
    bench.native.save(path, {"final": bench.read(path)["candidate"]})
    for seconds in (60, 600):
        spec = next(
            s
            for s in document["jobs"]
            if s["stage"] == "final"
            and s["name"] == f"gpio8-8m-raw-unstimulated-{seconds}s"
        )
        meta = bench.prepare_attempt(tmp_path, spec, document["revision"], False)
        (case,) = bench.windows(meta)
        assert case.get("temperature_probes_required") is (
            True if seconds == 600 else None
        )
    assert "http://fake/start" not in service["calls"]


def test_bind_unchanged_descendant(tmp_path, checkout, service):
    document = bench.read(tmp_path / "plan.json")
    revision = document["revision"]
    spec = next(
        s
        for s in document["jobs"]
        if s["stage"] == "candidate" and s["name"] == "usb-8m"
    )
    binding = admission.bind(tmp_path, spec, revision)
    (checkout / "README.md").write_text("updated")
    (checkout / "firmware/tests/test_release140_packet.py").write_text("test")
    git("add", ".")
    git("commit", "-qm", "packet and docs")
    assert admission.bind(tmp_path, spec, revision) == binding
    assert run(tmp_path) == 0
    assert service["calls"].count("http://fake/start") == 1


@pytest.mark.parametrize(
    "name",
    [
        "firmware/src/input.cpp",
        "firmware/firmware.ino",
        "firmware/tools/nested/input.py",
        "daq_api/src/input.py",
        "webusb/input.js",
        "protocol/input.json",
        "experiments/input.json",
        "firmware/tests/rig_native_usb_benchmark.py",
        "firmware/soak/validator.py",
        "usb1/__init__.py",
    ],
)
def test_bind_changed_inputs(tmp_path, checkout, service, name):
    path = checkout / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"changed")
    git("add", ".")
    git("commit", "-qm", "changed input")
    with pytest.raises(ValueError) as error:
        run(tmp_path)
    assert bench.read(tmp_path / "plan.json")["revision"] in str(error.value)
    assert name in str(error.value)
    assert not service["calls"]


@pytest.mark.parametrize(
    "fault", ["dirty", "sibling", "unrelated", "removed worker", "wrong build"]
)
def test_bind_wrong_checkout_or_image(tmp_path, checkout, service, fault):
    revision = git("rev-parse", "HEAD")
    name = "README.md"
    if fault == "removed worker":
        name = "firmware/soak/validator.py"
        (checkout / name).rename(checkout / "retired.txt")
    else:
        if fault == "sibling":
            git("switch", "-qc", "sibling", "HEAD^")
        elif fault == "unrelated":
            root = git("commit-tree", "HEAD^{tree}", "-m", "independent root")
            git("switch", "-q", "--detach", root)
        (checkout / name).write_text("updated")
    if fault != "dirty":
        git("add", ".")
        git("commit", "-qm", fault)
    if fault == "wrong build":
        name = "composite/build-manifest.json"
        manifest = bench.read(tmp_path / name)
        manifest["source"]["git_commit"] = git("rev-parse", "HEAD")
        bench.native.save(tmp_path / name, manifest)
    with pytest.raises(ValueError) as error:
        run(tmp_path)
    assert revision in str(error.value)
    assert name in str(error.value)
    assert not service["calls"]


VCC_OFF = {
    "enabled": False,
    "requested": False,
    "reason": "disabled for this job by vcc_logging=false on /start",
    "paused_seconds": 40.3,
}


@pytest.fixture
def vcc_attempt(tmp_path, service):
    service["pause"] = VCC_OFF
    plan = bench.read(tmp_path / "plan.json")
    (row,) = [
        r for r in plan["jobs"] if r["stage"] == "candidate" and r["name"] == "usb-8m"
    ]
    spec = dict(row, vcc_logging=False)
    meta = bench.prepare_attempt(tmp_path, spec, plan["revision"], False)
    service["calls"].clear()
    return row, meta


def test_sealed_vcc_admission_and_replay(tmp_path, service, vcc_attempt):
    row, meta = vcc_attempt
    summary = admission.follow(tmp_path, meta, True)
    assert summary["vcc_logging"] == service["pause"] and summary["outcome"] == "PASS"
    request, receipt = admission.validate_result(meta, summary)
    assert request["vcc_logging"] is receipt["vcc_logging"] is False
    with pytest.raises(ValueError, match="vcc_logging"):
        admission.verify(dict(meta, spec=row))
    with pytest.raises(ValueError, match="summary differs"):
        admission.validate_result(
            meta, dict(summary, vcc_logging=dict(service["pause"], enabled=0))
        )
    job = Path(row["evidence"]) / "job"
    for name, data in [
        ("submission", dict(receipt, vcc_logging=0)),
        ("admission-version", {"job_options": ["usb"]}),
    ]:
        path = job / (name + ".json")
        original = bench.read(path)
        bench.native.save(path, data)
        with pytest.raises(ValueError, match="vcc_logging"):
            admission.validate_result(meta, summary)
        bench.native.save(path, original)
    assert service["calls"].count("http://fake/start") == 1


def test_sealed_vcc_downgrade(tmp_path, service, vcc_attempt, monkeypatch):
    _, meta = vcc_attempt
    calls = service["calls"]
    admission.follow(tmp_path, meta, True)
    before = calls[: calls.index("http://fake/start")]
    count = before.count("http://fake/version")
    assert count > 0
    get = requests.get

    def downgrade(url, **kwargs):
        response = get(url, **kwargs)
        if url.endswith("/version") and calls.count(url) >= k:
            body = response.json()
            body.pop("job_options")
            return reply(body=body)
        return response

    # Repeat with a fresh attempt for every possible point of capability loss.
    for k in range(1, count + 1):
        print(f"Withdrawing vcc_logging from /version {k} of {count}")
        Path(meta["spec"]["evidence"]).rename(tmp_path / f"previous-{k}")
        meta = bench.prepare_attempt(tmp_path, meta["spec"], meta["revision"], False)
        calls.clear()
        with monkeypatch.context() as patch:
            patch.setattr(requests, "get", downgrade)
            with pytest.raises(ValueError, match="vcc_logging"):
                admission.follow(tmp_path, meta, True)
        assert "http://fake/start" not in calls


@pytest.mark.parametrize("scenario", ["admit", "retry", "cpu", "expire"])
def test_sealed_vcc_version(tmp_path, service, vcc_attempt, monkeypatch, scenario):
    _, meta = vcc_attempt
    calls = service["calls"]
    versions = []
    get = requests.get

    def version(url, **kwargs):
        response = get(url, **kwargs)
        if not url.endswith("/version"):
            return response
        body = dict(response.json(), sequence=len(versions) + 1)
        if scenario == "retry" and "http://fake/start" in calls:
            body.pop("job_options")
        if "http://fake/health" in calls:
            if scenario == "cpu":
                body["job_limits"]["cpus_max"] = 1
            if scenario == "expire":
                bench.native.save(
                    tmp_path / "assignment.json", dict(service["owner"], expires_at=1)
                )
        versions.append(body)
        return reply(body=body)

    monkeypatch.setattr(requests, "get", version)
    if scenario == "retry":
        post = requests.post

        def fail_first_start(url, **kwargs):
            response = post(url, **kwargs)
            if url.endswith("/start") and calls.count(url) == 1:
                return reply(503)
            return response

        monkeypatch.setattr(requests, "post", fail_first_start)
        with pytest.raises(ValueError, match="vcc_logging"):
            admission.follow(tmp_path, meta, True)
        assert calls.count("http://fake/start") == 1
    elif scenario in ("cpu", "expire"):
        with pytest.raises(ValueError, match="assignment"):
            admission.follow(tmp_path, meta, True)
        assert "http://fake/start" not in calls
    else:
        admission.follow(tmp_path, meta, True)
        assert calls.count("http://fake/health") == 1
        start = calls.index("http://fake/start")
        assert calls.index("http://fake/health") < start
        assert calls[start - 1] == "http://fake/version"
        job = Path(meta["spec"]["evidence"]) / "job"
        assert bench.read(job / "admission-version.json") == versions[-1]


def test_write_once_preserves_original(tmp_path):
    path = tmp_path / "seal.json"
    cases.write_once(path, {"original": True})
    original = path.read_bytes()
    with pytest.raises(FileExistsError):
        cases.write_once(path, {"changed": True})
    assert path.read_bytes() == original
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("interrupted", ["usb-8m", "usb-8m-long"])
def test_resume_interrupted_attempt(tmp_path, service, monkeypatch, interrupted):
    def interrupt(path, meta):
        assert path.name == "attempt.json" and path.parent.is_dir()
        assert meta["spec"]["name"] == interrupted
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(bench, "write_once", interrupt)
        with pytest.raises(KeyboardInterrupt):
            bench.main(["run", "--root", str(tmp_path), *ARGS[:-1], interrupted])
    assert "http://fake/start" not in service["calls"]

    assert run(tmp_path) == 0
    assert bench.main(["grade", "--root", str(tmp_path), *ARGS]) == 0
    (directory,) = (tmp_path / "jobs").iterdir()
    assert bench.read(directory / "attempt.json")["spec"]["name"] == "usb-8m"
    assert service["calls"].count("http://fake/start") == 1


@pytest.fixture
def unsealed_job(tmp_path, service, monkeypatch):
    native_main = bench.native.main

    def interrupt(argv, **kwargs):
        assert "--prepare-only" in argv
        assert native_main(argv, **kwargs) == 0
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(bench.native, "main", interrupt)
        with pytest.raises(KeyboardInterrupt):
            run(tmp_path)
    job = next((tmp_path / "jobs").glob("*/job"))
    assert not (job.parent / "seal.json").exists()
    assert "http://fake/start" not in service["calls"]
    return job


def test_resume_interrupted_seal(tmp_path, service, unsealed_job, monkeypatch):
    directory = unsealed_job.parent
    seal = admission.verify(bench.read(directory / "attempt.json"))
    serialize = cases.canonical_json_text

    def interrupt(obj):
        if obj == seal:
            raise KeyboardInterrupt
        return serialize(obj)

    with monkeypatch.context() as patch:
        patch.setattr(cases, "canonical_json_text", interrupt)
        with pytest.raises(KeyboardInterrupt):
            run(tmp_path)
    assert "http://fake/start" not in service["calls"]

    assert run(tmp_path) == 0
    assert bench.read(directory / "seal.json") == seal
    assert service["calls"].count("http://fake/start") == 1


@pytest.mark.parametrize("contents", ["", '{"metadata": "changed"}'])
def test_damaged_seal_never_starts(tmp_path, service, unsealed_job, contents):
    path = unsealed_job.parent / "seal.json"
    path.write_text(contents)
    with pytest.raises(
        (ValueError, admission.EvidenceError), match="seal.json|job changed"
    ):
        run(tmp_path)
    assert "http://fake/start" not in service["calls"]
    assert path.read_text() == contents


@pytest.mark.parametrize("truncated", [False, True], ids=["complete", "truncated"])
def test_resume_interrupted_preparation(tmp_path, service, unsealed_job, truncated):
    job = unsealed_job
    if truncated:
        (job / "provenance.json").rename(job / "provenance.json.tmp")
    original = {p.name: p.read_bytes() for p in job.iterdir()}
    meta = bench.read(job.parent / "attempt.json")

    assert run(tmp_path) == 0
    assert bench.read(job.parent / "seal.json") == admission.verify(meta)
    assert (
        service["tag"] == bench.read(job / "request.json")["submission"]["agent_name"]
    )
    assert service["calls"].count("http://fake/start") == 1
    if truncated:
        (partial,) = job.parent.glob("job.partial-*")
        assert {p.name: p.read_bytes() for p in partial.iterdir()} == original
    else:
        assert all((job / name).read_bytes() == data for name, data in original.items())


@pytest.mark.parametrize(
    "marker",
    ["submission.json", "preflight.json", "start.json", "status.json", "results.json"],
)
def test_unsealed_job_with_receipt_never_starts(
    tmp_path, service, unsealed_job, marker
):
    job = unsealed_job
    receipt = {"test_id": "owned"} if marker == "start.json" else {}
    if marker == "submission.json":
        proof = bench.read(job / "provenance.json")
        request = bench.read(job / "request.json")
        receipt = dict(request["submission"], cpus=request["cpus"], usb=True)
        for key in ("service", "firmware_sha256", "program_sha256", "folder_sha256"):
            receipt[key] = proof[key]
    bench.native.save(job / marker, receipt)

    with pytest.raises((ValueError, RuntimeError), match="seal"):
        run(tmp_path)
    assert "http://fake/start" not in service["calls"]
    assert not (job.parent / "seal.json").exists()
    assert bench.read(job / marker) == receipt
    if marker == "start.json":
        assert "http://fake/status" in service["calls"]


def test_unsealed_job_rechecks_assignment(tmp_path, service, unsealed_job):
    bench.native.save(
        tmp_path / "assignment.json", dict(service["owner"], expires_at=1)
    )
    with pytest.raises(ValueError, match="assignment"):
        run(tmp_path)
    assert "http://fake/start" not in service["calls"]


def test_missing_job_with_seal_never_starts(tmp_path, service, unsealed_job):
    directory = unsealed_job.parent
    seal = admission.verify(bench.read(directory / "attempt.json"))
    bench.record(directory / "seal.json", seal)
    unsealed_job.rename(directory / "relocated")
    with pytest.raises(ValueError, match="missing job"):
        run(tmp_path)
    assert "http://fake/start" not in service["calls"]
    assert not unsealed_job.exists()
    assert bench.read(directory / "seal.json") == seal


def test_unsealed_job_waits_for_other_pending_attempt(tmp_path, service, unsealed_job):
    document = bench.read(tmp_path / "plan.json")
    other = next(
        s
        for s in document["jobs"]
        if s["stage"] == "candidate" and s["name"] == "usb-8m-long"
    )
    bench.prepare_attempt(tmp_path, other, document["revision"], False)
    with pytest.raises(ValueError, match="suspended|missing job"):
        run(tmp_path)
    assert "http://fake/start" not in service["calls"]
    assert not (unsealed_job.parent / "seal.json").exists()


@pytest.mark.parametrize("service", ["default", "USB140"], indirect=True)
def test_resume_download_and_duplicate_invocation(tmp_path, service):
    if "release_scope" in service["owner"]:
        service["pause"] = VCC_OFF
        spec = next(
            r
            for r in bench.read(tmp_path / "plan.json")["jobs"]
            if r["stage"] == "candidate" and r["name"] == "usb-8m"
        )
        assert spec.pop("vcc_logging") is False
        with pytest.raises(ValueError, match="vcc_logging"):
            admission.bind(tmp_path, spec, git("rev-parse", "HEAD"))
        assert not service["calls"]
    service["interrupt"] = True
    with pytest.raises(requests.ConnectionError):
        run(tmp_path)
    bench.native.save(
        tmp_path / "assignment.json", dict(service["owner"], expires_at=1)
    )
    assert run(tmp_path) == 0
    calls = service["calls"].copy()
    assert run(tmp_path) == 0
    assert service["calls"] == calls and calls.count("http://fake/start") == 1
    result = next(iter(bench.read(tmp_path / "index.json")["jobs"].values()))
    assert result["verdict"] == result["restoration"] == "PASS"
    assert not result["rankable"]


def test_retry_rechecks_authorization(tmp_path, service):
    service["expire"] = True
    with pytest.raises(ValueError, match="assignment"):
        run(tmp_path)
    assert service["calls"].count("http://fake/start") == 1


@pytest.mark.parametrize("failure", ["missing", "failed", "simulated"])
def test_no_false_pass(tmp_path, service, failure):
    service[failure] = True
    status = run(tmp_path)
    result = next(iter(bench.read(tmp_path / "index.json")["jobs"].values()))
    assert result["verdict"] != "PASS" and not result["rankable"]
    if failure == "missing":
        with pytest.raises(ValueError, match="restoration"):
            run(tmp_path)
    if failure == "failed":
        assert status == 1 and result["restoration"] == "PASS"


@pytest.mark.parametrize("profile", ["composite", "serial"])
def test_changed_image(tmp_path, service, profile):
    (tmp_path / profile / "firmware.ino.hex").write_bytes(b"different")
    with pytest.raises(ValueError, match="HEX"):
        run(tmp_path)
    assert not service["calls"]


def test_plan_and_simulation(tmp_path, monkeypatch):
    monkeypatch.setattr(rig, "request_json", lambda *a, **k: pytest.fail("network"))
    args = ["--root", str(tmp_path), "--simulate"]
    bench.main(["plan", *args])
    rows = bench.read(tmp_path / "simulation/plan.json")["jobs"]
    assert len(rows) == len({r["slot"] for r in rows})
    assert any(
        r["duration"] == 600
        and r["rollback_seconds"] == 180
        and r["planned_program_seconds"] == 838
        for r in rows
    )
    assert len({(r["stage"], r["name"], r["repetition"]) for r in rows}) == len(rows)
    for _ in range(2):
        assert bench.main(["run", *args, *ARGS]) == 0
    assert len(list((tmp_path / "simulation/jobs").iterdir())) == 1
    assert not (tmp_path / "jobs").exists()


def test_missing_stimulus(tmp_path, service):
    spec = next(
        r for r in plan(tmp_path, REV, False)["jobs"] if r["stimulus"] == "counter"
    )
    with pytest.raises(ValueError, match="stimulus"):
        admission.permissions(service["owner"], spec, {})


@pytest.fixture(scope="module")
def stimulus_slots():
    return {
        (r["profile"], r["stimulus"]): r
        for r in plan(Path("."), REV, False)["jobs"]
        if r["stage"] == "trial" and r["duration"] == 10
    }


def admit_stimulus(spec, words):
    ref = {
        "authorized": True,
        "instrument": "generator",
        "fixture_id": "fixture",
        "periodic_words_from_sample_zero": {"gpio": list(words)},
    }
    owner = {
        "pins": "external",
        "expires_at": time.time() + 3600,
        "stimuli": {spec["stimulus"]: ref},
    }
    return admission.permissions(owner, spec, {})


@pytest.mark.parametrize("stimulus", ["walking", "counter", "dense", "alternating"])
def test_refuse_all_low_stimulus(stimulus_slots, stimulus):
    with pytest.raises(ValueError, match=stimulus):
        admit_stimulus(stimulus_slots["usb", stimulus], [0])


@pytest.mark.parametrize("stimulus", ["burst-short", "burst-nominal", "burst-long"])
def test_refuse_periodic_burst(stimulus_slots, stimulus):
    with pytest.raises(ValueError, match="streaming reference"):
        admit_stimulus(stimulus_slots["usb", stimulus], STIMULUS_WORDS["dense"])


@pytest.mark.parametrize("stimulus", STIMULUS_WORDS)
def test_admit_replay_stimulus(stimulus_slots, stimulus):
    words = STIMULUS_WORDS[stimulus]
    opts = admit_stimulus(stimulus_slots["usb", stimulus], words)
    assert opts["reference"]["periodic_words_from_sample_zero"]["gpio"] == list(words)


@pytest.mark.parametrize("profile", ["gpio4", "flexio4", "usb"])
def test_counter_periods(stimulus_slots, profile):
    spec = stimulus_slots[profile, "counter"]
    modulus = 1 << spec["cells"][0]["width"]
    counter = list(range(modulus))
    phased = counter[5:] + counter[:5]
    for words in (counter, phased, counter * 2):
        assert admit_stimulus(spec, words)["stimulus"] == "counter"
    for hold in (2, 4096 // modulus):
        held = [word for word in phased for _ in range(hold)]
        for offset in range(hold + 1):
            words = held[offset:] + held[:offset]
            opts = admit_stimulus(spec, words)
            assert opts["reference"]["periodic_words_from_sample_zero"]["gpio"] == words


@pytest.mark.parametrize("profile", ["gpio4", "flexio4"])
@pytest.mark.parametrize("words", [range(8), [0, 15]])
def test_counter_lane_coverage(stimulus_slots, profile, words):
    with pytest.raises(ValueError, match="counter"):
        admit_stimulus(stimulus_slots[profile, "counter"], words)


HELD_GPIO8_COUNTER = [word for word in range(256) for _ in range(2)]


@pytest.mark.parametrize(
    "stimulus,words",
    [
        ("constant", [0, 0]),
        ("walking", [1, 2, 4, 8, 16, 32, 64]),
        ("walking", [1, 2, 4, 8, 16, 32, 64, 129]),
        ("walking", [0x55, 0xAA]),
        ("counter", range(128, 256)),
        ("counter", [0, 255]),
        pytest.param(
            "counter", STIMULUS_WORDS["alternating"], id="alternating-as-counter"
        ),
        # Swap the two low lanes while retaining every word exactly once.
        ("counter", [i + j for i in range(0, 256, 4) for j in (0, 2, 1, 3)]),
        ("counter", [*range(256), 255]),  # Uneven hold.
        ("counter", [*range(256), 0, 1]),  # Invalid wrap to sample zero.
        ("counter", [*HELD_GPIO8_COUNTER, 0]),  # Three zeros across the wrap.
        ("counter", [*HELD_GPIO8_COUNTER[1:-1], 0]),  # Split zero, only one 255.
        ("alternating", [0, 127]),
        ("alternating", [0, 255, 0]),
        ("long", list(STIMULUS_WORDS["long"][:-1])),
        ("sparse", list(STIMULUS_WORDS["sparse"][:-1])),
        ("tie", [0, 0, 1, 1, 1, 1]),
        ("tie", [0] * 3 + [1] * 3 + [0] * 3),
        ("dense", [0, 1]),
        ("dense", [0] * 4 + [255] * 4),
        # The two outer runs join when the period repeats.
        ("dense", [0, 0, 255, 255, 255, 0, 0]),
        # Frame zero ties RAW. Frame one starts with 64 quiet samples.
        ("dense", list(STIMULUS_WORDS["tie"]) + [0] * 64),
    ],
)
def test_refuse_wrong_stimulus_shape(stimulus_slots, stimulus, words):
    with pytest.raises(ValueError, match=stimulus):
        admit_stimulus(stimulus_slots["usb", stimulus], words)


def test_duplicate_job_rejected(tmp_path, service):
    assert run(tmp_path) == 0
    meta = bench.read(next((tmp_path / "jobs").glob("*/attempt.json")))
    with pytest.raises(ValueError, match="duplicate accepted job"):
        report({"one": meta, "two": meta})
    with pytest.raises(ValueError, match="duplicate accepted job"):
        admission.resume_all(tmp_path, {"one": meta, "two": meta}, set())


@pytest.mark.parametrize("defect", ["prefix", "queued-over-sparse"])
def test_campaign_regrades_phase02_defects(tmp_path, service, defect):
    service["defect"] = defect
    assert run(tmp_path) == 1
    result = next(iter(bench.read(tmp_path / "index.json")["jobs"].values()))
    assert result["windows"][0]["delivery"] == "FAIL"


def test_late_admission_during_journal_outage(tmp_path, service, monkeypatch):
    service["late"] = True
    lookups = []

    def journal(url, receipt, folder):
        lookups.append(receipt["agent_name"])
        if len(lookups) == 1:
            raise RuntimeError("partial journal")
        return {"test_id": "owned"}

    monkeypatch.setattr(rig, "recover_submission", journal)
    assert run(tmp_path) == 0
    assert lookups == [service["tag"]] * 2
    assert service["calls"].count("http://fake/start") == 1


def test_worker_preserves_rollback_budget(monkeypatch):
    from firmware.tests import rig_native_usb_benchmark as worker

    alarms = []
    monkeypatch.setattr(
        worker.signal, "setitimer", lambda _, seconds: alarms.append(seconds)
    )
    with (
        pytest.raises(worker.RestorationDeadline),
        worker.measurement_budget({"campaign": {"budget": 838}}),
    ):
        worker.signal.getsignal(worker.signal.SIGALRM)()
    assert alarms == [658, 0]


def test_indexed_reference_requires_independent_edges():
    from firmware.tests.test_release140_grade import add_reference
    from firmware.tools.release140_bench import windows
    from firmware.tools.release140_grade import fixture, physical_checks

    spec = next(
        r
        for r in plan(Path("."), REV, True)["jobs"]
        if r["name"] == "gpio8-12m-raw-counter-10s"
    )
    case = next(
        windows({"spec": spec, "binding": {"build": {"build_id": "simulation"}}})
    )
    summary = fixture(case, "test")
    raw = summary["evidence"][0]["raw"]
    add_reference(case, summary, raw, case["stimulus"])
    ref = summary["reference"]
    ref.update(gpio_measured_hz=12000000, instrument="counter")
    assert physical_checks(case, raw, ref, "f" * 64)[0] == "UNVERIFIED"
    ref.update(
        gpio_edges=raw["final_decoded"]["gpio"]["items"], gpio_elapsed_ns=15000000000
    )
    assert physical_checks(case, raw, ref, "f" * 64) == ("PASS", "PASS")
    ref["gpio_edges"] -= 1
    assert physical_checks(case, raw, ref, "f" * 64)[0] == "FAIL"


def test_late_observation_preserves_original(tmp_path, service):
    assert run(tmp_path) == 0
    directory = next((tmp_path / "jobs").iterdir())
    initial = (directory / "grade.json").read_bytes()
    bench.native.save(directory / "job/reference.json", {"instrument": "scope"})
    assert bench.main(["grade", "--root", str(tmp_path), *ARGS]) == 0
    assert (directory / "grade.json").read_bytes() == initial
    assert not bench.read(directory / "observed-grade.json")["rankable"]
    bench.native.save(directory / "job/reference.json", {"instrument": "different"})
    with pytest.raises(ValueError, match="changed sealed"):
        bench.main(["grade", "--root", str(tmp_path), *ARGS])


def test_campaign_regrades_first_transition_requests(tmp_path):
    from firmware.tools.release140_report import offline

    spec = next(
        row
        for row in plan(tmp_path, REV, True)["jobs"]
        if row["name"] == "serial-transitions"
    )
    meta = bench.prepare_attempt(tmp_path, spec, REV, True)
    data = bench.simulate(meta)
    assert offline(meta, data)["verdict"] == "UNVERIFIED"
    matrix = data["matrix"]
    assert offline(meta, {"matrix": matrix[1:]})["verdict"] == "FAIL"
    legs = matrix[0]["legs"]
    source = legs.pop(0)
    assert offline(meta, data)["verdict"] == "FAIL"
    legs.insert(0, source)
    for leg, command in ((source, "CONFIGURE"), (legs[1], "START")):
        replies = leg["responses"]
        index = next(i for i, r in enumerate(replies) if r["command"] == command)
        replies.insert(index, dict(replies[index], request_id=1, error_code=1))
        assert offline(meta, data)["verdict"] == "FAIL"
        replies.pop(index)
    source["trace_truncated"] = True
    assert offline(meta, data)["verdict"] == "FAIL"


@pytest.mark.parametrize("mode", ["control", "walk"])
def test_static_simulation_has_bank_evidence(tmp_path, mode):
    from firmware.tools.release140_report import offline

    spec = next(
        j
        for j in plan(tmp_path, REV, True)["jobs"]
        if j["name"] == f"static-{mode}-10s" and j["stage"] == "trial"
    )
    spec.update(warmup=0, duration=1)
    meta = bench.prepare_attempt(tmp_path, spec, REV, True)
    summary = bench.simulate(meta)
    result = offline(meta, summary)
    assert result["windows"][0]["fixture_check"] == "PASS"
    assert result["verdict"] == "UNVERIFIED" and not result["rankable"]
    assert summary["windows"][0]["evidence"][0]["raw"]["bank"]["drive_requests"] == (
        10 if mode == "walk" else 0
    )
