"""Loss grading, matched arms and escalation rules for the stream131 comparison."""

import struct
from collections import defaultdict
from statistics import median

from thingdone_daq._generated.protocol_v3_constants import (
    SETTINGS_RESERVED_OFFSET,
    SETTINGS_STRUCT_FORMAT,
)
from thingdone_daq.models_v3 import V3Clocks

from firmware.tools.experiment_evidence import (
    ReportValidationError,
    canonical_json_text,
    validate_content_policy,
)
from firmware.tools.protocol_v3_qualification import valid_counter
from firmware.tools.stream131 import FULL
from firmware.tools.stream131_cases import fingerprint
from firmware.tools.stream131_grade import grade

METRICS = ("gpio_items_s", "wire_MB_s", "cpu_percent")
# Keys removed only for a designated contrast. Settings are decoded before matching.
CHANGES = {
    "gpio8": ("experiment", "build", "revision"),
    "zero": ("checksum", "build", "marker"),
    "rle": ("policy", "policy_code"),
    "gpio4": ("pins",),
    "flexio4": ("backend", "build", "capture"),
    "static": ("bank",),
    "pattern": ("pattern", "program"),
}


def dimensions(case):
    cell = case["cell"]
    settings = struct.unpack(
        SETTINGS_STRUCT_FORMAT, bytes.fromhex(case["settings_hex"])
    )
    if (settings[5], settings[7], settings[13]) != (
        cell["rate_profile"],
        cell["width"],
        cell["gpio_rate_hz"],
    ):
        raise ValueError("settings mismatch")
    capture = case.get("capture", {})
    return {
        "experiment": case["experiment"],
        "revision": case["branch_sha"],
        "build": case["build"]["build_id"],
        "board": case["board"],
        "cpu_hz": V3Clocks.for_profile(settings[4]).cpu_clock_hz,
        "precision": settings[10],
        "backend": capture.get("profile", {}).get("backend", "GPIO2_PSR_DMA"),
        "capture": capture.get("clock"),
        "pins": cell["width"],
        "source": cell["source"],
        "stimulus": case["stimulus"],
        "adc_hz": settings[12] if settings[0] & 1 else 0,
        "streams": cell["streams"],
        "policy": cell["codecs"],
        "checksum": cell.get("checksum_mode", "adler32"),
        "flags": case["build_flags"],
        "transport": case["transport"],
        "cpus": case["cpus"],
        "transfers": [case[k] for k in ("in_transfers", "transfer_bytes", "read_size")],
        "warmup": case["warmup"],
        "geometry": case.get("geometry"),
        "bank": cell.get("bank"),
        "pattern": case.get("pattern"),
        "program": case.get("program"),
        "wire_version": settings[3],
        "checksum_algorithm": settings[2],
        "policy_code": settings[8],
        "marker": settings[11],
        "source_id": settings[1],
        "aux": settings[6],
        "adc_policy": settings[9],
        "hz": settings[13],
        "page": settings[5],
        "seconds": case["duration"],
    }


def check_profile(raw, expected, failures, missing):
    profile = raw.get("gpio4_profile")
    if profile is None:
        missing.append("gpio4_profile")
    elif not isinstance(profile, dict):
        failures.append("gpio4_profile")
    else:
        if expected.keys() - profile.keys():
            missing.append("gpio4_profile")
        # Preserve JSON types, including integer lane numbers (False == 0).
        known = {k: v for k, v in expected.items() if k in profile}
        if canonical_json_text(profile) != canonical_json_text(known):
            failures.append("gpio4_profile")


