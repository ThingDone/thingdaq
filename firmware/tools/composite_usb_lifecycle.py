"""Physical sequences run inside a single board owner's worker process."""

import json
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from thingdone_daq import ADCBlock, GPIOBlock, ThingDAQ
from thingdone_daq import usb_transport as usb
from thingdone_daq.identity import ExpectedDeviceIdentity
from thingdone_daq.models_v3 import V3Settings

from firmware.tests.rig_composite_preflight import wait_for_board
from firmware.tools.composite_usb_native_window import capture_native, read_stop_tail
from webusb import serve


def need(condition, message):
    if not condition:
        raise ValueError(message)


def short_cycle(daq, settings, log, during=None):
    """STOP even on a failed check. Compare this START's wire counts to final STATUS."""
    need(daq.configure(settings).settings == settings, "CONFIGURE echo mismatch")
    before = asdict(daq.reader_counters)
    run = daq.start()
    log["run_id"] = run
    seen = set()
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            action = None
            deadline = time.monotonic() + 40
            while True:
                item = daq.read_block(timeout=1)
                need(
                    item.run_id == run and isinstance(item, (ADCBlock, GPIOBlock)),
                    "lost or stale block during lifecycle",
                )
                seen.add("adc" if isinstance(item, ADCBlock) else "gpio")
                if during and action is None:
                    action = pool.submit(during, run)
                elif (not action or action.done()) and (
                    "gpio" in seen
                    and (int(settings.stream_mask) & 1 == 0 or "adc" in seen)
                ):
                    if action:
                        log["during_stream"] = action.result()
                    break
                need(time.monotonic() < deadline, "lifecycle observation timed out")
    finally:
        daq.stop()
    status = daq.status()
    need(
        status.run_id == run
        and status.state.name == "STOPPED"
        and not status.pending_frames,
        "STOP did not drain the observed run",
    )
    daq.validate_stream_health(status)
    log["final_status"] = asdict(status)
    after = asdict(daq.reader_counters)
    for stream in sorted(seen):
        for unit in ("items", "frames"):
            key = f"{stream}_{unit}_"
            received = after[key + "received"] - before[key + "received"]
            need(
                received == getattr(status, key + "produced")
                and received > 0
                and getattr(status, key + "dropped") == 0,
                key + "conservation",
            )
    log["errors"] = []
    read_stop_tail(daq, log)
    if "stop_tail_items" not in log:
        raise NotImplementedError("post-drain physical STOP tail unavailable")
    need(
        not log["errors"] and all(log["stop_tail_items"][s] == 0 for s in seen),
        "post-drain STOP tail or packet ownership loss",
    )


def browser_action(job, action, log=None):
    profile = os.environ.get("THINGDAQ_BROWSER_PROFILE")
    if not profile or not Path(profile).is_dir():
        raise NotImplementedError(
            "worker has no dedicated, previously granted localhost browser profile"
        )
    server = ThreadingHTTPServer(("127.0.0.1", 8000), serve.Handler)
    thread = Thread(target=server.serve_forever)
    with server:
        thread.start()
        try:
            reply = subprocess.run(
                [
                    "node",
                    str(serve.ROOT / "lifecycle-runner.cjs"),
                    action,
                    profile,
                    job["serial"],
                    job["rates_build_id"],
                ],
                capture_output=True,
                text=True,
                timeout=35,
                check=False,
            )
        except FileNotFoundError as exc:
            raise NotImplementedError("worker has no Node browser runtime") from exc
        finally:
            server.shutdown()
            thread.join()
    if log is not None and reply.stdout.strip():
        log["browser"] = json.loads(reply.stdout)
    if reply.returncode == 2:
        raise NotImplementedError(reply.stderr.strip())
    need(reply.returncode == 0, reply.stderr.strip())
    return json.loads(reply.stdout)


