"""Build a bounded diagnostic plan against the frozen Phase 06 controls."""

import json
from collections import defaultdict
from math import isfinite
from pathlib import Path
from statistics import fmean

from thingdone_daq.models_v3 import V3Settings

from firmware.tools import experiment_evidence as evidence
from firmware.tools.build_firmware import BUFFER_PROFILES
from firmware.tools.composite_usb_benchmark import ROOT, make_plan, pinned_input

POLICY = ROOT / "experiments/composite-usb-tuning.json"


def transfer_configuration(
    policy, controls, transport, profile, transfer_bytes, in_transfers
):
    if transport not in ("usb", "webusb"):
        raise ValueError("buffer tuning requires a vendor bulk backend")
    control = controls["vendor"]
    host = {"transfer_bytes": transfer_bytes, "in_transfers": in_transfers}
    if any(type(v) is not int or v not in policy[k] for k, v in host.items()):
        raise ValueError("unsupported tuning transfer size or count")
    # Budget application-owned transfer payloads including IN slots, a backend
    # copy and consumer scratch, and two OUT buffers. SDK block/parser queues
    # retain their independent frozen bounds.
    reserved = (3 * in_transfers + 2) * transfer_bytes
    if reserved > policy["host_transfer_memory_limit_bytes"]:
        raise ValueError("host transfer memory budget exceeded")
    if profile not in BUFFER_PROFILES:
        raise ValueError("unknown firmware buffer profile")
    if profile != "control" and host != control:
        raise ValueError("firmware variants require the frozen host control")
    return {
        "firmware_profile": profile,
        "firmware": BUFFER_PROFILES[profile],
        "host": host,
        "host_transfer_budget_bytes": reserved,
        "host_transfer_limit_bytes": policy["host_transfer_memory_limit_bytes"],
        "max_stop_seconds": policy["max_stop_seconds"],
        "cadence_tolerance_ppm": policy["cadence_tolerance_ppm"],
        "control": profile == "control" and host == control,
    }


def ranking_metrics(row):
    """Return comparable per-window costs only for eligible physical captures."""
    tuning = row["request"]["buffer_tuning"]
    m = row["metrics"]
    if (
        row["evidence_kind"] != "physical"
        or row["result"] != "OBSERVED"
        or row.get("capture_correctness", {}).get("result") in ("UNVERIFIED", "FAILED")
        or not row["scheduled_duration"]
        or row["missing_comparison_fields"]
    ):
        return None
    seconds = m["host_window_seconds"]
    keys = (
        "useful_payload_MB_s",
        "peak_pending_bytes",
        "host_cpu_seconds",
        "usb_irq_cycles",
        "bulk_io_cycles",
        "stop_latency_seconds",
        "host_window_seconds",
    )
    if any(m[k] is None or not isfinite(m[k]) or m[k] < 0 for k in keys):
        return None
    if (
        not seconds
        or not m["useful_payload_MB_s"]
        or m["stop_latency_seconds"] > tuning["max_stop_seconds"]
    ):
        return None
    if (
        m["peak_pending_bytes"]
        > tuning["firmware"]["slots"] * tuning["firmware"]["copy_bytes"]
    ):
        return None
    if row["workload"] == "capacity":
        if not m["verified_capacity_frames"]:
            return None
    else:
        settings = V3Settings.from_bytes(
            bytes.fromhex(row["request"]["case"]["v3_settings_hex"])
        )
        rates = {"gpio": settings.gpio_sample_rate_hz}
        if row["request"]["case"]["streams"] == "combined":
            rates["adc"] = settings.adc_pair_rate_hz
        for stream, nominal in rates.items():
            for field in ("_reference_hz", "_device_items_s"):
                actual = m[stream + field]
                if (
                    actual is None
                    or not isfinite(actual)
                    or abs(actual - nominal)
                    > nominal * tuning["cadence_tolerance_ppm"] / 1e6
                ):
                    return None
    return (
        m["useful_payload_MB_s"],
        m["peak_pending_bytes"],
        m["host_cpu_seconds"] / seconds,
        (m["usb_irq_cycles"] + m["bulk_io_cycles"]) / seconds,
    )


