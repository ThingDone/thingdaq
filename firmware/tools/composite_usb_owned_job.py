"""Run one frozen acquisition or lifecycle probe, then clean up under the same lease."""

import json
import platform
import time
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import thingdone_daq
from thingdone_daq import discovery, soak
from thingdone_daq._generated import protocol_constants as v1
from thingdone_daq.usb_transport import (
    UsbAccessError,
    UsbBindingUnavailable,
    UsbLibraryUnavailable,
)

from firmware.tests.rig_composite_preflight import wait_for_board
from firmware.tools import composite_usb_qualification as q
from firmware.tools.build_firmware import source_fingerprint
from firmware.tools.collect_composite_benchmark import digest, observe, write_json
from firmware.tools.composite_usb_lifecycle import lifecycle, need, rollback
from webusb import serve


def step_status(action):
    try:
        action()
    except (
        NotImplementedError,
        UsbLibraryUnavailable,
        UsbBindingUnavailable,
        UsbAccessError,
        discovery.DeviceNotFoundError,
    ) as exc:
        return 2, str(exc)
    except Exception as exc:  # noqa: BLE001 - retain both acquisition and cleanup failures
        return 1, f"{type(exc).__name__}: {exc}"
    return 0, ""


def resource_checks(req, raw):
    begin, end = raw.get("begin", {}), raw.get("end", {})
    health = raw.get("health_samples", [])
    complete = len(health) == 3 and all(health)
    final = raw.get("final_status", {})
    rss = [s.get("rss_bytes") for s in (begin, end)]
    queue = raw.get("final_reader", {}).get("block_queue_high_water")
    ready = final.get("packet_ready_high_water")
    tx = final.get("packet_transmit_high_water")
    checks = {}

    def check(step, available, passed, reason):
        checks[step] = (2 if not available else 0 if passed else 1, reason)

    # This build omits watchdog::begin(), which samples SRC_SRSR. A zeroed
    # cached cause is not a physical reset-register observation.
    causes = [x["reset_cause"] for x in health if x]
    check(
        "reset-reason",
        complete and any(causes),
        len(set(causes)) == 1,
        "boot reset register unavailable or changed",
    )
    check(
        "watchdog",
        complete,
        all(
            not x["watchdog_enabled"] and x["watchdog_timeout_ms"] == 0
            for x in health
            if x
        ),
        "unexpected watchdog configuration",
    )
    check(
        "stack-headroom",
        complete and all(x["stack_available"] for x in health if x),
        all(x["stack_min_free_bytes"] > 0 for x in health if x),
        "stack watermark unavailable or exhausted",
    )
    check(
        "heap-headroom",
        False,
        False,
        "firmware exposes the link-time heap reserve only",
    )
    check(
        "queue-bounds",
        None not in (queue, ready, tx),
        None not in (queue, ready, tx)
        and queue <= req["controls"]["native"]["max_buffered_blocks"]
        and ready <= v1.PACKET_READY_QUEUE_CAPACITY
        and tx <= v1.PACKET_TRANSMIT_QUEUE_CAPACITY,
        "queue observation unavailable or above configured capacity",
    )
    check(
        "memory-stability",
        None not in rss,
        None not in rss and rss[1] - rss[0] <= soak.MAX_RSS_GROWTH_BYTES,
        "worker RSS growth unavailable or exceeds soak limit",
    )
    return checks


def receipts(directory, req, gate, log, steps):
    def ref(name):
        return {"path": name, "sha256": q.evidence.sha256_file(directory / name)}

    write_json(directory / "transcript.json", log)
    checks = {}
    for step, (code, reason) in steps.items():
        name = step + ".json"
        write_json(
            directory / name,
            {
                "step": step,
                "gate": gate,
                "request_sha256": digest(req),
                "evidence_kind": "physical",
                "log": ref("transcript.json"),
                "argv": [
                    "python",
                    "-m",
                    "firmware.tools.composite_usb_owned_job",
                ],
                "exit_code": code,
                "unavailable": reason if code == 2 else None,
            },
        )
        checks[step] = ref(name)
    return checks


def seal(directory, req, raw):
    raw["request_sha256"] = digest(req)
    write_json(directory / "request.json", req)
    write_json(directory / "raw.json", {"sha256": digest(raw), "observation": raw})


def probe(directory, job, gate, common, log, steps):
    directory.mkdir()
    req = {
        "kind": "composite-usb-qualification-probe",
        "schema_version": 1,
        "candidate_sha256": job["candidate_sha256"],
        "request_id": job["id"] + "-" + gate,
        "evidence_kind": "physical",
        "gate": gate,
    }
    codes = [code for code, _ in steps.values()]
    raw = {
        **common,
        "checks": receipts(directory, req, gate, log, steps),
        "errors": sorted({reason for code, reason in steps.values() if code == 1}),
    }
    for name in ("flash_sha256", "rollback_board"):
        if name in log:
            raw[name] = log[name]
    seal(directory, req, raw)
    return 1 if 1 in codes else 2 if 2 in codes else 0