def check_capture(case, raw, failures, missing):
    """Apply the pinned Phase 07 planner rules without importing candidate code."""
    spec = case.get("capture") or {}
    fields = ("gpio_capture_id", "gpio_capture_root_hz", "gpio_capture_compare")
    if not spec.get("profile") or set(spec.get("clock") or {}) != set(fields):
        missing.append("GPIO4 capture specification")
        return
    check_profile(raw, spec["profile"], failures, missing)

    flex = "--flexio4" in case["build_flags"]
    batch = 8 if flex else 1
    hz = case["cell"]["gpio_rate_hz"]
    if (
        spec.get("hz") != hz
        or spec.get("samples_per_request") != batch
        or spec["profile"].get("backend")
        != ("FLEXIO2_SHIFTBUF3_DMA" if flex else "GPIO2_PSR_DMA")
    ):
        failures.append("GPIO4 capture identity")

    final = raw.get("final_status") or {}
    items = final.get("gpio_items_produced")
    if valid_counter(items) and items % batch:
        failures.append("incomplete DMA word")
    statuses = [(raw.get(k) or {}).get("status") or {} for k in ("begin", "end")]
    clock = {}
    for status in [*statuses, final]:
        for key in ("gpio_shifter_overflows", "gpio_descriptor_errors"):
            if status.get(key) is None:
                missing.append(key)
            elif type(status[key]) is not int or status[key] != 0:
                failures.append(key)
        for key in fields:
            value = status.get(key)
            if value is None:
                missing.append(key)
            elif type(value) is not int or clock.setdefault(key, value) != value:
                failures.append(key)

    if len(clock) != len(fields):
        return
    if flex:
        # A shared PLL3 root can differ from the planned one. Require exact
        # divider stages, eight shifts per word and the requested sample rate.
        root = clock["gpio_capture_root_hz"]
        compare = clock["gpio_capture_compare"]
        valid = (
            clock["gpio_capture_id"] == spec["clock"]["gpio_capture_id"] == 5
            and 0 < root <= 120_000_000
            and compare >> 8 == 15
            and root == 2 * ((compare & 255) + 1) * hz
            and any(
                root * i * j == 480_000_000 for i in range(1, 9) for j in range(1, 9)
            )
        )
    else:
        valid = clock == spec["clock"] and clock["gpio_capture_id"] == 4
    if not valid:
        failures.append("GPIO4 clock readback")


def check_bank(mode, raw, failures, missing):
    """Check Phase 08 command replies separately from electrical observations."""
    request = (raw.get("request") or {}).get("bank")
    bank = raw.get("bank")
    if not isinstance(request, dict) or request.get("mode") is None:
        missing.append("bank request")
    elif request["mode"] != mode or mode not in ("control", "walk"):
        failures.append("bank mode")
    if (
        mode == "control"
        and isinstance(request, dict)
        and (
            request.get("binding") is not None or request.get("declaration") is not None
        )
    ):
        failures.append("unexpected output authorization")
    if not isinstance(bank, dict):
        missing.append("bank evidence")
        return
    drive = mode == "walk"
    count = bank.get("drive_requests")
    if count is None:
        missing.append("drive_requests")
    elif not valid_counter(count) or count != (10 if drive else 0):
        failures.append("drive_requests")
    commands = bank.get("commands")
    if not isinstance(commands, list):
        missing.append("bank commands")
        return
    names = (
        ["status", "enable", *(["write"] * 9), "status", "release", "status"]
        if drive
        else ["status"] * 3
    )
    if len(commands) < len(names):
        missing.append("bank commands")
    elif len(commands) > len(names):
        failures.append("bank sequence or release")
    # Phase 08 BankOp values. Only mutations advance the lease ticket.
    opcodes = {"status": 0, "enable": 1, "write": 2, "release": 3}
    ticket = None
    for i, (cmd, name) in enumerate(zip(commands, names)):
        if not isinstance(cmd, dict):
            missing.append("bank readback")
            continue
        current = cmd.get("ticket")
        if current is None:
            missing.append("bank ticket")
        elif (
            not valid_counter(current)
            or not 0 < current <= 0xFFFFFFFF
            or ticket is not None
            and current != ticket + (name != "status")
        ):
            failures.append("bank ticket")
        else:
            ticket = current
        expected = {
            "name": name,
            "op": opcodes[name],
            "direction": 255 if drive and 1 <= i <= 11 else 0,
            "fault": 0,
            "hold_on_stop": True,
        }
        if drive:
            expected["advertised"] = True
            if i:
                value = (0, 1, 2, 4, 8, 16, 32, 64, 128, 133)[min(i - 1, 9)]
                expected.update(requested=value, latch=value)
        if any(cmd.get(k) is None for k in (*expected, "ns", "requested", "latch")):
            missing.append("bank readback")
        elif (
            not valid_counter(cmd["ns"])
            or not cmd["ns"]
            or not valid_counter(cmd["requested"])
            or not valid_counter(cmd["latch"])
            or any(
                type(cmd[k]) is not type(v) or cmd[k] != v for k, v in expected.items()
            )
        ):
            failures.append("bank sequence or release")