def select_buffers(rows):
    """Compare arms only within the same physical workload and build revision."""
    strata = defaultdict(lambda: defaultdict(list))
    for row in rows:
        req = row["request"]
        tuning = req.get("buffer_tuning")
        if not tuning or row["evidence_kind"] != "physical":
            continue
        observed = dict(row["observations"])
        observed.pop("host_controls_sha256", None)
        context = {k: v for k, v in req["controls"].items() if k != "vendor"}
        key = [
            req["cell"],
            observed,
            context,
            req["context_sha256"],
            req["build"]["source_revision"],
            req["sdk_sha256"],
            req["page_sha256"],
            req["collector_sha256"],
            req["tuning_policy_sha256"],
        ]
        strata[json.dumps(key, sort_keys=True)][
            json.dumps(tuning, sort_keys=True)
        ].append(row)

    selections = []
    for _, arms in sorted(strata.items()):
        eligible = {}
        controls = []
        for name, runs in arms.items():
            measured = [r for r in runs if r["phase"] == "measured"]
            metrics = [ranking_metrics(r) for r in measured]
            screens = [r for r in runs if r["phase"] == "screen"]
            if (
                sorted(r["repetition"] for r in measured) != [1, 2, 3]
                or None in metrics
                or any(ranking_metrics(r) is None for r in screens)
                or len({r["request"]["build"]["firmware_sha256"] for r in runs}) != 1
            ):
                continue
            eligible[name] = metrics
            if runs[0]["request"]["buffer_tuning"]["control"]:
                controls.append(name)
        selected = None
        if len(controls) == 1:
            control = controls[0]
            frozen_hex = arms[control][0]["request"]["build"]["firmware_sha256"]
            pool = [
                name
                for name in eligible
                if arms[name][0]["request"]["buffer_tuning"]["firmware_profile"]
                != "control"
                or arms[name][0]["request"]["build"]["firmware_sha256"] == frozen_hex
            ]
            # Compare against one fixed best arm at each step. Overlapping repeat
            # ranges tie. A chain of pairwise overlaps must not move that boundary.
            for index in range(4):
                values = {name: [m[index] for m in eligible[name]] for name in pool}
                best = min(
                    pool,
                    key=lambda n: ((-1 if index == 0 else 1) * fmean(values[n]), n),
                )
                pool = [
                    n
                    for n in pool
                    if min(values[n]) <= max(values[best])
                    and max(values[n]) >= min(values[best])
                ]
            selected = control if control in pool else min(pool)
        selections.append(
            {
                "cell": next(iter(arms.values()))[0]["cell"],
                "selected": json.loads(selected) if selected else None,
                "decision": "measured" if selected else "retain control",
                "request_ids": sorted(
                    r["request_id"] for runs in arms.values() for r in runs
                ),
            }
        )
    return {"default": "control", "comparisons": selections}


def normalized_groups(baseline, working):
    """Read only the normalized baseline and workload aggregates named in the checkpoint."""
    groups = {}
    sources = {}
    for key, digest in baseline["sources_sha256"].items():
        path = Path(key)
        if path.parent.name not in ("baseline-summary", "workload-summary"):
            continue
        sources[key] = {"sha256": digest, "loaded": working is not None}
        if working is None:
            continue
        report = pinned_input(
            {"path": working.resolve() / path.relative_to("Working"), "sha256": digest}
        )
        for group in report["groups"]:
            if group["phase"] == "measured":
                groups.setdefault(group["cell"], []).append(group)
    return groups, sources


def workload_cell(cells, settings):
    matches = [
        key
        for key, case in cells.items()
        if all(case[k] == v for k, v in settings.items())
    ]
    if len(matches) != 1:
        raise ValueError(f"expected one frozen workload cell for {settings}")
    return matches[0]


