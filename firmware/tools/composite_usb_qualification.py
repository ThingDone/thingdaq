"""Grade sealed qualification probes and benchmark windows against the frozen candidate.

Usage: python -m firmware.tools.composite_usb_qualification [run-directory ...]
Each directory uses collect_composite_benchmark's request.json and sealed raw.json.
A qualification probe names a plan gate; a benchmark request names its platform.
Both carry candidate_sha256. Each raw probe links checks[step] to a hashed JSON
receipt with gate, step, evidence_kind, request_sha256, argv, exit_code and a
path/sha256 log reference. A command can report multiple independently checked
steps. raw.inputs identifies the observed artifacts (see probe_inputs), and
physical probes retain board INFO. Exit 2 with a reason denotes an unavailable
step. Physical windows additionally require a post-drain reader snapshot,
per-stream stop_tail_items and foreground visibility for browser acquisition. Window sidecars context.json/reference.json
are the immutable inputs used by the collector. No evidence client is executed.
"""

import argparse
import itertools
import json
import re
from collections import defaultdict
from datetime import UTC, datetime
from math import isfinite
from pathlib import Path
from statistics import fmean

from thingdone_daq.models_v3 import V3Rate, V3Settings

from firmware.tools import experiment_evidence as evidence
from firmware.tools.collect_composite_benchmark import (
    collector_fingerprint,
    digest,
    load_run,
)
from firmware.tools.composite_usb_benchmark import (
    checkpoint_path,
    make_plan,
    pinned_input,
)
from firmware.tools.composite_usb_candidate import CANDIDATE
from firmware.tools.composite_usb_rate_sweep import (
    capture_checks,
    rate_sweeps,
    reference_patterns,
)
from firmware.tools.composite_usb_window_report import normalize
from firmware.tools.composite_usb_workloads import pin_precondition

# Each entry is an independently executed check. Save its argv, exit code and log.
# A single successful command cannot implicitly qualify a whole platform or suite.
PROBES = {
    "python": "sdk-tests firmware-tests typecheck lint",
    "portable-firmware": "portable-tests",
    "generated-protocol": "regeneration-check",
    "sdk-package": "wheel-serial wheel-usb wheel-fake sdist-serial sdist-usb sdist-fake",
    "browser": "node-tests headless-acquisition reconnect export",
    "deterministic-build": "fresh-composite fresh-serial compare-artifacts compare-descriptors",
    "descriptors": "fs hs qualifier bos url winusb-interface-2 cdc-interfaces",
    "resources": "dma-placement sram-headroom queue-bounds irq-stack",
    "capabilities": "composite-default serial-default opt-in-rates reject-unsupported",
    "windows-binding": "inbox-winusb-mi02 usbser-mi00 vendor-claim cdc-status release",
    "linux-binding": "unprivileged-claim cdc-acm cdc-status release",
    "full-speed": "enumerate-12mbps bulk-64 claim control-exchange",
    "high-speed": "enumerate-480mbps bulk-512 claim acquisition",
    "cdc-coexistence": "vendor-stream cdc-identity cdc-status owner-continuity frame-continuity",
    "runtime-resources": "reset-reason watchdog stack-headroom heap-headroom queue-bounds memory-stability",
    "repeat-lifecycle": "repeat-configure-start-stop per-stream-drain",
    "ownership": "competing-claim original-owner-recovery",
    "host-stall": "pause-reads reconcile-loss stop-drain restart",
    "lease-expiry": "terminate-owner lease-expired reclaim restart",
    "usb-reset": "owned-reset reenumerate-same-serial restart",
    "endpoint-recovery": "inject-endpoint-error observe-error recover-acquisition",
    "browser-suspension": "suspend resume account-loss cleanup reconnect",
    "serial-rollback": "owned-cleanup flash-frozen-serial reacquire-serial identity acquisition stop-drain",
}
DERIVED = {"matched-benefit", "timing-and-values", "endurance"}
# Higher retention is better; lower CPU and queue pressure are better.
METRICS = {
    "useful_payload_MB_s": 1,
    "host_cpu_fraction": -1,
    "wire_bytes_per_payload_byte": -1,
    "packet_ready_high_water": -1,
    "gpio_retention_seconds": 1,
}


class Missing(ValueError):
    """The evidence is unavailable; it cannot qualify a cell."""


