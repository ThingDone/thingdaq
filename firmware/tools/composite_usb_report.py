"""Render the offline probe's terminal, standalone HTML and Markdown views."""

from __future__ import annotations

import re
from collections import Counter
from datetime import date
from html import escape

from firmware.tools.composite_usb_capture import capture_scenarios, stream_balanced

LIMITS = "Hardware USB speed, device CPU load, and physical timing are unmeasured."
HEADERS = (
    "Chunk policy",
    "Scenario",
    "Passed/runs",
    "GPIO samples",
    "ADC pairs",
    "Byte queue peak/cap",
    "Block queue peak/cap",
    "Checksum errors",
    "Sequence errors",
    "GPIO lost",
    "ADC pairs lost",
    "Result",
)
POLICIES = ("packet-fragmented", "batched")


def _counts(record: dict, fields: str) -> None:
    for key in fields.split():
        if type(record[key]) is not int or record[key] < 0:
            raise ValueError(f"invalid nonnegative counter {key}")


def validate(report: dict, plan: dict) -> None:
    """Reject incomplete evidence before publishing any derived view."""
    if (report["kind"], report["schema_version"], report["evidence_kind"]) != (
        "composite-usb-acquisition",
        1,
        "simulation",
    ):
        raise ValueError("expected version 1 simulated acquisition")
    for key, length in (
        ("source_commit", 40),
        ("source_sha256", 64),
        ("configuration_sha256", 64),
        ("baseline_commit", 40),
    ):
        if not re.fullmatch(rf"[0-9a-f]{{{length}}}", report[key]):
            raise ValueError(f"invalid {key}")
    if not report["reproduction_command"].strip():
        raise ValueError("empty reproduction command")
    date.fromisoformat(report["created"])
    for key in ("seed", "simulator_build_id", "baseline_commit"):
        if report[key] != plan[key]:
            raise ValueError(f"{key} differs from run plan")

    expected = Counter(
        (
            policy,
            "slow-consumer" if slow else "healthy",
            case["v3_settings_hex"],
            case["pattern_seed"],
        )
        for case, slow in capture_scenarios(plan)
        for policy in POLICIES
    )
    actual = Counter(
        (c["chunk_policy"], c["scenario"], c["v3_settings_hex"], c["pattern_seed"])
        for c in report["cases"]
    )
    if actual != expected:
        raise ValueError("capture matrix differs from run plan")
    settings = {c["v3_settings_hex"]: c for c in plan["cases"]}
    for case in report["cases"]:
        if any(case[k] != v for k, v in settings[case["v3_settings_hex"]].items()):
            raise ValueError("capture settings differ from run plan")
        _counts(
            case,
            "checksum_errors sequence_errors parser_errors host_queue_high_water_bytes "
            "host_queue_capacity_bytes host_queue_overflow_bytes block_queue_high_water "
            "block_queue_capacity requested_frames pending_device_frames boundary_frames_discarded "
            "loss_report_drops run_id read_calls_with_transfer_pending write_calls simulated_end_tick_exclusive "
            "simulated_tick_hz adc_pair_rate_hz gpio_sample_rate_hz",
        )
        _counts(case["host_observed"], "elapsed_ns read_calls_including_idle")
        if (
            case["host_queue_capacity_bytes"] != plan["queue_capacity_bytes"]
            or case["host_queue_high_water_bytes"] > case["host_queue_capacity_bytes"]
            or case["block_queue_high_water"] > case["block_queue_capacity"]
        ):
            raise ValueError("invalid queue capacity or peak")
        if (
            type(case["passed"]) is not bool
            or not isinstance(case["errors"], list)
            or not all(isinstance(e, str) and e for e in case["errors"])
            or case["passed"] == bool(case["errors"])
        ):
            raise ValueError("inconsistent case verdict")
        slow = case["scenario"] == "slow-consumer"
        if case["requested_frames"] != (3 if slow else plan["frame_count"]):
            raise ValueError("capture frame budget differs from run plan")
        for stream in (case["gpio"], case["adc"]):
            _counts(
                stream,
                "produced_items produced_frames received_items received_frames delivered_items "
                "delivered_frames declared_lost_items declared_lost_frames queue_dropped_items "
                "queue_dropped_frames device_dropped_items device_dropped_frames decoded_bytes wire_bytes",
            )
            if not re.fullmatch(r"[0-9a-f]{64}", stream["logical_sha256"]):
                raise ValueError("invalid logical digest")
            if case["passed"] and not all(
                stream_balanced(stream, u) for u in ("items", "frames")
            ):
                raise ValueError("passing capture has inconsistent stream totals")
        samples = case["waveform_samples"]
        if (
            not isinstance(samples, list)
            or len(samples) != min(32, case["gpio"]["delivered_items"])
            or any(
                type(s) is not int or not 0 <= s < 1 << case["gpio_width_bits"]
                for s in samples
            )
        ):
            raise ValueError("invalid decoded GPIO preview")
        if samples:
            _counts(case, "waveform_first_ticks")
        elif case["waveform_first_ticks"] is not None:
            raise ValueError("missing samples for waveform timestamp")
        if case["passed"] and (
            case["final_state"] != "STOPPED"
            or case["transport_closed"] is not True
            or case["applied_settings_hex"] != case["v3_settings_hex"]
            or any(
                case[k]
                for k in (
                    "checksum_errors",
                    "sequence_errors",
                    "parser_errors",
                    "host_queue_overflow_bytes",
                    "loss_report_drops",
                    "boundary_frames_discarded",
                    "pending_device_frames",
                )
            )
            or case["gpio"]["declared_lost_frames"] != (2 if slow else 0)
            or case["adc"]["declared_lost_frames"]
            or sum(case[s]["produced_frames"] for s in ("adc", "gpio"))
            != case["requested_frames"]
        ):
            raise ValueError("passing verdict conflicts with capture evidence")
    if report["passed"] is not all(c["passed"] for c in report["cases"]):
        raise ValueError("inconsistent overall verdict")


