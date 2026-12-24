"""Native matched-source benchmark worker; runs only within an owned rig job."""

import hashlib
import json
import platform
import signal
import sys
import time
import traceback
from contextlib import contextmanager
from dataclasses import asdict, replace
from pathlib import Path

from thingdone_daq._generated import protocol_v2_constants as v2
from thingdone_daq._generated import protocol_v3_constants as v3
from thingdone_daq.models_v3 import V3Settings

from firmware.tools.composite_usb_native_window import (
    capture_native,
    legacy_observation,
)
from firmware.tools.rig_board_adapter import discovery_scope, flash_serial


def container_limits():
    """Retain quotas and throttling so host limits are visible in comparisons."""
    result = {}
    for name in ("cpu.max", "cpu.stat", "memory.max", "memory.current"):
        try:
            result[name] = (Path("/sys/fs/cgroup") / name).read_text().strip()
        except OSError:
            result[name] = None
    return result


@contextmanager
def trace_leg(daq, leg):
    """Record matched responses before the SDK turns a refusal into an exception."""
    reader = daq.reader
    request = reader.request
    responses = leg["responses"] = []
    leg["start_attempts"] = 0

    def traced(kind, *args, **kwargs):
        if kwargs.get("protocol_version") != 3:
            return request(kind, *args, **kwargs)
        if kind == v3.CommandKind.START:
            leg["start_attempts"] += 1
        entry = {"command": kind.name, "time_ns": time.monotonic_ns()}
        if len(responses) < 32:
            responses.append(entry)
        else:
            leg["trace_truncated"] = True
        try:
            reply = request(kind, *args, **kwargs)
        except Exception as exc:
            entry.update(request_id=getattr(exc, "request_id", None), error=str(exc))
            raise
        entry.update(
            request_id=reply.request_id,
            run_id=reply.run_id,
            error_code=int(reply.error_code),
        )
        if kind in (
            v3.CommandKind.START,
            v3.CommandKind.CONFIGURE,
            v3.CommandKind.GET_SETTINGS,
            v3.CommandKind.STOP,
        ):
            entry["response_hex"] = reply.to_bytes().hex()
        return reply

    reader.request = traced
    try:
        yield
    except Exception:
        # One bounded diagnostic sample per command, before close can issue STOP.
        for name in ("status", "get_carrier"):
            try:
                value = getattr(daq, name)()
                leg[name] = asdict(value) if value is not None else None
            except Exception as exc:  # noqa: BLE001 - preserve original failure
                leg[name + "_error"] = str(exc)
        try:
            status = legacy_observation(daq, v2.FrameKind.GET_STATUS_REQUEST, leg)
            if status is not None:
                leg["start_counters"] = {
                    name: getattr(status, name)
                    for name in (
                        "adc_start_errors",
                        "adc_resource_conflicts",
                        "gpio_start_errors",
                        "gpio_resource_conflicts",
                    )
                }
        except Exception as exc:  # noqa: BLE001 - preserve original failure
            leg["start_counters_error"] = str(exc)
        raise
    finally:
        del reader.request


def case_settings(case):
    rate = {}
    if "rate_profile" in case:
        rate = {
            "rate_profile": v3.RateProfile(case["rate_profile"]),
            "gpio_sample_rate_hz": case["gpio_rate_hz"],
        }
    return replace(
        V3Settings.defaults(),
        **rate,
        stream_mask=(v3.StreamMask.ADC | v3.StreamMask.GPIO)
        if case["streams"] == "combined"
        else {"gpio": v3.StreamMask.GPIO, "adc": v3.StreamMask.ADC}[case["streams"]],
        source=v3.Source.SYNTHETIC
        if case["source"] == "synthetic"
        else v3.Source.HARDWARE,
        gpio_width_bits=case["width"],
        aux_bank_mode=v3.AuxBankMode.INPUT
        if case["width"] == 16
        else v3.AuxBankMode.DISABLED,
        gpio_policy=v3.GpioPolicy.RAW
        if case["codecs"] == "raw"
        else v3.GpioPolicy.RLE_AUTO,
        adc_policy=case.get(
            "adc_policy",
            v3.AdcPolicy.RAW
            if case["codecs"] == "raw" or case.get("rate_profile") in (6, 7)
            else v3.AdcPolicy.PACK12,
        ),
    )


