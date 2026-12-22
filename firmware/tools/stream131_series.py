"""Loss grading, matched arms and escalation rules for the stream131 comparison."""

import struct
from collections import defaultdict
from statistics import median

from thingdone_daq._generated.protocol_v3_constants import SETTINGS_STRUCT_FORMAT
from thingdone_daq.models_v3 import V3Clocks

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


def assess(row, summary=None):
    """Require a fresh Phase 02 grade for a hardware claim, including STOP and restoration."""
    case = row["case"]
    kind = row["kind"]
    reasons = list(row.get("failures", [])) + list(row.get("missing", []))
    metrics = {}
    failed = False
    delivery = cadence = pins = "UNVERIFIED"
    if summary is not None:
        result = grade(case, summary, summary.get("reference"))
        # The sealed measurements and legacy fixture checks must still agree.
        # A stricter regrade can veto an old physical PASS without discarding
        # the rest of the comparison or rewriting the original record.
        veto = (
            kind == "physical"
            and row.get("delivery") == "PASS"
            and result["delivery"] != "PASS"
        )
        for key, value in result.items():
            if veto and key in ("delivery", "rankable", "missing", "failures"):
                continue
            if key == "metrics":
                if any(row[key].get(k) != v for k, v in value.items()):
                    raise ValueError("conflicting metrics")
            elif row.get(key) != value:
                raise ValueError("conflicting grade: " + key)
        if kind == "physical":
            if (
                not row.get("job_id")
                or summary.get("test_id") != row["job_id"]
                or not row.get("request_sha256")
                or any(
                    e.get("request_sha256") != row["request_sha256"]
                    for e in summary["evidence"]
                )
            ):
                raise ValueError("unrelated job")
            delivery = result["delivery"]
            failed = delivery == "FAIL"
            cadence, pins = result["cadence"], result["pin_values"]
            reasons.extend(result["failures"] + result["missing"])
            if delivery == "PASS" and result["rankable"] and result["recovered"]:
                metrics = {key: result["metrics"][key] for key in METRICS}
            elif not reasons:
                reasons.append("ineligible delivery")
    elif kind == "physical":
        reasons.append("missing sealed STOP and recovery evidence")
    if (
        kind == "physical"
        and case["experiment"] in ("static", "pattern")
        and (not summary or not summary.get("output_observations"))
    ):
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
    return {
        "attempt": row["attempt"],
        "case_id": row["case_id"],
        "job_id": row.get("job_id"),
        "repetition": case["repetition"],
        "kind": kind,
        "delivery": delivery,
        "throttled": throttled,
        "failed": failed,
        "exclusions": sorted(set(reasons)),
        "metrics": metrics,
        "cadence": cadence if kind == "physical" else "UNVERIFIED",
        "pin_values": pins if kind == "physical" else "UNVERIFIED",
        "integrity": "unchecked"
        if case["cell"].get("checksum_mode") == "zero"
        else "Adler-32",
    }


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
        a = assess(row, summaries.get((row["case_id"], row["attempt"])))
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
        if (rate["page"], rate["clock"]) != (d["page"], d["capture"]):
            raise ValueError("conflicting clock")
        window = rate["windows"].setdefault(d["seconds"], {"attempts": []})
        window["attempts"].append(a)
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