def check_branch(case, raw, result):
    """Tighten the fresh grade before comparing it with the sealed verdict."""
    failures, missing = result["failures"], result["missing"]
    experiment = case["experiment"]
    if experiment == "flexio4":
        check_capture(case, raw, failures, missing)
    elif experiment == "gpio4" and case["cell"]["width"] == 4:
        check_profile(
            raw,
            {
                "pins": [10, 11, 12, 13],
                "gpio2_bits": [0, 2, 1, 3],
                "backend": "GPIO2_PSR_DMA",
                "max_samples": FULL,
                "max_encoded_sample_bytes": FULL // 2,
            },
            failures,
            missing,
        )
    elif experiment == "zero":
        mode = case["cell"].get("checksum_mode")
        marker = bytes.fromhex(case["settings_hex"])[SETTINGS_RESERVED_OFFSET]
        if (
            mode not in ("adler32", "zero")
            or ("--gpio8-zero" in case["build_flags"]) != (mode == "zero")
            or marker != (0x5A if mode == "zero" else 0)
        ):
            failures.append("checksum mode")
        if raw.get("integrity_checked") is None:
            missing.append("integrity_checked")
        elif raw["integrity_checked"] is not (mode == "adler32"):
            failures.append("integrity_checked")
    elif experiment == "static":
        check_bank(case["cell"].get("bank"), raw, failures, missing)
    elif experiment == "pattern":
        final = raw.get("final_status") or {}
        gpio = final.get("gpio_items_produced")
        adc = final.get("adc_items_produced")
        if valid_counter(gpio) and valid_counter(adc) and gpio != 4 * adc:
            failures.append("pattern input ratio")
        if case.get("pattern") == "off":
            if case.get("program") is None:
                missing.append("pattern control program")
            elif case["program"] != [0, 1, []]:
                failures.append("conflicting pattern control")
            if any(
                record.get(key)
                for record in (raw, raw.get("request") or {})
                for key in ("bank", "pattern")
            ):
                failures.append("conflicting pattern control")
    if failures or missing:
        result["delivery"] = "FAIL" if failures else "UNVERIFIED"
        result["rankable"] = False
        result["failures"] = sorted(set(failures))
        result["missing"] = sorted(set(missing))


def output_observation(row, summary, raw, reasons):
    """The sealed branches provide no verifier for physical D16–D23 traces."""
    observation = summary.get("output_observations")
    if not isinstance(observation, dict) or not observation:
        reasons.append("missing independent output observations")
    elif (
        any(
            observation.get(k) != row[k]
            for k in ("case_id", "job_id", "request_sha256")
        )
        or not valid_counter(observation.get("run_id"))
        or observation["run_id"] != raw.get("run_id")
    ):
        reasons.append("unlinked output observation")
    elif observation.get("observer") not in (
        "logic-analyzer",
        "scope",
        "protected-loopback",
    ):
        reasons.append("missing independent output observer")
    elif "expires_at" in observation:
        # Only monotonic worker times are sealed. A wall-clock expiry cannot
        # be established at capture by consulting the comparison host's clock.
        reasons.append("unverified output observation freshness")
    elif observation.get("verdict") == "FAIL":
        reasons.append("independent output observation failed")
        reason = observation.get("reason")
        if isinstance(reason, str) and reason:
            try:
                validate_content_policy(reason)
            except ReportValidationError:
                pass  # Keep private details in the sealed record.
            else:
                reasons.append(reason)
        return "FAIL"
    else:
        # A verdict string, the latch and fake-register replays cannot verify
        # electrical levels, release or playback timing.
        reasons.append("no independent physical output verifier")
    return "UNVERIFIED"


def driven_output(case, kind):
    return kind == "physical" and (
        (case["experiment"] == "static" and case["cell"].get("bank") != "control")
        or (case["experiment"] == "pattern" and case.get("pattern") != "off")
    )


