"""Build a bounded diagnostic plan against the frozen Phase 06 controls."""

from pathlib import Path

from firmware.tools import experiment_evidence as evidence
from firmware.tools.composite_usb_benchmark import ROOT, make_plan, pinned_input

POLICY = ROOT / "experiments/composite-usb-tuning.json"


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