def capture_request(request, case):
    settings = case_settings(case)
    req = {
        "simulate": False,
        "hardware_serial": request["hardware_serial"],
        "transport": request["transport"],
        "build": {"build_id": request["build_id"]},
        "case": {"v3_settings_hex": settings.to_bytes().hex()},
        "controls": {
            "native": {
                "read_size": 65536,
                "max_buffered_blocks": 64,
                "max_buffered_events": 32,
                "max_pending_requests": 8,
                "strict": False,
            },
            "vendor": {
                "in_transfers": request["in_transfers"],
                "transfer_bytes": request["transfer_bytes"],
            },
            "common": {"status_interval_ms": 1000},
        },
        "context": {},
        "warmup_seconds": request["warmup"],
        "duration": request["duration"],
        "owned_recovery": True,
    }
    if "rate_profile" in case:
        req["case"]["sweep"] = (
            True  # Fetch and verify the exact rate page before CONFIGURE.
        )
    if "campaign" in request:
        from firmware.tools.composite_usb_workloads import RECOVERY

        opts = request["campaign"]
        if request["duration"] == 600:
            req["qualification_role"] = "endurance"
        req["case"].update(required_mbps=480, rate_profile=int(settings.rate_profile))
        if opts["mode"] in RECOVERY:
            req["case"]["workload"] = opts["mode"]
        for key in ("bank", "capture"):
            if key in opts:
                req[key] = opts[key]
        if "reference" in opts:
            req["reference_patterns"] = opts["reference"][
                "periodic_words_from_sample_zero"
            ]
    if case.get("pressure"):
        req["case"].update(workload="read-pause", required_mbps=480)
    elif case.get("capacity"):
        req["case"].update(workload="capacity", required_mbps=480)
    return req


def browser_cdc_status(request):
    """Probe only the assigned composite CDC function while WebUSB owns bulk."""
    from thingdone_daq import ThingDAQ
    from thingdone_daq.identity import ExpectedDeviceIdentity

    from firmware.tests.rig_composite_preflight import wait_for_board

    if request["campaign"]["mode"] != "webusb":
        raise ValueError("CDC probe requires a WebUSB campaign")
    serial, build = request["hardware_serial"], request["build_id"]
    with discovery_scope(serial):
        found = wait_for_board(serial, build, True, time.monotonic() + 3)
        expected = ExpectedDeviceIdentity(hardware_serial=int(serial), build_id=build)
        with ThingDAQ.open(
            found.candidate, transport="composite-cdc", expected_identity=expected
        ) as cdc:
            info = cdc.device_info
            return {
                "hardware_serial": info.hardware_serial,
                "build_id": info.build_id,
                "simulated": info.simulated,
                "status": asdict(cdc.status()),
            }