ROOT = CANDIDATE.parents[1]


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def available(condition, reason):
    if not condition:
        raise Missing(reason)


def artifact(directory, ref):
    relative = evidence.validate_repository_relative_path(ref["path"], "artifact")
    path = (directory / relative).resolve()
    require(path.is_relative_to(directory.resolve()), "artifact escapes run directory")
    require(
        evidence.sha256_file(path) == ref["sha256"],
        f"artifact hash mismatch: {relative}",
    )
    return path


def result(state, reason, ids=()):
    return {"status": state, "reason": reason, "runs": sorted(ids)}


def rollup(observations, missing="no retained evidence"):
    if not observations:
        return result("unverified", missing)
    for state in ("failed", "unverified", "passed"):
        reasons = sorted({r["reason"] for r in observations if r["status"] == state})
        if reasons:
            return result(
                state, "; ".join(reasons), {i for r in observations for i in r["runs"]}
            )


def check_board(board, candidate, profile):
    available(board, "hardware INFO unavailable")
    require(board["simulated"] is False, "simulated hardware INFO")
    require(
        board["hardware_serial"] == candidate["hardware_serial"],
        "wrong hardware serial",
    )
    require(
        board["build_id"] == candidate["firmware"][profile]["build_id"],
        "wrong observed build",
    )


def grade_probe(req, raw, directory, candidate, plan):
    gate = req["gate"]
    physical = gate in plan["required_physical"]
    require(
        req["evidence_kind"] == ("physical" if physical else "local"),
        "wrong evidence kind",
    )
    if raw.get("errors"):
        raise ValueError(str(raw["errors"]))
    if physical:
        require(
            not req.get("simulate")
            and not raw.get("simulate")
            and raw.get("evidence_kind", "physical") == "physical",
            "simulated physical probe",
        )
    if physical and raw.get("board"):
        check_board(raw["board"], candidate, "rates")
    checks = raw.get("checks", {})
    if checks:
        # The candidate digest pins the request. These hashes identify the files
        # the probe actually exercised, including the independently flashed rollback.
        expected_inputs = probe_inputs(candidate)
        available(raw.get("inputs"), "missing observed qualification input hashes")
        require(
            raw["inputs"] == expected_inputs,
            "probe firmware, SDK or configuration mismatch",
        )
        minimum_epoch = candidate["firmware"]["rates"]["source_date_epoch"] * 10**9
        require(
            type(raw.get("started_utc_ns")) is int
            and raw["started_utc_ns"] >= minimum_epoch,
            "probe predates frozen firmware",
        )
    expected = set(PROBES[gate].split())
    require(not checks.keys() - expected, "unknown probe step")
    unavailable_steps = []
    for name, receipt in checks.items():
        check = evidence.load_json_object(artifact(directory, receipt))
        require(
            check["step"] == name
            and check["gate"] == gate
            and check["request_sha256"] == raw["request_sha256"]
            and check["evidence_kind"] == req["evidence_kind"],
            f"{name}: transcript identity mismatch",
        )
        log = artifact(directory, check["log"])
        require(
            log.is_file()
            and isinstance(check["argv"], list)
            and check["argv"]
            and all(isinstance(a, str) for a in check["argv"]),
            f"{name}: missing command or transcript",
        )
        if physical:
            require(
                "--simulate" not in check["argv"], f"{name}: simulated physical command"
            )
        if (
            check["exit_code"] == 2
            and isinstance(check.get("unavailable"), str)
            and check["unavailable"].strip()
        ):
            unavailable_steps.append(f"{name}: {check['unavailable']}")
            continue
        require(
            type(check["exit_code"]) is int and check["exit_code"] == 0,
            f"{name} failed",
        )
    available(not unavailable_steps, "; ".join(unavailable_steps))
    available(not raw.get("unavailable"), raw.get("unavailable"))
    available(
        expected == checks.keys(),
        "missing probe steps: " + ", ".join(sorted(expected - checks.keys())),
    )
    if physical:
        check_board(raw.get("board"), candidate, "rates")
        available(raw.get("host", {}).get("host_id"), "missing physical host identity")
        if gate in ("windows-binding", "linux-binding"):
            require(
                raw["host"]["platform"].lower() == gate.split("-")[0],
                "wrong binding platform",
            )
        if gate == "serial-rollback":
            check_board(raw.get("rollback_board"), candidate, "serial")
            require(
                raw["flash_sha256"] == hex_digest(candidate, "serial"),
                "wrong rollback HEX",
            )