def inputs(job):
    sdk = Path(thingdone_daq.__file__).resolve().parent
    actual = {
        "sdk_sha256": source_fingerprint(list(sdk.rglob("*.py")), root=sdk),
        "page_sha256": source_fingerprint(
            [
                *[p for p in (serve.ROOT / "public").iterdir() if p.is_file()],
                Path(serve.__file__),
                *serve.FIXTURES.glob("*.bin"),
            ],
            root=serve.REPO,
        ),
        "configuration_sha256": {
            p: q.evidence.sha256_file(Path(p))
            for p in job["inputs"]["configuration_sha256"]
        },
        **{
            p + "_hex_sha256": q.evidence.sha256_file(Path(p, "firmware.ino.hex"))
            for p in ("rates", "serial")
        },
    }
    need(
        actual == job["inputs"]
        and q.evidence.sha256_file(q.CANDIDATE) == job["candidate_sha256"],
        "worker bundle differs from candidate",
    )
    return actual


def run_owned(job, output, flash_serial=None):
    common = {
        "inputs": inputs(job),
        "started_utc_ns": time.time_ns(),
        "host": {"host_id": platform.node(), "platform": platform.system()},
    }
    board = None
    log = {"errors": []}
    codes = []

    def acquire():
        nonlocal board
        try:
            board = wait_for_board(
                job["serial"], job["rates_build_id"], True, time.monotonic() + 20
            )
        except TimeoutError as exc:
            raise NotImplementedError(str(exc)) from exc
        common["board"] = asdict(board.info)
        if job["gate"] != "endurance":
            lifecycle(job, board, log)
            return
        req = {**job["request"], "platform": platform.system()}
        need(
            req["collector_sha256"] == q.collector_fingerprint(),
            "worker collector differs from request",
        )
        raw = observe(req, SimpleNamespace(browser_profile=None))
        window = output / "window"
        window.mkdir()
        for name in ("context", "reference"):
            if req[name + "_sha256"]:
                (window / (name + ".json")).write_bytes(
                    Path(name + ".json").read_bytes()
                )
        steps = resource_checks(req, raw)
        evidence = {
            k: raw.get(k)
            for k in (
                "begin",
                "end",
                "final_status",
                "final_reader",
                "health_samples",
                "diagnostics_unavailable",
                "stop_tail_items",
            )
        }
        raw.update(
            inputs=common["inputs"],
            runtime_resources=receipts(
                window, req, "runtime-resources", evidence, steps
            ),
        )
        seal(window, req, raw)
        codes.append(
            probe(
                output / "resources", job, "runtime-resources", common, evidence, steps
            )
        )
        # Recompute the qualification verdict using the uploaded observations.
        report = q.aggregate([window])
        key = q.matrix_key(
            req["platform"],
            "native-vendor",
            req["case"]["gpio_width_bits"],
            req["case"]["streams"],
            req["case"]["workload"],
            req["case"]["gpio_sample_rate_hz"],
        )
        grade = (report["cells"] | report["additional_cells"])[key]
        codes.append({"passed": 0, "unverified": 2, "failed": 1}[grade["status"]])

    def cleanup():
        if board is None:
            raise NotImplementedError("candidate board identity was never acquired")
        rollback(job, cleanup_log, flash_serial)

    cleanup_log = {}
    try:
        verdict = step_status(acquire)
        if job["gate"] != "endurance":
            steps = dict.fromkeys(q.PROBES[job["gate"]].split(), verdict)
            codes.append(
                probe(output / "lifecycle", job, job["gate"], common, log, steps)
            )
        elif not (output / "window/raw.json").exists():
            # Enumeration and setup failures still produce a gradeable cell.
            window = output / "window"
            window.mkdir(exist_ok=True)
            req = {**job["request"], "platform": platform.system()}
            seal(
                window,
                req,
                {
                    **common,
                    "errors": [verdict[1]] if verdict[0] == 1 else [],
                    "unavailable": verdict[1] if verdict[0] == 2 else None,
                },
            )
        codes.append(verdict[0])
    finally:
        verdict = step_status(cleanup)
        steps = dict.fromkeys(q.PROBES["serial-rollback"].split(), verdict)
        codes.append(
            probe(
                output / "rollback", job, "serial-rollback", common, cleanup_log, steps
            )
        )
    return 1 if 1 in codes else 2 if 2 in codes else 0


def main():
    job = json.loads(Path("job.json").read_bytes())
    output = Path("observations")
    output.mkdir()
    code = run_owned(job, output)
    files = {
        p.relative_to(output).as_posix(): p.read_text()
        for p in sorted(output.rglob("*.json"))
    }
    print(
        "EVIDENCE "
        + json.dumps(
            {
                "request_sha256": digest(job),
                "files": files,
                "result": {0: "PASS", 1: "FAIL", 2: "UNVERIFIED"}[code],
            }
        ),
        flush=True,
    )
    return code


if __name__ == "__main__":
    raise SystemExit(main())