def assess(row, summary=None):
    """Require a fresh Phase 02 grade for a hardware claim, including STOP and restoration."""
    case = row["case"]
    kind = row["kind"]
    reasons = list(row.get("failures", [])) + list(row.get("missing", []))
    metrics = {}
    failed = False
    delivery = cadence = pins = "UNVERIFIED"
    driven = driven_output(case, kind)
    output = "UNVERIFIED"
    if summary is not None:
        result = grade(case, summary, summary.get("reference"))
        if kind == "physical":
            evidence = summary.get("evidence") or []
            if (
                not row.get("case_id")
                or row["case_id"] != case.get("case_id")
                or summary.get("case_id", row["case_id"]) != row["case_id"]
                or not row.get("job_id")
                or summary.get("test_id") != row["job_id"]
                or not row.get("request_sha256")
                or any(
                    e.get("request_sha256") != row["request_sha256"] for e in evidence
                )
            ):
                raise ValueError("unrelated job")
            raw = evidence[0].get("raw", {}) if evidence else {}
            check_branch(case, raw, result)
            if driven:
                output = output_observation(row, summary, raw, reasons)
        # The sealed measurements and legacy fixture checks must still agree.
        # A stricter physical regrade may veto an old PASS or find additional
        # faults. Never erase a sealed failure or promote a missing measurement.
        veto = kind == "physical" and (row.get("delivery"), result["delivery"]) in {
            ("PASS", "UNVERIFIED"),
            ("PASS", "FAIL"),
            ("UNVERIFIED", "FAIL"),
        }
        for key, value in result.items():
            if veto and key in ("delivery", "rankable"):
                continue
            if (
                kind == "physical"
                and result["delivery"] != "PASS"
                and key in ("failures", "missing")
                and set(row[key]) <= set(value)
            ):
                continue
            if key == "metrics":
                if any(row[key].get(k) != v for k, v in value.items()):
                    raise ValueError("conflicting metrics")
            elif row.get(key) != value:
                raise ValueError("conflicting grade: " + key)
        if kind == "physical":
            delivery = result["delivery"]
            cadence, pins = result["cadence"], result["pin_values"]
            reasons.extend(result["failures"] + result["missing"])
            failed = "FAIL" in (delivery, output)
            if (
                delivery == "PASS"
                and result["rankable"]
                and result["recovered"]
                and (not driven or output == "PASS")
            ):
                metrics = {key: result["metrics"][key] for key in METRICS}
            elif not reasons:
                reasons.append("ineligible delivery")
    elif kind == "physical":
        reasons.append("missing sealed STOP and recovery evidence")
        if driven:
            reasons.append("missing independent output observations")
    if kind != "physical":
        reasons.append(row.get("reason") or kind)
    if case["stimulus"] == "synthetic" or case["cell"]["source"] == "synthetic":
        kind = "synthetic" if kind == "physical" else kind
        reasons.append("synthetic source")
    throttled = bool(
        row.get("metrics", {}).get("throttled_periods")
        or ((summary or {}).get("resources") or {}).get("cpu_throttled_periods")
    )
    if throttled:
        reasons.append("throttled")
    if "FAIL" in (cadence, pins):
        reasons.append("independent check failed")
        failed = kind == "physical" and summary is not None
    if reasons:
        metrics = {}
    integrity = (
        "unchecked" if case["cell"].get("checksum_mode") == "zero" else "Adler-32"
    )
    if kind == "physical" and case["experiment"] == "zero" and delivery != "PASS":
        integrity = "UNVERIFIED"
    attempt = {
        "attempt": row["attempt"],
        "case_id": row["case_id"],
        "job_id": row.get("job_id"),
        "repetition": case["repetition"],
        "kind": kind,
        "delivery": delivery,
        **({"output": output} if driven else {}),
        "throttled": throttled,
        "failed": failed,
        "exclusions": sorted(set(reasons)),
        "metrics": metrics,
        "cadence": cadence if kind == "physical" else "UNVERIFIED",
        "pin_values": pins if kind == "physical" else "UNVERIFIED",
        "integrity": integrity,
    }
    if kind == "incomplete":
        attempt.update(rankable=False, integrity="UNVERIFIED")
        for key in (
            "evidence_sha256",
            "request_sha256",
            "submission_tag",
            "receipt_sha256",
            "missing",
        ):
            if key in row:
                attempt[key] = row[key]
    return attempt


def stats(records):
    out = {}
    for key in METRICS:
        values = [r["metrics"][key] for r in records if r["metrics"]]
        if values:
            out[key] = {
                "median": median(values),
                "minimum": min(values),
                "maximum": max(values),
            }
    return out