def _waveform(case: dict) -> str:
    samples = case["waveform_samples"]
    paths = []
    for bit in range(4):
        low = 30 + bit * 32
        steps = []
        for i, word in enumerate(samples):
            y = low - 16 * ((word >> bit) & 1)
            steps.append(f"M56 {y}" if i == 0 else f"V{y}")
            steps.append(f"H{56 + 18 * (i + 1)}")
        paths.append(
            f'<text x="4" y="{low}">D{bit}</text><path d="{" ".join(steps)}"/>'
        )
    return (
        f"<figure><figcaption>Simulated decoded GPIO · {case['chunk_policy']} · "
        f"{case['gpio_width_bits']} inputs · {case['streams']} · {case['gpio_policy']} · "
        f"{case['scenario']} · first device tick {case['waveform_first_ticks']}</figcaption>"
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {64 + 18 * len(samples)} 160" '
        'role="img" aria-label="Simulated digital waveform on GPIO inputs zero through three">'
        + "".join(paths)
        + f'<text x="56" y="153">Sample index 0–{len(samples) - 1}</text></svg></figure>'
    )


def render(report: dict, plan: dict) -> tuple[str, str, str]:
    validate(report, plan)
    rows = []
    cases = report["cases"]
    for policy in POLICIES:
        for scenario in ("healthy", "slow-consumer"):
            group = [
                c
                for c in cases
                if (c["chunk_policy"], c["scenario"]) == (policy, scenario)
            ]
            passed = sum(c["passed"] for c in group)
            byte_peak = max(c["host_queue_high_water_bytes"] for c in group)
            block_peak = max(c["block_queue_high_water"] for c in group)
            row = (
                policy,
                scenario,
                f"{passed}/{len(group)}",
                sum(c["gpio"]["delivered_items"] for c in group),
                sum(c["adc"]["delivered_items"] for c in group),
                f"{byte_peak}/{group[0]['host_queue_capacity_bytes']}",
                f"{block_peak}/{group[0]['block_queue_capacity']}",
                sum(c["checksum_errors"] for c in group),
                sum(c["sequence_errors"] for c in group),
                sum(c["gpio"]["declared_lost_items"] for c in group),
                sum(c["adc"]["declared_lost_items"] for c in group),
                "PASS" if passed == len(group) else "FAIL",
            )
            rows.append(tuple(map(str, row)))

    verdict = "PASS" if report["passed"] else "FAIL"
    title = f"Simulated composite USB acquisition · {verdict}"
    command = report["reproduction_command"]
    revision = report["source_commit"]
    failures = [
        f"{c['chunk_policy']} {c['scenario']} {c['gpio_width_bits']}-bit {c['streams']} {c['gpio_policy']}: {e}"
        for c in cases
        for e in c["errors"]
    ]
    console = "\n".join(
        (
            title,
            f"{'Chunk policy':<18} {'Scenario':<14} Passed/runs  Result",
            *(f"{r[0]:<18} {r[1]:<14} {r[2]:<12} {r[-1]}" for r in rows),
            *failures,
            LIMITS,
            f"Source {revision}",
            command,
        )
    )
    table = "<tr>" + "".join(f'<th scope="col">{h}</th>' for h in HEADERS) + "</tr>"
    body = "".join(
        "<tr>" + "".join(f"<td>{v}</td>" for v in row) + "</tr>" for row in rows
    )
    example = next((c for c in cases if c["waveform_samples"]), None)
    waveform = (
        _waveform(example)
        if example
        else "<p>No decoded GPIO samples were delivered.</p>"
    )
    html = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title><style>
