"""Loss grading, matched arms and escalation rules for the release bench."""

import struct
from collections import defaultdict
from statistics import median

from thingdone_daq._generated.protocol_v3_constants import (
    SETTINGS_STRUCT_FORMAT,
)
from thingdone_daq.models_v3 import V3Clocks

from firmware.tools.experiment_evidence import canonical_json_text
from firmware.tools.protocol_v3_qualification import valid_counter
from firmware.tools.release140_cases import check_request, fingerprint
from firmware.tools.release140_grade import grade
from firmware.tools.release140_replay import FULL

METRICS = ("gpio_items_s", "wire_MB_s", "cpu_percent")
# Keys removed only for a designated contrast. Settings are decoded before matching.
CHANGES = {
    "gpio8": ("experiment", "build", "revision", "image", "manifest"),
    "rle": ("policy", "policy_code"),
    "gpio4": ("pins",),
    "flexio4": ("backend", "build", "capture", "image", "manifest"),
    "static": ("bank",),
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
        "stage": case.get("stage"),
        "recovery": case.get("recovery"),
        "revision": case["build"]["git_commit"],
        "build": case["build"]["build_id"],
        "board": case["board"],
        "image": case["build"]["hex_sha256"],
        "manifest": case["build"]["manifest_sha256"],
        "sdk": case.get("sdk_tree"),
        "worker": case.get("worker_blob"),
        "cpu_hz": V3Clocks.for_profile(settings[4]).cpu_clock_hz,
        "precision": settings[10],
        "backend": capture.get("profile", {}).get("backend", "GPIO2_PSR_DMA"),
        "capture": capture.get("clock"),
        "pins": cell["width"],
        "source": cell["source"],
        "stimulus": case["stimulus"],
        "fixture": case.get("options", {}).get("reference", {}).get("fixture_id"),
        "pattern": fingerprint(
            case.get("options", {})
            .get("reference", {})
            .get("periodic_words_from_sample_zero")
        ),
        "service": case.get("service"),
        "adc_hz": settings[12] if settings[0] & 1 else 0,
        "streams": cell["streams"],
        "policy": cell["codecs"],
        "checksum": "adler32",
        "flags": case["build_flags"],
        "transport": case["transport"],
        "cpus": case["cpus"],
        "transfers": [case[k] for k in ("in_transfers", "transfer_bytes", "read_size")],
        "warmup": case["warmup"],
        "geometry": case.get("geometry"),
        "bank": cell.get("bank"),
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
    """Apply the FlexIO clock and DMA constraints."""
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


def check_observations(case, raw, result):
    """Tighten the fresh grade before comparing it with the sealed verdict."""
    failures, missing = result["failures"], result["missing"]
    experiment = case["experiment"]
    output = "UNVERIFIED"
    if experiment == "static":
        # grade() has already checked the scope record against this request and run.
        outputs = result["metrics"]["outputs"]
        if "FAIL" in outputs.values():
            output = "FAIL"
            failures.append("output observation failed")
        elif case["cell"]["bank"] == "walk":
            if outputs["levels"] == outputs["high_impedance"] == "PASS":
                output = "PASS"
            else:
                missing.append("output observation")
    elif experiment == "flexio4":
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
    if failures or missing:
        result["delivery"] = "FAIL" if failures else "UNVERIFIED"
        result["rankable"] = False
        result["failures"] = sorted(set(failures))
        result["missing"] = sorted(set(missing))
    return output


def driven_output(case, kind):
    return kind == "physical" and (
        case["experiment"] == "static" and case["cell"].get("bank") != "control"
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
    if kind == "physical" and row.get("case_id") != fingerprint(
        {k: v for k, v in case.items() if k != "case_id"}
    ):
        raise ValueError("changed case")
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
            check_request(case, row, summary)
            raw = evidence[0].get("raw", {}) if evidence else {}
            output = check_observations(case, raw, result)
        # A fresh check can veto a sealed PASS, never upgrade a failure
        # or turn an incomplete attempt into a measurement.
        if kind == "physical":
            verdicts = ("PASS", "UNVERIFIED", "FAIL")
            delivery = max(row["delivery"], result["delivery"], key=verdicts.index)
            if delivery == "PASS":
                for key in ("metrics", "totals", "recovered", "cadence", "pin_values"):
                    if row.get(key) != result[key]:
                        raise ValueError("conflicting " + key)
            cadence, pins = result["cadence"], result["pin_values"]
            reasons.extend(result["failures"] + result["missing"])
            failed = "FAIL" in (delivery, output)
            comparable = row.get("rankable") is True or (
                case["experiment"] == "static" and row.get("static_comparable") is True
            )
            if (
                delivery == "PASS"
                and comparable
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
        "integrity": "Adler-32",
    }
    if kind == "incomplete":
        attempt.update(rankable=False, integrity="UNVERIFIED")
    if kind in ("incomplete", "physical"):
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
    seen_attempts = set()
    jobs = set()
    tags = set()
    groups = {}
    pairs = defaultdict(list)
    # Count histories before exclusions split throttled or unreferenced
    # attempts into separate reporting groups.
    histories = defaultdict(list)
    for row in sorted(rows, key=lambda r: (r["case_id"], r["attempt"])):
        case = row["case"]
        identity = row["case_id"], row["attempt"]
        if identity in seen_attempts:
            raise ValueError("duplicate attempt")
        seen_attempts.add(identity)
        if row.get("job_id"):
            if row["job_id"] in jobs:
                raise ValueError("duplicate job")
            jobs.add(row["job_id"])
        if row.get("submission_tag"):
            if row["submission_tag"] in tags:
                raise ValueError("duplicate submission")
            tags.add(row["submission_tag"])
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
        history = fingerprint(
            {k: v for k, v in d.items() if k not in ("seconds", "capture")}
        )
        if d["seconds"] in (10, 60):
            histories[history].append((d["seconds"], case["repetition"]))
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
            d["hz"],
            {
                "page": d["page"],
                "clock": d["capture"],
                "windows": {},
                "independent_repeated": False,
                "history": history,
            },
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
            "rle": d["policy"],
            "gpio4": d["pins"],
            "flexio4": d["backend"],
            "static": d["bank"],
        }.get(contrast)
        if contrast not in CHANGES:
            continue
        match = {k: v for k, v in d.items() if k not in CHANGES[contrast]}
        if contrast == "flexio4":
            match["flags"] = [v for v in match["flags"] if v != "--flexio4"]
        pairs[contrast, fingerprint(match), case["repetition"]].append((arm, a))
    for group in groups.values():
        bounds = {
            "screened": None,
            "repeated": None,
            "independent_repeated": None,
            "confirmed_600s": None,
            "first_reproducible_failure": None,
            "next_untested": None,
        }
        for hz, rate in sorted(group["rates"].items()):
            history = histories[rate.pop("history")]
            passed = set()
            for duration, window in rate["windows"].items():
                attempts = window["attempts"]
                failures = sum(a["failed"] for a in attempts)
                window.update(
                    failures=failures,
                    excluded=sum(not a["metrics"] for a in attempts),
                    statistics=stats(attempts),
                )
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
            # Static windows measure delivery under output load at a fixed rate.
            # Neither success nor failure establishes an input-rate bound.
            if group["profile"]["experiment"] == "static":
                continue
            if bounds["first_reproducible_failure"] is None and any(
                w["failures"] >= 2 for w in rate["windows"].values()
            ):
                bounds["first_reproducible_failure"] = hz
            if 10 in passed:
                bounds["screened"] = hz
                if 60 in passed:
                    bounds["repeated"] = hz
                    profile = group["profile"]
                    if (
                        profile["kind"] == "physical"
                        and profile["coverage"] == "independent"
                        and not profile["throttled"]
                        and sorted(history) == [(10, 1), (60, 1), (60, 2)]
                    ):
                        rate["independent_repeated"] = True
                        bounds["independent_repeated"] = hz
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


def best_repeatable_hz(groups):
    """Select the highest trial rate shared by all required stimuli per mode."""
    rates = defaultdict(set)
    for group in groups:
        profile = group["profile"]
        if profile["stage"] != "trial":
            continue
        key = profile["experiment"], profile["policy"], profile["stimulus"]
        # JSON reports store rate keys as strings.
        rates[key].update(
            int(hz)
            for hz, rate in group["rates"].items()
            if rate["independent_repeated"] is True
        )

    eligible = {
        "gpio2_packed": rates["gpio4", "raw", "counter"],
        "flexio4": rates["flexio4", "raw", "counter"],
    }
    for policy, mode in (("raw", "gpio8_raw"), ("compressed", "gpio8_rle_auto")):
        eligible[mode] = (
            rates["rle", policy, "walking"] & rates["rle", policy, "counter"]
        )
    return {mode: max(values) for mode, values in eligible.items() if values}