def series(rows, summaries):
    groups = {}
    pairs = defaultdict(list)
    for row in sorted(rows, key=lambda r: (r["case_id"], r["attempt"])):
        case = row["case"]
        d = dimensions(case)
        summary = summaries.get((row["case_id"], row["attempt"]))
        a = assess(row, summary)
        physical_capture = d["experiment"] == "flexio4" and a["kind"] == "physical"
        if physical_capture:
            # A planned clock is not a readback. Only eligible attempts can
            # set the clock used to combine repeats at the same rate.
            if a["metrics"]:
                final = summary["evidence"][0]["raw"]["final_status"]
                d["capture"] = {k: final[k] for k in d["capture"]}
            else:
                d["capture"] = None
        verified = a["cadence"] == "PASS" and a["pin_values"] == "PASS"
        coverage = (
            "independent"
            if verified
            else "unstimulated"
            if case["stimulus"] == "unstimulated"
            else "unverified"
        )
        d.update(kind=a["kind"], throttled=a["throttled"], coverage=coverage)

        profile = {
            k: v for k, v in d.items() if k not in ("seconds", "hz", "page", "capture")
        }
        group = groups.setdefault(
            fingerprint(profile), {"profile": profile, "rates": {}}
        )
        rate = group["rates"].setdefault(
            d["hz"], {"page": d["page"], "clock": d["capture"], "windows": {}}
        )
        if physical_capture and rate["clock"] is None:
            rate["clock"] = d["capture"]
        if rate["page"] != d["page"] or (
            rate["clock"] != d["capture"]
            and not (physical_capture and not a["metrics"])
        ):
            raise ValueError("conflicting clock")
        window = rate["windows"].setdefault(d["seconds"], {"attempts": []})
        window["attempts"].append(a)
        if a["kind"] == "incomplete":
            continue
        contrast = "gpio8" if d["experiment"] == "control" else d["experiment"]
        arm = {
            "gpio8": d["experiment"],
            "zero": d["checksum"],
            "rle": d["policy"],
            "gpio4": d["pins"],
            "flexio4": d["backend"],
            "static": d["bank"],
            "pattern": d["pattern"],
        }[contrast]
        match = {k: v for k, v in d.items() if k not in CHANGES[contrast]}
        if contrast in ("zero", "flexio4"):
            flag = "--gpio8-zero" if contrast == "zero" else "--flexio4"
            match["flags"] = [v for v in match["flags"] if v != flag]
        pairs[contrast, fingerprint(match), case["repetition"]].append((arm, a))
    for group in groups.values():
        bounds = {
            "screened": None,
            "repeated": None,
            "confirmed_600s": None,
            "first_reproducible_failure": None,
            "next_untested": None,
        }
        for hz, rate in sorted(group["rates"].items()):
            passed = set()
            for duration, window in rate["windows"].items():
                attempts = window["attempts"]
                failures = sum(a["failed"] for a in attempts)
                window.update(
                    failures=failures,
                    excluded=sum(not a["metrics"] for a in attempts),
                    statistics=stats(attempts),
                )
                if failures >= 2 and bounds["first_reproducible_failure"] is None:
                    bounds["first_reproducible_failure"] = hz
                required = {1, 2} if duration == 60 else {1}
                if all(a["metrics"] for a in attempts) and required <= {
                    a["repetition"] for a in attempts
                }:
                    passed.add(duration)
                window["verdict"] = (
                    "PASS"
                    if duration in passed
                    else "FAIL"
                    if failures
                    else "UNVERIFIED"
                )
            if 10 in passed:
                bounds["screened"] = hz
                if 60 in passed:
                    bounds["repeated"] = hz
                    if 600 in passed:
                        bounds["confirmed_600s"] = hz
            elif bounds["next_untested"] is None and all(
                w["verdict"] == "UNVERIFIED" for w in rate["windows"].values()
            ):
                bounds["next_untested"] = hz
        group["bounds_hz"] = bounds
    matches = []
    for (contrast, _, _), arms in sorted(pairs.items()):
        if len({arm for arm, _ in arms}) < 2:
            continue
        arms.sort(key=lambda item: item[0])
        delta = None
        if len(arms) == 2 and all(a["metrics"] for _, a in arms):
            delta = {
                k: arms[1][1]["metrics"][k] - arms[0][1]["metrics"][k] for k in METRICS
            }
        matches.append(
            {
                "contrast": contrast,
                "arms": [{"arm": arm, "attempt": a["attempt"]} for arm, a in arms],
                "last_minus_first": delta,
            }
        )
    return list(groups.values()), matches