def make_tuning_plan(working=None):
    policy = evidence.load_json_object(POLICY)
    baseline = pinned_input(policy["baseline"])
    plan = make_plan()
    if (
        baseline["sources_sha256"]["experiments/composite-usb-benchmark.json"]
        != plan["policy_sha256"]
    ):
        raise ValueError("Phase 06 policy differs from baseline checkpoint")
    inputs = plan["policy"]["inputs"]
    experiment = pinned_input(inputs["experiment"])
    builds = pinned_input(inputs["matched_builds"])
    groups, sources = normalized_groups(baseline, working)

    control = policy["initial_control"]
    cells = plan["workload_cells"]
    control_pair = [
        workload_cell(cells, control | {"condition": condition})
        for condition in plan["policy"]["comparisons"]["native-transport"]
    ]
    initial_cells = control_pair.copy()
    probes = {}
    for name, spec in policy["probes"].items():
        arms = []
        for override in spec["arms"]:
            select = control | override
            cell = workload_cell(cells, select)
            if cell not in initial_cells:
                initial_cells.append(cell)
            # Keep workload observations separate from the base configuration's
            # fixture results. Even identical settings can have a different source.
            context = []
            for key in (cell, cells[cell]["base_cell"]):
                for group in groups.get(key, []):
                    context.append(
                        {
                            "cell": key,
                            "evidence_kind": group["evidence_kind"],
                            "result": group["result"],
                            "request_ids": group["request_ids"],
                            "distributions": {
                                metric: group["metrics"].get(metric)
                                for metric in spec["metrics"]
                            },
                        }
                    )
            arms.append(
                {"cell": cell, "settings": select, "phase06_measured_groups": context}
            )
        probes[name] = {**spec, "arms": arms, "proposed_change": "unmeasured"}

    encoder = pinned_input(policy["encoder_reference"])
    reference = next(j for j in encoder["jobs"] if j["name"] == "O2-run2")
    cpu = experiment["firmware"]["cpu_clock_hz"]
    gpio = experiment["gpio_sample_rate_hz"]
    composite = builds["profiles"]["composite"]
    margin = {
        ram: composite["metrics"][f"{ram}_free_bytes"] - floor
        for ram, floor in composite["minimum_free_bytes"].items()
    }
    if min(margin.values()) < 0:
        raise ValueError("frozen control violates its linked RAM floor")
    return {
        "schema_version": 1,
        "kind": "composite-usb-tuning-plan",
        "policy_sha256": evidence.sha256_file(POLICY),
        "baseline": policy["baseline"],
        "normalized_sources": sources,
        "physical_windows": baseline["physical_windows"],
        "physical_pairs": baseline["physical_pairs"],
        "physical_verdict": baseline["conclusion"],
        "physical_cells": baseline["physical_cells"],
        "timing": plan["policy"]["timing"],
        "buffer_tuning": {
            **policy["buffer_tuning"],
            "firmware_profiles": BUFFER_PROFILES,
            "selected": "control",
            "selection_basis": "frozen baseline",
        },
        "transfer_control": plan["policy"]["host_controls"]["vendor"],
        "builds": baseline["builds"],
        "buffer_budget_source": inputs["matched_builds"],
        "buffer_budgets": {
            name: {
                k: profile[k]
                for k in ("metrics", "minimum_free_bytes", "overlap_check")
            }
            for name, profile in builds["profiles"].items()
        },
        "composite_allocation_margin_bytes": margin,
        "matched_acquisition_controls": control_pair,
        "initial_screens": initial_cells,
        "screen_seconds_total": len(initial_cells)
        * plan["policy"]["timing"]["screen_seconds"],
        "next_measurement": (
            "Establish matched 1 MS/s physical controls before tuning."
            if baseline["physical_pairs"] == 0
            else "Compare matched physical queue and cycle distributions."
        ),
        "cpu_clock_hz": cpu,
        "adc_pair_rate_hz": experiment["adc_pair_rate_hz"],
        "default_gpio_rate_hz": gpio,
        "rate_targets": [
            {
                "gpio_rate_hz": rate,
                "cpu_cycles_per_gpio_sample": cpu / rate,
                "role": "control"
                if rate == gpio
                else "requires experimental capability and resource checks",
                "physical_feasibility": "unverified",
            }
            for rate in policy["requested_gpio_rates_hz"]
        ],
        "encoder_reference": {
            **policy["encoder_reference"],
            "test_id": reference["test_id"],
            "scope": encoder["scope"],
            "variant": "baseline_O2",
            "region": "dtcm",
            "historical_block_cycles": [
                {
                    k: row[k]
                    for k in ("pattern", "min_cycles", "median_cycles", "max_cycles")
                }
                for row in reference["rows"]
                if row["variant"] == "baseline_O2" and row["region"] == "dtcm"
            ],
        },
        "probes": probes,
    }