def measure(request, case):
    req = capture_request(request, case)
    raw = {"errors": [], "request": req, "container_before": container_limits()}
    try:
        if request.get("campaign", {}).get("mode") == "webusb":
            from types import SimpleNamespace

            from thingdone_daq import usb_transport

            from firmware.tools.collect_composite_benchmark import collect_browser
            from webusb import serve

            browser = request["campaign"]["browser"]
            port = browser["port"]
            req.update(
                webusb_release=True,
                condition={"display": False},
                page_sha256=serve.provenance()["source_sha256"],
                diagnostic_request={
                    "code": int(usb_transport._Request.DIAGNOSTICS),
                    "bytes": usb_transport._DIAGNOSTICS.size,
                },
                browser_origin=f"http://localhost:{port}",
                reference_patterns={},
            )
            req["controls"]["browser"] = {"display_poll_interval_ms_when_enabled": 1000}
            raw.update(
                collect_browser(
                    req,
                    SimpleNamespace(
                        browser_profile=Path(browser["profile"]), browser_port=port
                    ),
                )
            )
        else:
            capture_native(req, raw)
    except Exception as exc:  # noqa: BLE001 - retain each failed hardware cell
        raw["errors"].append(f"{type(exc).__name__}: {exc}")
        # The SDK reader retains the backend exception separately from __cause__.
        cause = getattr(exc, "cause", None)
        if isinstance(cause, BaseException):
            raw["reader_cause"] = f"{type(cause).__name__}: {cause}"
        raw["traceback"] = traceback.format_exc()
    raw["container_after"] = container_limits()
    # A disconnect during STOP can leave both snapshots on a failed capture.
    if req.get("webusb_release") or raw["errors"]:
        return raw
    if "begin" in raw and "end" in raw:
        begin, end = raw["begin"], raw["end"]
        seconds = (end["time_ns"] - begin["time_ns"]) / 1e9
        if seconds <= 0:
            raw["errors"].append("nonpositive measurement interval")
            return raw
        raw["metrics"] = {
            "measured_seconds": seconds,
            "wire_MB_s": (end["wire_bytes"] - begin["wire_bytes"]) / seconds / 1e6,
            "decoded_MB_s": (end["decoded_bytes"] - begin["decoded_bytes"])
            / seconds
            / 1e6,
            "host_cpu_percent_one_core": (end["cpu_ns"] - begin["cpu_ns"])
            / (seconds * 1e9)
            * 100,
            "rss_growth_bytes": end["rss_bytes"] - begin["rss_bytes"]
            if None not in (end["rss_bytes"], begin["rss_bytes"])
            else None,
        }
        if raw["metrics"]["wire_MB_s"] <= 0 or raw["metrics"]["decoded_MB_s"] <= 0:
            raw["errors"].append("empty or regressing measurement counters")
        if "rate_profile" in case and case["streams"] != "adc":
            samples = (
                end["streams"]["gpio"]["items"] - begin["streams"]["gpio"]["items"]
            )
            measured_hz = samples / seconds
            raw["metrics"]["gpio_samples_per_second"] = measured_hz
            if abs(measured_hz / case["gpio_rate_hz"] - 1) > 0.01:
                raw["errors"].append("received GPIO sample rate outside 1% of request")
            for counter in (
                "gpio_hardware_errors",
                "gpio_raw_invariant_errors",
                "transport_errors",
            ):
                if raw.get("final_status", {}).get(counter):
                    raw["errors"].append(f"{counter} reported during capture")
        if seconds < request["duration"]:
            raw["errors"].append("incomplete measurement window")
    return raw


def measure_transition(request, case, *, peer=None):
    from firmware.tools.native_transitions import transition_cases, transition_cell
    from firmware.tools.release140_cases import settings_for
    from firmware.tools.release140_grade import grade_transition_leg

    if case not in transition_cases() or request["transport"] not in ("serial", "usb"):
        raise ValueError("invalid transition")
    cells = [transition_cell(name) for name in case["transition"]]
    req = capture_request(request, cells[0])
    req.update(duration=1, warmup_seconds=0)
    if peer is not None:
        req.update(simulate=True, hardware_serial=peer.info().hardware_serial)
    raw = {"errors": [], "legs": [], "simulated": peer is not None}

    def run_pair(daq, window):
        previous = daq.status().run_id
        for role, cell in zip(("source", "destination"), cells, strict=True):
            settings = settings_for(cell)
            leg = {
                "role": role,
                "cell": cell,
                "settings_hex": settings.to_bytes().hex(),
                "errors": [],
            }
            raw["legs"].append(leg)
            with trace_leg(daq, leg):
                window(daq, settings, leg)
            grade_transition_leg(cell, leg, peer is not None, req["controls"])
            if leg["run_id"] != ((previous + 1) & 0xFFFFFFFF or 1):
                leg["errors"].append("unexpected run ID")
            if leg["errors"]:
                raw["errors"].append(role + " failed")
                return
            previous = leg["run_id"]

    try:
        capture_native(req, raw, transition=run_pair, peer=peer)
    except Exception as exc:  # noqa: BLE001 - preserve failed leg and primary error
        message = f"{type(exc).__name__}: {exc}"
        raw["errors"].append(message)
        if raw["legs"]:
            raw["legs"][-1]["errors"].append(message)
        raw["traceback"] = traceback.format_exc()
    return raw