body{{font:1rem/1.5 system-ui;color:#152838;max-width:80rem;margin:2rem auto;padding:0 1rem}}
section{{overflow-x:auto}}table{{border-collapse:collapse}}th,td{{padding:.4rem;text-align:left;border-bottom:1px solid #b8c6cd}}
figure{{margin:1.5rem 0}}svg{{max-width:42rem;width:100%;background:#f3f7f8}}path{{fill:none;stroke:#006d70;stroke-width:2}}
text{{font:12px monospace;fill:#152838}}pre,code{{white-space:pre-wrap;overflow-wrap:anywhere}}
</style></head><body><h1>{title}</h1><p>{LIMITS}</p>
<section><table><caption>Delivered logical samples, queue peaks and declared losses</caption>
<thead>{table}</thead><tbody>{body}</tbody></table></section>{waveform}
{"".join(f"<p>{escape(e)}</p>" for e in failures)}
<h2>Reproduce</h2><p>Source <code>{revision}</code></p><pre>{escape(command)}</pre></body></html>
"""
    markdown = "\n".join(
        (
            "---",
            "type: report",
            f"title: {title}",
            f"created: {report['created']}",
            "tags: [usb, protocol-v3, simulation]",
            "related:",
            "  - '[[composite-usb-experiment]]'",
            "---",
            "",
            f"# {title}",
            "",
            LIMITS,
            "",
            "GPIO totals count delivered snapshots. ADC totals count delivered pairs. Queue columns give peak occupancy and capacity.",
            "",
            "| " + " | ".join(HEADERS) + " |",
            "| " + " | ".join("---" for _ in HEADERS) + " |",
            *("| " + " | ".join(row) + " |" for row in rows),
            "",
            *failures,
            "The slow consumer uses a one-block queue. Its verdict includes reconciliation of declared losses against device production.",
            "",
            "## Reproduce",
            "",
            f"Source revision `{revision}`. See [[composite-usb-experiment]] for environment setup.",
            "",
            "```bash",
            command,
            "```",
            "",
        )
    )
    return console, html, markdown