def lifecycle(job, board, log):
    gate = job["gate"]
    serial = job["serial"]
    expected = ExpectedDeviceIdentity(
        hardware_serial=int(serial), build_id=job["rates_build_id"]
    )
    if gate in ("host-stall", "lease-expiry", "usb-reset"):
        # Existing recovery capture includes fault, re-enumeration, diagnostics,
        # a fresh acquisition, and post-STOP reader/device reconciliation.
        capture_native(job["recovery_request"], log)
        if log.get("unavailable"):
            raise NotImplementedError(log["unavailable"])
        need(
            not log["errors"] and log["final_status"]["pending_frames"] == 0,
            str(log["errors"]),
        )
        if "stop_tail_items" not in log:
            raise NotImplementedError("post-restart GPIO STOP tail unavailable")
        need(log["stop_tail_items"]["gpio"] == 0, "GPIO tail loss after recovery")
        return
    if gate == "browser-suspension":
        log["browser"] = browser_action(job, "suspend", log)
        if not log["browser"]["accounted"]:
            raise NotImplementedError(
                "suspended page could not reconcile its last received sample to STOP"
            )
        return
    if gate == "endpoint-recovery":
        with usb.open_vendor_session(hardware_serial=serial) as session:
            import usb1

            try:
                usb._status(session.handle, usb._Request.KEEPALIVE, 0)
            except usb1.USBErrorPipe:
                log["endpoint_error"] = "EP0 STALL on stale KEEPALIVE"
            else:
                raise ValueError("stale KEEPALIVE did not stall")
            usb.renew_vendor_session(session)
            log["renewed_generation"] = session.generation

    def peer(run):
        if gate == "ownership":
            return browser_action(job, "compete")
        with ThingDAQ.open(
            board.candidate, transport="composite-cdc", expected_identity=expected
        ) as cdc:
            status = cdc.status()
            need(
                status.state.name == "RUNNING" and status.run_id == run,
                "CDC did not observe this vendor run",
            )
            return {"board": asdict(cdc.device_info), "status": asdict(status)}

    if gate == "ownership":
        # Distinguish a busy interface from a browser that never had access.
        log["browser_preflight"] = browser_action(job, "claim")
    with ThingDAQ.open(
        transport="usb", hardware_serial=serial, expected_identity=expected
    ) as daq:
        previous = None
        for index, wire in enumerate(job.get("sequence", [job["settings_hex"]])):
            settings = V3Settings.from_bytes(bytes.fromhex(wire))
            cycle = {"settings_hex": wire}
            log.setdefault("cycles", []).append(cycle)
            short_cycle(
                daq,
                settings,
                cycle,
                peer if gate in ("ownership", "cdc-coexistence") else None,
            )
            if index:
                need(
                    cycle["run_id"] == ((previous + 1) & 0xFFFFFFFF or 1),
                    "run ID reset or skipped",
                )
            previous = cycle["run_id"]


def rollback(job, log, flash_serial):
    """The adapter is supplied by a rig that holds the flash lease until return."""
    if flash_serial is None:
        raise NotImplementedError(
            "runner provides a pre-worker flash only; no owned cleanup flash"
        )
    from firmware.tools.experiment_evidence import sha256_file

    image = Path("serial/firmware.ino.hex")
    serial = job["serial"]
    need(
        sha256_file(image) == job["inputs"]["serial_hex_sha256"],
        "rollback HEX hash mismatch",
    )
    flash_serial(serial, image)
    log["flash_sha256"] = job["inputs"]["serial_hex_sha256"]
    board = wait_for_board(serial, job["serial_build_id"], False, time.monotonic() + 20)
    expected = ExpectedDeviceIdentity(
        hardware_serial=int(serial), build_id=job["serial_build_id"]
    )
    with ThingDAQ.open(board.candidate, expected_identity=expected) as daq:
        log["rollback_board"] = asdict(daq.device_info)
        short_cycle(
            daq, V3Settings.from_bytes(bytes.fromhex(job["rollback_settings_hex"])), log
        )