def measure_cases(request, wire):
    failed = False
    for case in request["cases"]:
        started = time.time_ns()
        if "transition" in case:
            raw = measure_transition(request, case)
            okay = len(raw["legs"]) == 2 and not raw["errors"]
        else:
            raw = measure(request, case)
            if request.get("campaign", {}).get("mode") == "webusb":
                complete = raw.get("transport_closed") is True and all(
                    raw.get(k)
                    for k in (
                        "begin",
                        "end",
                        "stop_response",
                        "final_status",
                        "final_loss",
                        "final_reader",
                        "final_decoded",
                        "cdc",
                        "landing_descriptor_hex",
                        "final_owner",
                        "rediscovery",
                    )
                )
            else:
                complete = "metrics" in raw
            okay = not raw["errors"] and complete and not raw.get("unavailable")
        failed |= not okay
        print(
            "EVIDENCE "
            + json.dumps(
                {
                    "result": "PASS" if okay else "FAIL",
                    "kind": "native-usb-benchmark",
                    "request_sha256": hashlib.sha256(wire).hexdigest(),
                    "case": case,
                    "host": {
                        "system": platform.system(),
                        "kernel": platform.release(),
                        "python": platform.python_version(),
                        "machine": platform.machine(),
                    },
                    "evidence_kind": "physical",
                    "started_utc_ns": started,
                    "raw": raw,
                }
            ),
            flush=True,
        )
    return int(failed)


def restore_serial(request):
    from firmware.tests.rig_composite_preflight import wait_for_board

    image = Path("serial/firmware.ino.hex")
    if hashlib.sha256(image.read_bytes()).hexdigest() != request["serial_hex_sha256"]:
        raise ValueError("rollback HEX hash mismatch")
    state = flash_serial(request["hardware_serial"], image)
    found = wait_for_board(
        request["hardware_serial"],
        request["serial_build_id"],
        False,
        time.monotonic() + 20,
    )
    return {
        "result": "PASS",
        "board": state,
        "cdc_port": found.port,
        "build_id": found.info.build_id,
        "info_serial": str(found.hardware_serial),
        "hex_sha256": request["serial_hex_sha256"],
    }


class RestorationDeadline(BaseException):
    """Escape per-cell exception handlers in time to restore Serial."""


@contextmanager
def measurement_budget(request):
    if "campaign" not in request:
        yield
        return

    def expired(*_):
        raise RestorationDeadline("measurement exhausted its allocation")

    seconds = request["campaign"]["budget"] - 180
    if not 0 < seconds <= 670:
        raise ValueError("missing rollback reserve")
    previous = signal.signal(signal.SIGALRM, expired)
    try:
        signal.setitimer(signal.ITIMER_REAL, seconds)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def main():
    wire = Path("request.json").read_bytes()
    request = json.loads(wire)
    with discovery_scope(request["hardware_serial"]):
        failed = True
        try:
            for name, expected in request["bundle_sha256"].items():
                if hashlib.sha256(Path(name).read_bytes()).hexdigest() != expected:
                    raise ValueError(f"bundle hash mismatch: {name}")
            if (
                "campaign" in request
                and time.time() + request["campaign"]["budget"]
                >= request["campaign"]["expires_at"]
            ):
                raise ValueError("authorization expired in queue")
            with measurement_budget(request):
                failed = bool(measure_cases(request, wire))
        finally:
            # capture_native's context managers have released CDC/libusb ownership.
            try:
                rollback = restore_serial(request)
            except Exception as exc:  # noqa: BLE001 - retain cleanup failures
                rollback = {
                    "result": "FAIL",
                    "error": str(exc),
                    "traceback": traceback.format_exc(),
                }
                failed = True
            print("ROLLBACK " + json.dumps(rollback), flush=True)
    return int(failed)


if __name__ == "__main__":
    if sys.argv[1:] == ["--cdc-status"]:
        print(
            json.dumps(
                browser_cdc_status(json.loads(Path("request.json").read_bytes()))
            )
        )
        raise SystemExit(0)
    raise SystemExit(main())
