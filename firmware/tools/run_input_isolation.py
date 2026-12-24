#!/usr/bin/env python3
"""Run one cold-boot input experiment; retain firmware, runner and raw evidence.

Uses the auxiliary-input branch's existing standalone validator. No pin drives,
loopback declaration, compression or output engine is used.
The paired-bank diagnostic is opt-in, not a prerequisite for eight-pin tests.
The submission/preflight pattern follows the existing physical campaign helper.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import math
import os
import re
import shlex
import stat
import subprocess
import time
import uuid
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

BOARD = "teensy:avr:teensy40"
CASES = ("CONTROL_GPIO", "CONTROL_COMBINED", "INPUT_GPIO", "INPUT_COMBINED")


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


RETRY_SECONDS = 30
SERVER_ERROR_SECONDS = 600


class InvalidSubmission(ValueError):
    """A damaged local receipt cannot be repaired by retrying the journal."""


def valid_timestamp(value):
    try:
        return type(value) in (int, float) and value >= 0 and math.isfinite(value)
    except OverflowError:  # An integer too large for wall-clock arithmetic.
        return False


def reconcile_start(recover, first_failure=None):
    """Wait for readable acceptance evidence; never treat a failed read as absent."""
    if first_failure is None:
        first_failure = time.monotonic()
    while True:
        try:
            return recover()
        except InvalidSubmission:
            raise
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            if time.monotonic() - first_failure >= SERVER_ERROR_SECONDS:
                raise
            print("/start: journal unavailable; holding submission", flush=True)
            time.sleep(RETRY_SECONDS)


def request_json(
    service,
    endpoint,
    *,
    fields=None,
    recover_start=None,
    authorize_start=None,
    on_retry_recovered=None,
):
    """Retry every HTTP 5xx for this request, including non-JSON edge replies.

    A /start retry requires positive reconciliation with the rig journal.
    If supplied, authorize_start must raise to veto a POST, including retries.
    Transport exceptions and 4xx keep their existing semantics.
    """
    import requests

    endpoint = endpoint.strip("/")
    if endpoint == "start" and recover_start is None:
        raise ValueError("/start requires journal reconciliation")
    first_failure = None
    while True:
        if fields is None:
            response = requests.get(f"{service}/{endpoint}", timeout=10)
        else:
            # Preflight and journal retries can outlive a board assignment.
            if endpoint == "start" and authorize_start is not None:
                authorize_start()
            response = requests.post(f"{service}/{endpoint}", json=fields, timeout=30)
        if not 500 <= getattr(response, "status_code", 200) < 600:
            response.raise_for_status()
            if first_failure is not None and on_retry_recovered is not None:
                on_retry_recovered(time.monotonic() - first_failure)
            return response.json()
        if first_failure is None:
            first_failure = time.monotonic()
        if time.monotonic() - first_failure >= SERVER_ERROR_SECONDS:
            if recover_start is not None:
                accepted = reconcile_start(recover_start, first_failure)
                if accepted is not None:
                    return accepted
            response.raise_for_status()
        print(f"/{endpoint}: HTTP {response.status_code}; retrying in 30 s", flush=True)
        time.sleep(RETRY_SECONDS)
        if endpoint == "start":
            accepted = reconcile_start(recover_start, first_failure)
            if accepted is not None:
                return accepted


def service_preflight(service: str) -> dict:
    """Require a healthy rig; other agents' queued work is normal."""
    health = request_json(service, "health")
    expected = {
        "coordinator_mode": "normal",
        "worker_thread_alive": True,
        "docker_reachable": True,
        "hub_reachable": True,
    }
    if health.get("status") != "healthy" or any(
        health.get("checks", {}).get(key) != value for key, value in expected.items()
    ):
        raise RuntimeError("service not healthy; no submission made")
    return health


def require_vcc_option(version):
    # Older rigs advertise the same version and silently ignore this field.
    options = version.get("job_options")
    if not isinstance(options, list) or "vcc_logging" not in options:
        raise ValueError("rig does not advertise vcc_logging")


def vcc_logging_disabled(record):
    """Sealed jobs use omission for the default and literal false to opt out."""
    if "vcc_logging" not in record:
        return False
    if record["vcc_logging"] is not False:
        raise ValueError("expected vcc_logging to be false or omitted")
    return True


def check_vcc_receipt(request, submission):
    if vcc_logging_disabled(request) != vcc_logging_disabled(submission):
        raise InvalidSubmission("saved vcc_logging differs from sealed request")