def hex_digest(candidate, profile):
    return next(
        a["sha256"]
        for a in candidate["firmware"][profile]["artifacts"]
        if a["path"] == "firmware.ino.hex"
    )


def probe_inputs(candidate):
    return {
        "rates_hex_sha256": hex_digest(candidate, "rates"),
        "serial_hex_sha256": hex_digest(candidate, "serial"),
        "sdk_sha256": candidate["sdk"]["source_sha256"],
        "page_sha256": candidate["browser"]["source_sha256"],
        "configuration_sha256": candidate["configuration_sha256"],
    }


def matrix_key(platform, path, width, streams, workload, rate):
    return f"{platform}/{path}/gpio{width}/{streams}/{workload}/{rate}"


def required_matrix(plan):
    m = plan["required_physical_acquisition_matrix"]
    return [
        matrix_key(*cell, m["control_gpio_hz"])
        for cell in itertools.product(
            m["platform"],
            m["host_path"],
            m["gpio_width_bits"],
            m["streams"],
            m["workloads"],
        )
    ]


def counter(value):
    # WebUSB retains uint64 counters as exact decimal strings.
    if isinstance(value, str) and re.fullmatch(r"0|[1-9][0-9]{0,19}", value):
        value = int(value)
    require(type(value) is int and 0 <= value < 2**64, "invalid unsigned counter")
    return value


def final_counts(raw, streams):
    """Independently reconcile the post-drain reader and STOP, including the physical tail."""
    final = raw["final_status"]
    reader = raw.get("final_reader", {})
    # Browser workers must retain their post-drain counts in the same units.
    for stream in streams:
        for unit in ("items", "frames"):
            key = f"{stream}_{unit}_"
            counts = [
                final.get(key + "produced"),
                final.get(key + "dropped"),
                reader.get(key + "received"),
            ]
            available(None not in counts, f"missing final {stream} {unit} count")
            produced, dropped, received = map(counter, counts)
            require(
                produced == received + dropped and received > 0 and dropped == 0,
                f"{stream} {unit} conservation or loss",
            )
        tail = raw.get("stop_tail_items", {}).get(stream)
        available(tail is not None, f"missing {stream} STOP tail")
        require(counter(tail) == 0, f"{stream} STOP tail loss")


def window(
    req, raw, provenance, directory, candidate, policy, case, collector_hash, matrix
):
    transport = req["transport"]
    profile = "serial" if transport == "serial" else "rates"
    fw = candidate["firmware"][profile]
    require(req["simulate"] is False, "simulation submitted as physical")
    check_build = {k: fw[k] for k in ("build_id", "source_revision", "manifest_sha256")}
    check_build["firmware_sha256"] = hex_digest(candidate, profile)
    require(
        all(req["build"].get(k) == v for k, v in check_build.items()),
        "frozen firmware mismatch",
    )
    require(
        req["patch_sha256"] == fw["patch_sha256"]
        and req["sdk_sha256"] == candidate["sdk"]["source_sha256"]
        and req["page_sha256"] == candidate["browser"]["source_sha256"]
        and req["collector_sha256"] == collector_hash,
        "SDK, page, patch or collector mismatch",
    )
    require(
        req["policy_sha256"]
        == candidate["configuration_sha256"]["experiments/composite-usb-benchmark.json"]
        and req["controls"] == policy["host_controls"]
        and req["controls_sha256"] == digest(req["controls"])
        and req["required_equal_observations"] == policy["required_equal_observations"],
        "benchmark configuration mismatch",
    )
    require(
        req["hardware_serial"] == candidate["hardware_serial"], "wrong requested board"
    )
    require(
        case == req["case"]
        and req["condition"] == policy["conditions"][case["condition"]]
        and req["condition"]["transport"] == transport,
        "case or transport mismatch",
    )
    if raw.get("board"):
        check_board(raw["board"], candidate, profile)
    require(
        type(raw.get("started_utc_ns")) is int
        and raw["started_utc_ns"] >= fw["source_date_epoch"] * 10**9,
        "window predates frozen firmware",
    )
    if raw["errors"]:
        raise ValueError(str(raw["errors"]))
    available(not raw.get("unavailable"), raw.get("unavailable"))
    check_board(raw.get("board"), candidate, profile)
    for name in ("context", "reference"):
        available(req.get(name) and req.get(name + "_sha256"), f"missing {name}")
        path = artifact(
            directory, {"path": name + ".json", "sha256": req[name + "_sha256"]}
        )
        require(
            evidence.load_json_object(path) == req[name], f"{name} differs from request"
        )
    available(raw.get("host", {}).get("host_id"), "missing host identity")
    missing = pin_precondition(req)
    available(not missing, missing)
    ref = req["reference"]
    require(
        ref["hardware_serial"] == req["hardware_serial"]
        and ref.get("instrument")
        and ref["stimulus_id"] == req["context"]["stimulus_id"],
        "wrong independent reference",
    )
    patterns = reference_patterns(ref, case, req["request_id"])
    settings = V3Settings.from_bytes(bytes.fromhex(case["v3_settings_hex"]))
    expected_rate = V3Rate.for_profile(settings.rate_profile)
    nominal = settings.gpio_sample_rate_hz
    require(
        nominal in [fw["default_gpio_hz"], *fw["opt_in_gpio_hz"]]
        and raw["applied_settings_hex"] == case["v3_settings_hex"]
        and raw["applied_timing"]["gpio_sample_rate_hz"] == nominal,
        "unsupported or rounded GPIO rate",
    )
    streams = ["gpio", "adc"] if case["streams"] == "combined" else ["gpio"]
    for stream in streams:
        hz = ref.get(stream + "_measured_hz")
        available(
            hz is not None and patterns.get(stream),
            f"missing independent {stream} reference",
        )
        require(
            type(hz) in (int, float) and isfinite(hz) and hz > 0,
            "invalid reference cadence",
        )
    words = patterns["gpio"]
    changes = sum(word != words[i - 1] for i, word in enumerate(words))
    if case["workload"] == "static":
        require(changes == 0, "static reference has changing GPIO words")
    if case["workload"] == "high-transition":
        require(changes * 2 >= len(words), "reference words lack high transitions")
        transition = ref.get("gpio_transition_hz")
        available(transition is not None, "missing independent transition rate")
        require(
            type(transition) in (int, float)
            and ref["gpio_measured_hz"] * 0.5 <= transition <= ref["gpio_measured_hz"],
            "reference transition density too low or invalid",
        )
    if "adc" in streams:
        available("adc1_phase_ticks" in ref, "missing independent ADC phase")
        require(
            ref["adc1_phase_ticks"] == expected_rate.adc1_phase_ticks
            and raw["applied_timing"]["adc_pair_rate_hz"] == settings.adc_pair_rate_hz,
            "combined ADC timing mismatch",
        )
    if transport == "webusb":
        available(
            raw.get("visibility") == "foreground", "foreground visibility unverified"
        )
        require(
            raw["page"]["source_sha256"] == req["page_sha256"], "served page mismatch"
        )
    require(
        raw["host"]["os_version"].lower().startswith(req["platform"].lower()),
        "observed platform mismatch",
    )
    warmup = policy["timing"]["excluded_warmup_seconds_per_run"]
    require(
        req["warmup_seconds"] >= warmup
        and req["duration"] >= policy["timing"]["screen_seconds"],
        "requested measurement too short",
    )
    # Use the frozen limits for serial and vendor alike, including non-sweep control windows.
    limits = {k: matrix[k] for k in ("max_stop_seconds", "cadence_tolerance_ppm")}
    if "rate_limits" in req:
        require(req["rate_limits"] == limits, "rate limits mismatch")
    if "reference_patterns" in req:
        require(req["reference_patterns"] == patterns, "reference pattern mismatch")
    evaluation = {
        **req,
        "rate_limits": limits,
        "reference_patterns": patterns,
        "case": {**case, "gpio_sample_rate_hz": nominal},
    }
    row = normalize(evaluation, raw, provenance)
    require(not row["errors"], str(row["errors"]))
    available(not row["unavailable"], row["unavailable"])
    errors = []
    check = capture_checks(evaluation, raw, row["metrics"], errors)
    require(not errors, str(errors))
    available(check["result"] == "VERIFIED", "incomplete timing or value evidence")
    metrics = row["metrics"]
    require(
        0 <= metrics["stop_latency_seconds"] <= limits["max_stop_seconds"],
        "STOP deadline exceeded",
    )
    require(
        raw["usb"]["negotiated_mbps"] == case["required_mbps"],
        "observed USB speed mismatch",
    )
    if transport != "serial":
        for boundary in ("begin", "end"):
            observed = raw[boundary]["transfers"]
            require(
                all(observed[k] == v for k, v in req["controls"]["vendor"].items()),
                "observed transfer pool mismatch",
            )
    final_counts(raw, streams)
    for stream in streams:
        hz = nominal if stream == "gpio" else settings.adc_pair_rate_hz
        host_hz = metrics[stream + "_host_items_s"]
        require(
            abs(host_hz - hz) * 1e6 <= hz * limits["cadence_tolerance_ppm"],
            f"{stream} measured deliveries outside cadence tolerance",
        )
        require(
            counter(raw["final_reader"][stream + "_items_received"])
            >= counter(raw["end"]["streams"][stream]["items"]),
            f"{stream} post-drain count decreased",
        )
        require(
            metrics[stream + "_items"] == check["streams"][stream]["values_checked"],
            f"{stream} checked and received sample counts differ",
        )
    decoded = metrics["gpio_items"] * (settings.gpio_width_bits // 8)
    if "adc" in streams:
        decoded += metrics["adc_items"] * 4
    require(
        metrics["useful_payload_bytes"] == decoded and metrics["wire_bytes"] > 0,
        "measured payload bytes disagree with delivered samples",
    )
    metrics["wire_bytes_per_payload_byte"] = metrics["wire_bytes"] / decoded
    if metrics["host_cpu_seconds"] is not None:
        metrics["host_cpu_fraction"] = (
            metrics["host_cpu_seconds"] / metrics["host_window_seconds"]
        )
    return row


def compare_pairs(rows, timing):
    """Only compare native arms with equal observed conditions across all repetitions."""
    repetitions = timing["measured_repetitions"]
    strata = defaultdict(lambda: defaultdict(dict))
    rejected = []
    for row in rows:
        req = row["request"]
        if req["qualification_role"] != "comparison":
            continue
        reason = None
        if (
            not isinstance(req["pair_id"], str)
            or not req["pair_id"].strip()
            or not all(
                row["observations"].get(k) not in (None, "", [])
                for k in req["required_equal_observations"]
            )
        ):
            reason = "missing pair ID or comparison observations"
        elif row["missing_comparison_fields"]:
            reason = "missing comparison observations: " + ", ".join(
                row["missing_comparison_fields"]
            )
        elif (
            req["duration"] < timing["measured_seconds"]
            or type(req["repetition"]) is not int
            or req["repetition"] not in range(1, repetitions + 1)
        ):
            reason = "short window or invalid measured repetition"
        if reason:
            rejected.append(result("unverified", reason, [req["request_id"]]))
            continue
        ref = req["reference"]
        # Each independent reference has its own request ID and measured rates.
        # The instrument, expected values, host, stimulus and configuration must match.
        context = [
            row["observations"],
            req["context_sha256"],
            req["case"]["workload"],
            req["duration"],
            req["warmup_seconds"],
            ref["instrument"],
            ref["periodic_words_from_sample_zero"],
        ]
        group = strata[json.dumps(context, sort_keys=True)][req["repetition"]]
        arm = req["transport"]
        require(
            arm not in group, "duplicate comparison arm within a matched repetition"
        )
        group[arm] = row
    comparisons = []
    for _, reps in sorted(strata.items()):
        ids = sorted(r["request_id"] for arms in reps.values() for r in arms.values())
        if sorted(reps) != list(range(1, repetitions + 1)) or any(
            set(arms) != {"serial", "usb"}
            or arms["serial"]["request"]["pair_id"] != arms["usb"]["request"]["pair_id"]
            for arms in reps.values()
        ):
            rejected.append(
                result(
                    "unverified", "incomplete or incomparable Serial/vendor pairs", ids
                )
            )
            continue
        deltas = {}
        for metric, direction in METRICS.items():
            arms = {
                arm: [reps[i][arm]["metrics"].get(metric) for i in sorted(reps)]
                for arm in ("serial", "usb")
            }
            if any(v is None for values in arms.values() for v in values):
                deltas[metric] = {
                    "outcome": "unverified",
                    "reason": "missing paired metric",
                }
                continue
            require(
                all(
                    type(v) in (int, float) and isfinite(v) and v >= 0
                    for values in arms.values()
                    for v in values
                ),
                f"invalid paired {metric}",
            )
            serial, vendor = arms["serial"], arms["usb"]
            low = min(vendor) - max(serial)
            high = max(vendor) - min(serial)
            separated = low > 0 or high < 0
            difference = fmean(vendor) - fmean(serial)
            outcome = (
                "improved"
                if separated and difference * direction > 0
                else ("regressed" if separated else "no reproducible improvement")
            )
            deltas[metric] = {
                **arms,
                "vendor_minus_serial": difference,
                "outcome": outcome,
            }
        first = reps[1]["usb"]["request"]
        comparisons.append(
            {
                "runs": ids,
                "platform": first["platform"],
                "workload": first["case"]["workload"],
                "settings_hex": first["case"]["v3_settings_hex"],
                "pairs": [
                    {
                        "repetition": i,
                        **{arm: r["request_id"] for arm, r in reps[i].items()},
                    }
                    for i in sorted(reps)
                ],
                "metrics": deltas,
            }
        )
    return comparisons, rejected


def aggregate(directories):
    candidate = evidence.load_json_object(CANDIDATE)
    candidate_hash = evidence.sha256_file(CANDIDATE)
    plan = pinned_input(candidate["qualification_plan"])
    for path, checksum in candidate["configuration_sha256"].items():
        require(
            evidence.sha256_file(checkpoint_path(path)) == checksum,
            f"configuration changed: {path}",
        )
    benchmark = make_plan()
    policy = benchmark["policy"]
    cases = dict(benchmark["workload_cells"])
    for series in rate_sweeps(benchmark).values():
        cases.update(series)
    matrix = required_matrix(plan)
    endurance = plan["endurance"]
    control = endurance["control_gpio_hz"]
    targets = {
        (w, mode, control)
        for w, mode in itertools.product(
            endurance["gpio_width_bits"], endurance["streams"]
        )
    }
    targets.update(
        (c["gpio_width_bits"], c["streams"], c["gpio_sample_rate_hz"])
        for c in endurance["phase07_admitted_higher_rate_cells"]
    )
    required = [*plan["required_local"], *plan["required_physical"], *matrix]
    require(
        set(required) == set(PROBES) | DERIVED | set(matrix),
        "qualification plan has unhandled gates",
    )
    collector_hash = collector_fingerprint()
    observations = defaultdict(list)
    sustained = defaultdict(list)
    rows = []
    index = {}
    comparisons_failed = []
    for directory in sorted(map(Path, directories)):
        req, raw, provenance = load_run(directory)
        run = req["request_id"]
        require(
            isinstance(run, str) and run.strip() and run not in index,
            "missing or duplicate run ID",
        )
        require(
            req.get("candidate_sha256") == candidate_hash,
            f"{run}: wrong frozen candidate",
        )
        index[run] = provenance
        require(req.get("schema_version") == 1, "unknown qualification schema")
        if req["kind"] == "composite-usb-qualification-probe":
            gate = req["gate"]
            require(gate in PROBES, f"unknown or derived probe gate: {gate}")
            try:
                grade_probe(req, raw, directory, candidate, plan)
            except Missing as exc:
                verdict = result("unverified", str(exc), [run])
            except (ValueError, TypeError, KeyError) as exc:
                verdict = result("failed", str(exc), [run])
            else:
                verdict = result("passed", "all required probe steps passed", [run])
            observations[gate].append(verdict)
            continue

        require(
            req["kind"] == "composite-usb-benchmark-request",
            "unknown qualification record kind",
        )
        case = cases[req["cell"]]
        settings = V3Settings.from_bytes(bytes.fromhex(case["v3_settings_hex"]))
        rate = settings.gpio_sample_rate_hz
        target = (case["gpio_width_bits"], case["streams"], rate)
        platform = req["platform"]
        require(
            platform in plan["required_physical_acquisition_matrix"]["platform"],
            "unknown platform",
        )
        transport = req["transport"]
        role = req["qualification_role"]
        require(
            role in ("acquisition", "comparison", "endurance"),
            "unknown qualification role",
        )
        require(
            role != "comparison"
            or (transport in ("serial", "usb") and req["phase"] == "measured"),
            "comparison requires a measured native arm",
        )
        require(
            role != "endurance" or (transport != "serial" and target in targets),
            "endurance requires a shortlisted vendor cell",
        )
        path = {
            "serial": "native-serial",
            "usb": "native-vendor",
            "webusb": "browser-foreground",
        }[transport]
        gate = matrix_key(platform, path, *target[:2], case["workload"], rate)
        require(
            settings.source.name == "HARDWARE"
            and case["workload"] in ("static", "high-transition")
            and settings.gpio_policy.name
            == ("RAW" if case["workload"] == "high-transition" else "RLE_AUTO"),
            "unsupported qualification workload or encoding",
        )
        try:
            row = window(
                req,
                raw,
                provenance,
                directory,
                candidate,
                policy,
                case,
                collector_hash,
                plan["required_physical_acquisition_matrix"],
            )
        except Missing as exc:
            verdict = result("unverified", str(exc), [run])
        except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
            verdict = result("failed", str(exc), [run])
        else:
            verdict = result(
                "passed", "measured cadence, values and final counts verified", [run]
            )
            index[run]["metrics"] = row["metrics"]
            rows.append(row)
        observations[gate].append(verdict)
        if (
            transport in ("serial", "usb")
            and req["qualification_role"] == "comparison"
            and verdict["status"] != "passed"
        ):
            comparisons_failed.append(verdict)
        if (
            transport != "serial"
            and target in targets
            and req["qualification_role"] == "endurance"
        ):
            key = (
                *target,
                platform,
                path,
                case["workload"],
                req.get("context_sha256") or "",
            )
            if verdict["status"] == "passed":
                if (
                    req["phase"] != "measured"
                    or req["duration"] < endurance["measured_seconds_per_run"]
                    or req["warmup_seconds"] < endurance["excluded_warmup_seconds"]
                ):
                    verdict = result(
                        "failed", "invalid endurance phase or warmup", [run]
                    )
                elif not raw.get("runtime_resources"):
                    verdict = result(
                        "unverified", "missing endurance resource checks", [run]
                    )
                else:
                    try:
                        grade_probe(
                            {"gate": "runtime-resources", "evidence_kind": "physical"},
                            {**raw, "checks": raw["runtime_resources"]},
                            directory,
                            candidate,
                            plan,
                        )
                    except Missing as exc:
                        verdict = result("unverified", str(exc), [run])
                    except (ValueError, KeyError, TypeError) as exc:
                        verdict = result("failed", str(exc), [run])
            sustained[key].append((req["repetition"], verdict))

    observations["timing-and-values"] = [
        rollup(observations[key], f"missing {key}") for key in matrix
    ]
    sustained_groups = defaultdict(list)
    count = endurance["separate_runs"]
    for key, runs in sorted(sustained.items()):
        reps, verdicts = zip(*runs)
        group = list(verdicts)
        if sorted(reps) != list(range(1, count + 1)):
            group.append(
                result("unverified", f"need {count} distinct measured repetitions")
            )
        sustained_groups[key[:3]].append(rollup(group))
    observations["endurance"] = [
        rollup(sustained_groups[target], f"missing {count} sustained runs for {target}")
        for target in sorted(targets)
    ]
    comparisons, rejected = compare_pairs(rows, policy["timing"])
    benefit = []
    for comparison in comparisons:
        improved = [
            name
            for name, data in comparison["metrics"].items()
            if data["outcome"] == "improved"
        ]
        if improved:
            benefit.append(
                result(
                    "passed",
                    "reproducible improvement in " + ", ".join(improved),
                    comparison["runs"],
                )
            )
        else:
            incomplete = any(
                m["outcome"] == "unverified" for m in comparison["metrics"].values()
            )
            benefit.append(
                result(
                    "unverified" if incomplete else "failed",
                    "no reproducible benefit demonstrated",
                    comparison["runs"],
                )
            )
    # A reproducible benefit in any comparable stratum suffices. Retain all
    # negative comparisons, and never waive an invalid/incomplete submitted pair.
    positive = [r for r in benefit if r["status"] == "passed"]
    observations["matched-benefit"] = (
        comparisons_failed + rejected + (positive or benefit)
    )
    cells = {k: rollup(observations[k]) for k in required}
    eligible = all(c["status"] == "passed" for c in cells.values())
    accurate_rates = sorted(
        {
            r["request"]["case"].get("gpio_sample_rate_hz", control)
            for r in rows
            if r["request"]["transport"] != "serial"
        }
    )
    return {
        "schema_version": 1,
        "kind": "composite-usb-qualification",
        "candidate_sha256": candidate_hash,
        "cells": cells,
        "runs": dict(sorted(index.items())),
        "additional_cells": {
            k: rollup(v) for k, v in sorted(observations.items()) if k not in cells
        },
        "comparisons": comparisons,
        "transport_throughput_outcome": (
            "unverified"
            if not comparisons
            else "reproducible gain observed"
            if any(
                c["metrics"]["useful_payload_MB_s"]["outcome"] == "improved"
                for c in comparisons
            )
            else "no reproducible gain observed"
        ),
        "incomparable": rejected,
        "verified_capture_rates_hz": accurate_rates,
        "higher_accurate_rate_observed": any(hz > control for hz in accurate_rates),
        "optional_observations": plan["optional_observations"],
        "promotion_eligible": eligible,
        "recommendation": "candidate for a later promotion"
        if eligible
        else "keep Serial as default",
    }


def comparison_markdown(report):
    """Render measured differences and their evidence, including negative outcomes."""
    epoch = evidence.load_json_object(CANDIDATE)["firmware"]["rates"][
        "source_date_epoch"
    ]
    created = datetime.fromtimestamp(epoch, UTC).date()
    lines = [
        "---",
        "type: report",
        "title: Composite USB qualification comparison",
        f"created: {created}",
        "tags: [usb, qualification]",
        "related: ['[[composite-usb-baseline]]', '[[composite-usb-rate-envelope]]']",
        "---",
        "",
        "# Composite USB qualification comparison",
        "",
        f"Frozen candidate `{report['candidate_sha256']}`. Recommendation: {report['recommendation']}.",
        "",
        f"Transport throughput: {report['transport_throughput_outcome']}.",
        "Verified capture rates (Hz): "
        + (", ".join(map(str, report["verified_capture_rates_hz"])) or "none")
        + ".",
        "",
        *comparison_tables(report),
    ]
    return "\n".join(lines) + "\n"


def comparison_tables(report):
    lines = [
        "| Matched run IDs | Metric | Vendor − Serial | Outcome |",
        "|---|---|---:|---|",
    ]

    def cell(value):
        return str(value).replace("|", "&#124;").replace("\n", " ")

    for comparison in report["comparisons"]:
        runs = ", ".join(cell(run) for run in comparison["runs"])
        for name, data in comparison["metrics"].items():
            delta = data.get("vendor_minus_serial")
            value = "—" if delta is None else f"{delta:+.6g}"
            lines.append(f"| {runs} | {name} | {value} | {data['outcome']} |")
    if not report["comparisons"]:
        lines.append("| — | — | — | No complete matched repetitions |")
    lines += ["", "| Required cell | Status | Reason | Run IDs |", "|---|---|---|---|"]
    for name, verdict in report["cells"].items():
        runs = ", ".join(map(cell, verdict["runs"])) or "—"
        lines.append(
            f"| {name} | {verdict['status']} | {cell(verdict['reason'])} | {runs} |"
        )
    return lines


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", type=Path, nargs="*")
    parser.add_argument("--output", type=Path, help="default: write JSON to stdout")
    parser.add_argument(
        "--markdown",
        type=Path,
        help="write the human-readable comparison and gate table",
    )
    args = parser.parse_args(argv)
    if (
        args.output
        and args.markdown
        and args.output.resolve() == args.markdown.resolve()
    ):
        parser.error("JSON and Markdown need distinct paths")
    try:
        report = aggregate(args.runs)
    except (evidence.EvidenceError, OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(1, f"Qualification evidence rejected: {exc}\n")
    contents = evidence.canonical_json_text(report)
    if args.output:
        evidence.atomic_write_text(args.output, contents)
    else:
        print(contents, end="")
    if args.markdown:
        evidence.atomic_write_text(args.markdown, comparison_markdown(report))
    return (
        0
        if report["promotion_eligible"]
        else (
            1 if any(c["status"] == "failed" for c in report["cells"].values()) else 2
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