def save_record(path, value):
    """Publish a complete JSON record, including across client interruption."""
    staging = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    staging.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")
    staging.replace(path)


def new_submission_identity():
    return {"agent_name": f"teensy_daq-{uuid.uuid4().hex}", "created_at": time.time()}


def submission_identity(record, *, allow_custom=False):
    """Validate the two fields that determine a journal search."""
    if not isinstance(record, dict) or not valid_timestamp(record.get("created_at")):
        raise InvalidSubmission("invalid saved submission timestamp")
    tag = record.get("agent_name")
    pattern = r"teensy_daq-[0-9a-f]{32}"
    if allow_custom and isinstance(tag, str) and not tag.startswith("teensy_daq-"):
        pattern = r"[A-Za-z0-9_-]+"
    if not isinstance(tag, str) or not re.fullmatch(pattern, tag):
        raise InvalidSubmission("invalid saved submission tag")
    return {"agent_name": tag, "created_at": record["created_at"]}


def recover_submission(service, submission, evidence_dir):
    """Find this submission's unique agent tag in the rig's admission journal.

    No credentials or other agents' journal entries are saved. A failed journal
    read is not evidence of absence and must never permit a resubmission.
    FW_RIG_SSH may override the default bill@<service hostname> SSH destination.
    """
    host = os.environ.get("FW_RIG_SSH", f"bill@{urlsplit(service).hostname}")
    # This lower-level helper also serves clients with custom agent names.
    identity = submission_identity(submission, allow_custom=True)
    tag = identity["agent_name"]
    # Bound the journal scan using elapsed age, interpreted against the rig's
    # clock. The margin covers SSH latency and modest local clock adjustment.
    lookback_seconds = max(60, int(time.time() - identity["created_at"]) + 60)
    journal = subprocess.run(
        [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            host,
            # Do not compare absolute timestamps from two different machines.
            # Quote the remote shell command explicitly.
            shlex.join(
                [
                    "journalctl",
                    "-u",
                    "remote_firmware_service",
                    "--grep",
                    tag,
                    "--since",
                    f"{lookback_seconds} seconds ago",
                    "--no-pager",
                    "-o",
                    "json",
                ]
            ),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    # journalctl --grep exits 1 for no matches. SSH errors (255), partial
    # output, and permission warnings are not proof that no job was accepted.
    if (
        journal.stderr.strip()
        or journal.returncode not in (0, 1)
        or (journal.returncode == 1 and journal.stdout.strip())
    ):
        raise RuntimeError("rig journal read was incomplete")
    if journal.returncode == 1:
        return None
    matches = set()
    for line in journal.stdout.splitlines():
        entry = json.loads(line)
        message = entry.get("MESSAGE") if isinstance(entry, dict) else None
        if not isinstance(message, str) or not message:
            raise RuntimeError("rig journal read was incomplete")
        if f"(agent {tag})" in message:
            match = re.search(r"Starting new test ([0-9a-f-]{36}) for board", message)
            if not match:
                raise RuntimeError("unrecognized submission journal entry")
            matches.add(match[1])
    if len(matches) > 1:
        raise RuntimeError("multiple accepted jobs for submission; inspect journal")
    if not matches:
        # A successful --grep claims to have found the tag. Missing or
        # unrecognized records cannot authorize another potentially accepted POST.
        raise RuntimeError("rig journal read was incomplete")
    accepted = {"test_id": matches.pop(), "recovered_from": "journal"}
    # A torn receipt still records acceptance. Preserve it for inspection.
    start_path = evidence_dir / "start.json"
    if not start_path.exists():
        save_record(start_path, accepted)
    return accepted


def is_queued(status):
    """Support explicit states plus the rig's legacy running/queued message."""
    return (
        status.get("status") in {"queued", "pending"}
        or (status.get("queue_position") or 0) > 0
        or "queued" in status.get("message", "").lower()
    )


def wait_for_result(
    service, auth, test_id, evidence_dir, timeout_seconds, *, on_active=None
):
    """Queue residence and HTTP retry waits do not consume execution time."""
    active_seconds = 0.0
    previous_queued = True
    previous_poll = time.monotonic()
    while True:
        retry_seconds = []
        status = request_json(
            service,
            "status",
            fields={"auth": auth, "test_id": test_id},
            on_retry_recovered=retry_seconds.append,
        )
        (evidence_dir / "status.json").write_text(json.dumps(status, indent=2) + "\n")
        queued = is_queued(status)
        # Successful HTTP latency is execution time; a 5xx outage has its own
        # budget, and a queued interval has no deadline at all.
        now = time.monotonic()
        if not previous_queued and not queued:
            active_seconds += now - previous_poll - sum(retry_seconds)
        previous_poll = now
        previous_queued = queued
        if not queued and status.get("status") not in {"running", "busy"}:
            result = request_json(
                service, "results", fields={"auth": auth, "test_id": test_id}
            )
            (evidence_dir / "results.json").write_text(
                json.dumps(result, indent=2) + "\n"
            )
            return result
        if not queued and on_active is not None:
            on_active(test_id)
        if active_seconds >= timeout_seconds:
            raise RuntimeError(
                f"job {test_id} exceeded execution deadline; inspect before further submissions"
            )
        time.sleep(1)


def load_submission(path: Path) -> dict:
    submission = json.loads(path.read_text())
    if not isinstance(submission, dict) or not submission:
        raise ValueError("expected a saved submission object")
    return submission


def submit_program(
    service: str,
    auth: str,
    firmware: bytes,
    program: str,
    evidence_dir: Path,
    timeout_seconds: float,
    *,
    on_active=None,
    authorize_start=None,
    sealed_request: dict | None = None,
    folder: bytes | None = None,
    cpus: float | None = None,
    usb: bool | None = None,
) -> dict:
    """Submit or recover one job, persisting its identity before network activity.

    With a sealed request, only an independently bound tag and creation time
    can authorize a POST. Older requests can still track an acceptance.
    For a campaign opting out of VCC logging, authorize_start returns the
    /version response used for the CPU binding after rechecking ownership.
    """

    identity = {
        "service": service,
        "firmware_sha256": digest(firmware),
        "program_sha256": digest(program.encode()),
    }
    options = {
        key: value for key, value in (("cpus", cpus), ("usb", usb)) if value is not None
    }
    # Derive this option exclusively from the frozen request, including on resume.
    if sealed_request is not None and vcc_logging_disabled(sealed_request):
        options["vcc_logging"] = False
    identity.update(options)
    if folder is not None:
        identity["folder_sha256"] = digest(folder)
        options["folder"] = base64.b64encode(folder).decode()
    submission_path = evidence_dir / "submission.json"
    start_path = evidence_dir / "start.json"
    sealed = None
    if sealed_request is not None and "submission" in sealed_request:
        sealed = submission_identity(sealed_request["submission"])
    resumed = submission_path.exists()
    if sealed_request is not None and start_path.exists():
        # A readable ID takes priority even if the submission file was torn.
        try:
            accepted = load_submission(start_path).get("test_id")
        except ValueError:
            accepted = None
        if isinstance(accepted, str) and accepted.strip():
            return wait_for_result(
                service,
                auth,
                accepted,
                evidence_dir,
                timeout_seconds,
                on_active=on_active,
            )
    if resumed:
        submission = load_submission(submission_path)
        check_vcc_receipt(identity, submission)
        if any(submission.get(key) != value for key, value in identity.items()) or any(
            key in submission and key not in identity
            for key in ("folder_sha256", "cpus", "usb")
        ):
            raise ValueError("saved submission does not match this request")

    def recover():
        # A saved job ID needs no journal lookup. A tag alone must agree
        # with both search parameters frozen independently before /start.
        if sealed_request is not None:
            saved = submission_identity(submission)
            if sealed is not None and (
                saved != sealed
                or type(saved["created_at"]) is not type(sealed["created_at"])
            ):
                raise InvalidSubmission("saved submission differs from sealed request")
        return recover_submission(service, submission, evidence_dir)

    if start_path.exists():
        try:
            started = json.loads(start_path.read_text())
            if not isinstance(started, dict) or not started.get("test_id"):
                raise ValueError("missing job ID")
        except ValueError:
            # Older clients could leave a torn receipt. Its existence indicates
            # acceptance, so even an empty journal must never lead to replay.
            if not resumed:
                raise ValueError("unreadable start receipt without a retained tag")

            def recover_receipt():
                accepted = recover()
                if accepted is None:
                    raise RuntimeError("accepted job ID missing from rig journal")
                return accepted

            started = reconcile_start(recover_receipt)
    else:
        started = reconcile_start(recover) if resumed else None
        if started is None:
            preflight_path = evidence_dir / "preflight.json"
            if sealed_request is not None:
                if sealed is None:
                    raise InvalidSubmission("unsealed legacy submission")
                if not resumed and preflight_path.exists():
                    raise InvalidSubmission(
                        "missing submission receipt after preflight"
                    )
            # Tracking an accepted job never requires permission to start one.
            if authorize_start is not None:
                authorize_start()
            if not resumed:
                submission = {
                    **identity,
                    **(sealed or new_submission_identity()),
                    "execution_timeout_seconds": timeout_seconds,
                }
                save_record(submission_path, submission)
            save_record(preflight_path, service_preflight(service))
            archive_bytes = io.BytesIO()
            with zipfile.ZipFile(archive_bytes, "w", zipfile.ZIP_DEFLATED) as archive:
                # Stable bytes when recovering a process interrupted during /start.
                entry = zipfile.ZipInfo("firmware.ino.hex")
                entry.compress_type = zipfile.ZIP_DEFLATED
                archive.writestr(entry, firmware)

            def authorize_post():
                if "vcc_logging" in options:
                    version = (
                        authorize_start()
                        if authorize_start is not None
                        else request_json(service, "version")
                    )
                    require_vcc_option(version)
                    save_record(evidence_dir / "admission-version.json", version)
                elif authorize_start is not None:
                    authorize_start()

            started = request_json(
                service,
                "start",
                recover_start=recover,
                authorize_start=authorize_post,
                fields={
                    "auth": auth,
                    "python": program,
                    "board": BOARD,
                    "binary": base64.b64encode(archive_bytes.getvalue()).decode(),
                    "agent_name": submission["agent_name"],
                    **options,
                },
            )
            save_record(start_path, started)
    test_id = started["test_id"]
    print(f"Following {test_id}: {evidence_dir.name}", flush=True)
    options = {} if on_active is None else {"on_active": on_active}
    return wait_for_result(
        service, auth, test_id, evidence_dir, timeout_seconds, **options
    )


def resume_saved_program(service, auth, evidence_dir):
    """Follow a retained job using its frozen inputs, without rebuilding."""
    if not any(
        (evidence_dir / name).exists() for name in ("start.json", "submission.json")
    ):
        raise ValueError(
            "no saved submission identity; inspect the journal before submitting"
        )
    provenance = json.loads((evidence_dir / "provenance.json").read_text())
    if provenance["service"] != service:
        raise ValueError("saved service does not match resume request")
    submission_path = evidence_dir / "submission.json"
    submission = load_submission(submission_path) if submission_path.exists() else {}
    result = submit_program(
        service,
        auth,
        (evidence_dir / "firmware.ino.hex").read_bytes(),
        (evidence_dir / "rig-program.py").read_text(),
        evidence_dir,
        submission.get(
            "execution_timeout_seconds",
            provenance.get("planned_program_seconds", 900) + 90,
        ),
    )
    summary = classify_result(
        result, expected_cells=len(provenance.get("profile_sequence", [0]))
    )
    (evidence_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary), flush=True)
    return 0 if summary["outcome"] == "PASS" else 1


def verify_hex(firmware: bytes, manifest: dict) -> None:
    record = next(
        row for row in manifest["artifacts"] if row["path"] == "firmware.ino.hex"
    )
    if record["sha256"] != digest(firmware) or record["size_bytes"] != len(firmware):
        raise ValueError(
            "HEX does not match the build manifest; rebuild before submitting"
        )


def experiment_settings(manifest: dict) -> dict[str, str]:
    """Use only explicit build-manifest selections, never inferred filenames."""
    experiment = manifest.get("input_experiment")
    if manifest.get("release_policy", {}).get("fixed_1mhz") is True:
        cpu = 450 if experiment is None else experiment["cpu_mhz"]
        if cpu not in (450, 528, 600) or (
            experiment and experiment["equal_rates"] is not False
        ):
            raise ValueError("unsupported fixed-rate clock/rate selection")
        if (
            manifest["target"]["fqbn"]
            != f"teensy:avr:teensy40:usb=serial,speed={cpu},opt=o2std"
            or manifest["release_policy"].get("core_hz") != cpu * 1_000_000
        ):
            raise ValueError("release CPU disagrees with compiled target")
        return {
            "AUX_INPUT_EQUAL_RATES": "0",
            "AUX_INPUT_CPU_MHZ": str(cpu),
            "AUX_INPUT_RELEASE_FIXED_1MHZ": "1",
        }
    if experiment is None:
        return {"AUX_INPUT_EQUAL_RATES": "0", "AUX_INPUT_CPU_MHZ": "600"}
    cpu = experiment["cpu_mhz"]
    equal = experiment["equal_rates"]
    if cpu not in (600, 450, 528) or not isinstance(equal, bool):
        raise ValueError("unsupported input experiment clock/rate selection")
    expected_fqbn = f"teensy:avr:teensy40:usb=serial,speed={cpu},opt=o2std"
    if manifest["target"]["fqbn"] != expected_fqbn:
        raise ValueError("experiment CPU disagrees with compiled target")
    return {
        "AUX_INPUT_EQUAL_RATES": "1" if equal else "0",
        "AUX_INPUT_CPU_MHZ": str(cpu),
    }


def validate_program_budget(seconds: float, cells: int) -> float:
    # Same 120-second margin below the 900-second container limit documented
    # by doc/guides/soak-harness.md. Keep separate long cells in separate jobs.
    planned = 30 + (seconds + 5) * cells
    if not 1 <= seconds <= 600 or cells < 1 or planned > 780:
        raise ValueError(
            "sequence exceeds the safe service runtime budget; split into separate jobs"
        )
    return planned


def frame_experiment_settings(manifest: dict, *, enabled: bool, host_api: bool) -> dict:
    """Require explicit opt-in to a checksummed, incompatible research layout."""
    experiment = manifest.get("input_experiment", {})
    if host_api and (
        experiment.get("cpu_mhz") == 528
        or (experiment.get("release_fixed_1mhz") and experiment.get("cpu_mhz") != 450)
    ):
        raise ValueError("research clocks require the independent wire validator")
    selected = experiment.get("large_adc_frame", False)
    if not isinstance(selected, bool) or enabled != selected:
        raise ValueError("--frame-experiment must match the manifest's large_adc_frame")
    if selected and host_api:
        raise ValueError("larger ADC frames require the independent wire validator")
    return {"AUX_INPUT_LARGE_ADC_FRAME": "1" if selected else "0"}


def gpio_rle_settings(
    manifest: dict, *, enabled: bool, host_api: bool, adc_phase: bool = False
) -> dict:
    experiment = manifest.get("input_experiment", {})
    selected = experiment.get("gpio_rle", False)
    if not isinstance(selected, bool) or selected != enabled:
        raise ValueError("--gpio-rle must match the manifest's gpio_rle")
    if selected and (
        host_api
        or not experiment.get("large_adc_frame")
        or not experiment.get("release_fixed_1mhz")
        or experiment.get("cpu_mhz") != 600
        or experiment.get("gpio_rle_wire_version") != 130
    ):
        raise ValueError(
            "GPIO RLE requires its private wire validator and qualified baseline"
        )
    probe = experiment.get("gpio_preempt_probe", False)
    etc_probe = experiment.get("adc_etc_probe", False)
    etc_request = experiment.get("adc_etc_request", False)
    if (
        not isinstance(probe, bool)
        or not isinstance(etc_probe, bool)
        or ((probe or etc_probe) and not selected)
        or (probe and etc_probe)
        or not isinstance(etc_request, bool)
        or (etc_request and (not selected or probe or etc_probe))
    ):
        raise ValueError("invalid GPIO preemption probe manifest flag")
    if adc_phase and not selected:
        raise ValueError("--adc-phase requires --gpio-rle")
    if (probe or etc_probe) and not adc_phase:
        raise ValueError("DMA probe requires --adc-phase readback")
    settings = {"AUX_INPUT_GPIO_RLE": "1" if selected else "0"}
    for key in ("deferred_codecs", "encode_gpio_rle", "adc_pack12"):
        if key in experiment and not isinstance(experiment[key], bool):
            raise ValueError(f"invalid codec manifest selection: {key}")
    if experiment.get("deferred_codecs"):
        if not selected or probe or etc_probe:
            raise ValueError("deferred codecs require the qualified private baseline")
        settings["AUX_INPUT_RLE_ENABLED"] = (
            "1" if experiment.get("encode_gpio_rle", True) else "0"
        )
        settings["AUX_INPUT_DEFERRED_CODECS"] = "1"
        settings["AUX_INPUT_ADC_PACK12"] = "1" if experiment.get("adc_pack12") else "0"
    if adc_phase:
        settings["AUX_INPUT_ADC_PHASE"] = "1"
    if probe:
        settings["AUX_INPUT_GPIO_PREEMPT_PROBE"] = "1"
    if etc_probe:
        settings["AUX_INPUT_ADC_ETC_PROBE"] = "1"
    if etc_request:
        settings["AUX_INPUT_ADC_ETC_REQUEST"] = "1"
    return settings


def classify_result(result: dict, *, expected_cells: int | None = None) -> dict:
    details = result.get("results", {})
    evidence = [
        json.loads(line[9:])
        for line in details.get("stdout", "").splitlines()
        if line.startswith("EVIDENCE ")
    ]
    exit_code = details.get("exit_code")
    if (
        not details.get("completed")
        or not details.get("program_success")
        or (isinstance(exit_code, int) and exit_code < 0)
    ):
        outcome = "INFRASTRUCTURE_FAIL"
    elif (
        details.get("exit_code") == 0
        and evidence
        and all(row.get("result") == "PASS" for row in evidence)
    ):
        outcome = (
            "PASS"
            if expected_cells is None or len(evidence) == expected_cells
            else "INFRASTRUCTURE_FAIL"
        )
    else:
        outcome = "TEST_FAIL"
    return {
        "outcome": outcome,
        "test_id": details.get("test_id"),
        "exit_code": details.get("exit_code"),
        "message": details.get("message"),
        "evidence": evidence,
    }


def make_program(
    source: str,
    settings: dict[str, str],
    *,
    cycle: bool = False,
    profiles: tuple[int, ...] | None = None,
    cases: tuple[str, ...] | None = None,
) -> str:
    # Register a real module for dataclasses; avoid altering the validator text.
    program = (
        "import os, sys, types\n"
        f"os.environ.update({settings!r})\n"
        "rig = types.ModuleType('input_isolation_rig')\n"
        "sys.modules[rig.__name__] = rig\n"
        f"exec(compile({source!r}, 'rig_aux_input_capture.py', 'exec'), rig.__dict__)\n"
    )
    if cycle and profiles is not None:
        raise ValueError("choose either cycle or explicit profiles")
    sequence = (0, 1, 2, 3, 0) if cycle else profiles
    if cases is not None and (
        sequence is None
        or len(cases) != len(sequence)
        or any(case not in CASES for case in cases)
    ):
        raise ValueError("cases must name one valid case per selected profile")
    if cases is not None:
        # Observe the real START replies through the existing exchange path.
        # A reboot between cells must not masquerade as a successful transition.
        program += (
            "last_started_run_id = None\n"
            "original_exchange = rig.SerialLink.exchange\n"
            "def tracked_exchange(link, kind, *args, **kwargs):\n"
            "    global last_started_run_id\n"
            "    frame, latency = original_exchange(link, kind, *args, **kwargs)\n"
            "    if kind == rig.START_REQUEST:\n"
            "        rig.response_success(frame, rig.START_RESPONSE)\n"
            "        expected = (((last_started_run_id + 1) & 0xffffffff) or 1) if last_started_run_id is not None else frame.run_id\n"
            "        if frame.run_id != expected:\n"
            "            raise rig.ProtocolFailure(f'run ID reset/jump across sequence: expected {expected}, got {frame.run_id}')\n"
            "        last_started_run_id = frame.run_id\n"
            "        rig.emit_event('sequence_start', run_id=frame.run_id, case=os.environ['AUX_INPUT_CASE'], profile=os.environ['AUX_INPUT_RATE_PROFILE'])\n"
            "    return frame, latency\n"
            "rig.SerialLink.exchange = tracked_exchange\n"
        )
    if sequence is not None:
        if not sequence or any(profile not in range(5) for profile in sequence):
            raise ValueError("profiles must contain IDs 0..4")
        program += f"for index, profile in enumerate({sequence!r}):\n"
        if cases is not None:
            program += f"    os.environ['AUX_INPUT_CASE'] = {cases!r}[index]\n"
        program += (
            "    os.environ['AUX_INPUT_RATE_PROFILE'] = str(profile)\n"
            "    result = rig.main()\n"
            "    if result: sys.exit(result)\n"
            "sys.exit(0)\n"
        )
    else:
        program += "sys.exit(rig.main())\n"
    return program


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worktree", required=True, type=Path)
    parser.add_argument(
        "--build-dir",
        type=Path,
        help="explicit build directory; experimental settings come from its manifest",
    )
    parser.add_argument("--evidence-dir", required=True, type=Path)
    parser.add_argument(
        "--resume",
        action="store_true",
        help="follow the saved job using frozen evidence inputs",
    )
    parser.add_argument(
        "--case",
        choices=CASES,
        required=True,
    )
    parser.add_argument("--profile", type=int, choices=range(5), required=True)
    parser.add_argument("--seconds", type=float, default=5)
    parser.add_argument("--serial", type=int, default=20428100)
    parser.add_argument("--diagnostic", action="store_true")
    parser.add_argument("--frame-experiment", action="store_true")
    parser.add_argument("--gpio-rle", action="store_true")
    parser.add_argument(
        "--adc-phase",
        action="store_true",
        help="retrieve private ADC phase history after each STOP",
    )
    parser.add_argument(
        "--lifecycle-checks",
        action="store_true",
        help="also grade idempotent STOP and final conservation",
    )
    parser.add_argument(
        "--temperature",
        action="store_true",
        help="require die temperature before, during and after each run",
    )
    parser.add_argument(
        "--host-api",
        action="store_true",
        help="validate the public SDK against the release firmware",
    )
    parser.add_argument(
        "--runtime-health",
        action="store_true",
        help="sample stack/watchdog health and packer CPU in --host-api runs",
    )
    parser.add_argument(
        "--sdk-cases",
        nargs="+",
        choices=("adc", "gpio8", "combined8", "gpio16", "combined16"),
        help="SDK cells in order; --seconds is divided across selected cells",
    )
    sequence_group = parser.add_mutually_exclusive_group()
    sequence_group.add_argument(
        "--cycle", action="store_true", help="exercise 0,1,2,3,0 without reflashing"
    )
    sequence_group.add_argument(
        "--profiles",
        type=int,
        nargs="+",
        choices=range(5),
        help="explicit profile sequence without reflashing; stops on first failure",
    )
    parser.add_argument(
        "--cases",
        nargs="+",
        choices=CASES,
        help="one case per --profiles/--cycle cell; changes width without reflashing",
    )
    parser.add_argument("--service", required=True, help="test-rig service URL")
    parser.add_argument("--auth-file", type=Path, default=Path.home() / ".fw_api_key")
    args = parser.parse_args()
    if args.sdk_cases and not args.host_api:
        parser.error("--sdk-cases requires --host-api")
    if args.runtime_health and not args.host_api:
        parser.error("--runtime-health requires --host-api")
    if not 1 <= args.seconds <= 600:
        parser.error("--seconds must be 1..600")
    if args.evidence_dir.exists() and not args.resume:
        parser.error("evidence directory already exists; choose a new immutable run")
    if stat.S_IMODE(args.auth_file.stat().st_mode) & 0o077:
        parser.error("credential file must be private")
    auth = args.auth_file.read_text().strip()
    if args.resume:
        return resume_saved_program(args.service, auth, args.evidence_dir)
    build = args.build_dir or (
        args.worktree
        / "firmware/build/teensy.avr.teensy40.usb_serial.speed_600.opt_o2std"
    )
    firmware = (build / "firmware.ino.hex").read_bytes()
    manifest_bytes = (build / "build-manifest.json").read_bytes()
    manifest = json.loads(manifest_bytes)
    verify_hex(firmware, manifest)
    validator = "rig_release_sdk.py" if args.host_api else "rig_aux_input_capture.py"
    source = (args.worktree / "firmware/tests" / validator).read_text()
    build_id = manifest["source"]["build_id"]
    settings = {
        "AUX_INPUT_CASE": args.case,
        "AUX_INPUT_RATE_PROFILE": str(args.profile),
        "AUX_INPUT_CAPTURE_SECONDS": str(args.seconds),
        "AUX_INPUT_RUN_DIAGNOSTIC": "1" if args.diagnostic else "0",
        "AUX_INPUT_TEMPERATURE": "1" if args.temperature else "0",
        "AUX_INPUT_RUNTIME_HEALTH": "1" if args.runtime_health else "0",
        "EXPECTED_HARDWARE_SERIAL": str(args.serial),
        "EXPECTED_BUILD_ID": build_id,
    }
    if args.lifecycle_checks:
        if args.host_api:
            parser.error("--lifecycle-checks requires the independent wire validator")
        settings["AUX_INPUT_LIFECYCLE_CHECKS"] = "1"
    if args.sdk_cases:
        settings["AUX_INPUT_SDK_CASES"] = ",".join(args.sdk_cases)
    experiment = manifest.get("input_experiment")
    settings.update(experiment_settings(manifest))
    try:
        settings.update(
            frame_experiment_settings(
                manifest, enabled=args.frame_experiment, host_api=args.host_api
            )
        )
        settings.update(
            gpio_rle_settings(
                manifest,
                enabled=args.gpio_rle,
                host_api=args.host_api,
                adc_phase=args.adc_phase,
            )
        )
    except ValueError as error:
        parser.error(str(error))
    profiles = tuple(args.profiles) if args.profiles is not None else None
    sequence = [0, 1, 2, 3, 0] if args.cycle else list(profiles or (args.profile,))
    try:
        planned_program_seconds = validate_program_budget(args.seconds, len(sequence))
        if args.host_api:
            # SDK --seconds is a total, but every selected cell has control and
            # cleanup overhead. Its single EVIDENCE row is not its cell count.
            sdk_cells = len(args.sdk_cases) if args.sdk_cases else 5
            planned_program_seconds = 30 + args.seconds + 5 * sdk_cells
            if args.seconds / sdk_cells < 1 or planned_program_seconds > 780:
                raise ValueError(
                    "SDK cells need at least one second each and a safe service runtime budget"
                )
    except ValueError as error:
        parser.error(str(error))
    cases = tuple(args.cases) if args.cases is not None else None
    if cases is not None and (
        not (args.cycle or profiles) or len(cases) != len(sequence)
    ):
        parser.error("--cases needs one case per --profiles/--cycle cell")
    program = make_program(
        source, settings, cycle=args.cycle, profiles=profiles, cases=cases
    )
    if args.host_api:
        if args.cycle or profiles or cases:
            parser.error("--host-api runs its own bounded mode sequence")
        package_bytes = io.BytesIO()
        with zipfile.ZipFile(package_bytes, "w", zipfile.ZIP_DEFLATED) as package:
            for path in sorted(
                (args.worktree / "daq_api/src/thingdone_daq").rglob("*.py")
            ):
                package.writestr(
                    str(path.relative_to(args.worktree / "daq_api/src")),
                    path.read_bytes(),
                )
        encoded = base64.b64encode(package_bytes.getvalue()).decode()
        program = (
            "import base64, pathlib, sys, tempfile\n"
            "package_dir = tempfile.TemporaryDirectory(prefix='thingdaq-sdk-')\n"
            "package_path = pathlib.Path(package_dir.name) / 'thingdone_daq.zip'\n"
            f"package_path.write_bytes(base64.b64decode({encoded!r}))\n"
            "sys.path.insert(0, str(package_path))\n"
        ) + program

    def get(endpoint):
        return request_json(args.service, endpoint)

    health = service_preflight(args.service)
    args.evidence_dir.mkdir(parents=True)

    def save(name, value):
        (args.evidence_dir / name).write_text(
            json.dumps(value, indent=2, sort_keys=True) + "\n"
        )

    save(
        "provenance.json",
        {
            "settings": settings,
            "hex_sha256": digest(firmware),
            "runner_sha256": digest(source.encode()),
            "program_sha256": digest(program.encode()),
            "service": args.service,
            "version": get("version"),
            "health": health,
            "build_id": build_id,
            "manifest_sha256": digest(manifest_bytes),
            "source": manifest["source"],
            "input_experiment": experiment,
            "profile_sequence": sequence,
            "case_sequence": list(cases or (args.case,) * len(sequence)),
            "planned_program_seconds": planned_program_seconds,
        },
    )
    (args.evidence_dir / "firmware.ino.hex").write_bytes(firmware)
    (args.evidence_dir / "build-manifest.json").write_bytes(manifest_bytes)
    (args.evidence_dir / "rig-program.py").write_text(program)
    result = submit_program(
        args.service,
        auth,
        firmware,
        program,
        args.evidence_dir,
        planned_program_seconds + 90,
    )
    summary = classify_result(result, expected_cells=len(sequence))
    save("summary.json", summary)
    details = result.get("results", {})
    if not details.get("program_success"):
        print(f"Infrastructure failure: {details.get('message')}", flush=True)
    for line in details.get("stdout", "").splitlines():
        if line.startswith("EVIDENCE ") or any(
            word in line for word in ('"fatal"', '"debug_trace"')
        ):
            print(line, flush=True)
    return 0 if summary["outcome"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
