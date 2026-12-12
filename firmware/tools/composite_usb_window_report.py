"""Normalize retained benchmark windows and summarize comparable repetitions."""

import json
from collections import defaultdict
from statistics import fmean, pstdev

from thingdone_daq._generated.protocol_v3_constants import DeviceState
from thingdone_daq.soak import BoundedLatency

from firmware.tools import experiment_evidence as evidence
from firmware.tools.composite_usb_rate_sweep import capture_checks
from firmware.tools.composite_usb_tuning import select_buffers


class CounterReset(ValueError):
    """A cumulative counter reset within the retained window."""


def delta(begin, end, field):
    a, b = begin.get(field), end.get(field)
    if a is None or b is None:
        return None
    change = int(b) - int(a)
    if change < 0:
        raise CounterReset(f"{field} decreased within one measurement window")
    return change


def normalize(req, raw, provenance):
    metrics, missing = {}, {}
    errors = list(raw["errors"])

    def metric(key, value, reason):
        metrics[key] = value
        if value is None:
            missing[key] = reason

    a, b = raw.get("begin", {}), raw.get("end", {})
    elapsed = delta(a, b, "time_ns")
    seconds = elapsed / 1e9 if elapsed else None
    short = "no complete measurement window"
    tel = "diagnostic unavailable on this transport or firmware"
    metric("host_window_seconds", seconds, short)
    for src, name in (("wire_bytes", "wire"), ("decoded_bytes", "useful_payload")):
        count = delta(a, b, src)
        metric(name + "_bytes", count, short)
        metric(
            name + "_MB_s",
            count / 1e6 / seconds if seconds and count is not None else None,
            short,
        )

    device_a, device_b = a.get("status", {}), b.get("status", {})
    clocks = raw.get("board", {}).get("clocks", {})
    hz = clocks.get("timestamp_hz")
    for s in ("adc", "gpio"):
        start, end = (snap.get("streams", {}).get(s, {}) for snap in (a, b))
        count = delta(start, end, "items")
        metric(s + "_items", count, short)
        metric(
            s + "_host_items_s",
            count / seconds if seconds and count is not None else None,
            short,
        )
        ticks = delta(start, end, "tick")
        indices = delta(start, end, "index")
        metric(
            s + "_device_index_span",
            indices,
            "no device index at one or both boundaries",
        )
        metric(
            s + "_device_tick_span",
            ticks,
            "no device timestamp at one or both boundaries",
        )
        metric(
            s + "_device_items_s",
            indices * hz / ticks if hz and ticks and indices is not None else None,
            "no advancing device clock/index span",
        )
        retention = device_b.get(s + "_retention_ticks")
        metric(
            s + "_retention_seconds",
            int(retention) / hz if retention is not None and hz else None,
            tel,
        )
        work = delta(device_a, device_b, s + "_codec_work_ticks")
        metric(s + "_codec_work_ticks", work, tel)
        metric(
            s + "_packing_cpu_cycles_estimated",
            work * clocks["cpu_clock_hz"] / hz
            if work is not None and hz and clocks.get("cpu_clock_hz")
            else None,
            tel,
        )
        for unit in ("items", "frames"):
            key = f"{s}_{unit}_dropped"
            metric(key, delta(device_a, device_b, key), short)
        active = s == "gpio" or req["case"]["streams"] == "combined"
        if active and count == 0:
            errors.append(f"no {s} deliveries in measurement window")

    cpu = delta(a, b, "cpu_ns")
    pids = a.get("cpu_by_pid_ns")
    if pids and pids.keys() == b.get("cpu_by_pid_ns", {}).keys():
        cpu = sum(delta(pids, b["cpu_by_pid_ns"], pid) for pid in pids)
    metric(
        "host_cpu_seconds",
        cpu / 1e9 if cpu is not None else None,
        "process CPU clock unavailable",
    )
    metric("end_rss_bytes", b.get("rss_bytes"), "process RSS unavailable")
    metric(
        "peak_process_rss_bytes",
        raw.get("peak_process_rss_bytes"),
        "process lifetime peak RSS unavailable",
    )
    for key in ("usb_irq_cycles", "bulk_io_cycles"):
        metric(
            key, delta(a.get("diagnostics") or {}, b.get("diagnostics") or {}, key), tel
        )
    diagnostics = b.get("diagnostics") or {}
    for key in (
        "pressure_evictions",
        "pool_exhaustions",
        "short_writes",
        "busy_observations",
    ):
        metric(key, delta(a.get("diagnostics") or {}, diagnostics, key), tel)
    for key in (
        "peak_pending_bytes",
        "peak_pending_transfers",
        "peak_ready_rx",
        "packet_owned_peak",
        "adc_dma_peak",
        "gpio_dma_peak",
    ):
        metric(key, (b.get("diagnostics") or {}).get(key), tel)
    for key in ("packet_ready_high_water", "packet_transmit_high_water"):
        v = device_b.get(key)
        metric(key, int(v) if v is not None else None, tel)
    metric("host_queue_high_water_blocks", b.get("host_queue_high_water_blocks"), short)
    metric(
        "host_queue_high_water_bytes",
        b.get("host_queue_high_water_bytes"),
        "native reader reports queue depth in blocks",
    )
    for key in (
        "adc_item_queue_drops",
        "gpio_item_queue_drops",
        "adc_block_queue_drops",
        "gpio_block_queue_drops",
        "host_event_queue_drops",
        "loss_report_queue_drops",
        "stale_blocks_discarded",
        "boundary_blocks_discarded",
    ):
        metric(
            key,
            delta(a.get("reader", {}), b.get("reader", {}), key),
            "SDK queue counter unavailable",
        )
    transfers = [x.get("transfers") or {} for x in (a, b)]
    tuning = req.get("buffer_tuning")
    if (tuning or "sweep" in req["case"]) and a and b:
        host = req["controls"]["vendor"]
        if any(any(t.get(k) != v for k, v in host.items()) for t in transfers):
            errors.append(
                "observed USB transfer configuration differs from tuning request"
            )
        if req["transport"] == "webusb" and (
            b.get("host_queue_high_water_bytes", 0)
            > host["transfer_bytes"] * host["in_transfers"]
            or b.get("in_requests_high_water", 0) > host["in_transfers"]
        ):
            errors.append("WebUSB transfer pool exceeded its configured bound")
    bins = None
    if all("in_length_bins" in x for x in transfers):
        bins = [
            int(y) - int(x)
            for x, y in zip(*(t["in_length_bins"] for t in transfers), strict=True)
        ]
        if min(bins) < 0:
            raise CounterReset("USB completion counters decreased")
    metric(
        "in_completion_length_bins",
        bins,
        "USB completion sizes unavailable on this path",
    )
    for key in (
        "in_completions",
        "out_completions",
        "in_short_completions",
        "out_short_completions",
        "in_timeouts",
        "out_timeouts",
    ):
        value = (
            sum(bins)
            if key == "in_completions" and bins is not None
            else delta(*transfers, key)
        )
        metric(key, value, "completion class unavailable on this path")
    for key in ("checksum_errors", "sequence_errors", "parser_errors"):
        metric(key, delta(a, b, key), short)
    pairs = delta(a, b, "gpio_transition_pairs")
    changed = delta(a, b, "gpio_changed_pairs")
    metric("gpio_frame_prefix_pairs", pairs, short)
    metric(
        "gpio_frame_prefix_changed_fraction",
        changed / pairs if pairs and changed is not None else None,
        "no adjacent GPIO pair observed at a frame prefix",
    )
    pairs = delta(a, b, "gpio_adjacent_pairs")
    changes = delta(a, b, "gpio_adjacent_changes")
    fraction = changes / pairs if pairs and changes is not None else None
    metric(
        "gpio_adjacent_changed_fraction",
        fraction,
        "no measured adjacent GPIO pairs",
    )
    workload = req["case"].get("workload") or req["context"].get("input_condition")
    if not req["simulate"] and a and b:
        if workload == "static" and fraction != 0:
            errors.append("declared static input changed or lacked samples")
        if workload == "high-transition":
            ref = req.get("reference") or {}
            if (
                fraction is None
                or fraction < 0.5
                or ("sweep" not in req["case"] and not ref.get("gpio_measured_hz"))
                or (
                    ref.get("gpio_measured_hz")
                    and ("gpio_transition_hz" in ref or "sweep" not in req["case"])
                    and ref.get("gpio_transition_hz", 0) / ref["gpio_measured_hz"] < 0.5
                )
            ):
                errors.append(
                    "high-transition input requires at least one change per two adjacent samples in both reference and capture"
                )
    metric(
        "verified_capacity_frames",
        delta(a, b, "verified_capacity_frames"),
        "outside capacity workload",
    )
    metric(
        "generator_cycles",
        delta(a, b, "generator_cycles"),
        "per-frame DWT measurement requires a physical capacity image",
    )
    if workload == "capacity":
        if a and b and not metrics["verified_capacity_frames"]:
            errors.append("no verified capacity frames in measured window")
        for stream in ("adc", "gpio"):
            metric(
                stream + "_device_items_s",
                None,
                "unpaced synthetic timestamps are logical only",
            )
    latency = raw.get("status_latency", {})
    if raw.get("status_latency_samples_seconds"):
        samples = BoundedLatency()
        for sample in raw["status_latency_samples_seconds"]:
            samples.add(sample)
        latency = samples.summary()
    metric("status_p95_seconds", latency.get("p95_seconds"), short)
    metric("status_max_seconds", latency.get("maximum_seconds"), short)
    metric(
        "stop_latency_seconds", raw.get("stop_latency_seconds"), "STOP did not complete"
    )

    ref = req.get("reference")
    for s in ("adc", "gpio"):
        rate = None if not ref or req["simulate"] else ref.get(s + "_measured_hz")
        metric(
            s + "_reference_hz",
            rate,
            "no independent physical reference measurement for stream",
        )
    required = [
        "host_window_seconds",
        "wire_bytes",
        "useful_payload_bytes",
        "stop_latency_seconds",
        "checksum_errors",
        "sequence_errors",
        "parser_errors",
    ]
    for stream in ("gpio", "adc"):
        if stream == "gpio" or req["case"]["streams"] == "combined":
            required.extend(
                (
                    stream + "_items",
                    stream + "_items_dropped",
                    stream + "_frames_dropped",
                )
            )
    incomplete = [name for name in required if metrics[name] is None]
    if req["transport"] == "webusb":
        loss_fields = {
            "final_loss": (
                "missing_items",
                "sequence_errors",
                "checksum_errors",
                "parser_errors",
            )
        }
    else:
        if raw.get("gaps") is None:
            incomplete.append("gaps")
        elif raw["gaps"]:
            errors.append("host reported sequence or queue gaps")
        loss_fields = {
            "final_parser": ("corruption_events", "checksum_errors"),
            "final_reader": (
                "host_block_queue_drops",
                "host_event_queue_drops",
                "loss_report_queue_drops",
            ),
        }
    for source, fields in loss_fields.items():
        for field in fields:
            value = (raw.get(source) or {}).get(field)
            if value is None:
                incomplete.append(f"{source}.{field}")
            elif int(value):
                errors.append(f"{source} reported {field}")
    started = raw.get("started_ns")
    if started is None:
        incomplete.append("started_ns")
    elif (
        a.get("time_ns") is not None
        and (a["time_ns"] - started) / 1e9 < req["warmup_seconds"]
    ):
        errors.append("incomplete warmup duration")
    if elapsed is not None and elapsed / 1e9 < req["duration"]:
        errors.append("incomplete measured duration")
    for key in (
        "checksum_errors",
        "sequence_errors",
        "parser_errors",
        "adc_items_dropped",
        "adc_frames_dropped",
        "gpio_items_dropped",
        "gpio_frames_dropped",
    ):
        if metrics[key]:
            errors.append("measured window reported " + key)

    final_status = raw.get("final_status", {})
    run_ids = set()
    for name, status, expected in (
        ("begin", device_a, DeviceState.RUNNING),
        ("end", device_b, DeviceState.RUNNING),
        ("final", final_status, DeviceState.STOPPED),
    ):
        if status.get("run_id") is None:
            incomplete.append(name + " run_id")
        else:
            run_ids.add(status["run_id"])
        if status.get("state") is None:
            incomplete.append(name + " state")
        elif status["state"] != expected:
            errors.append(f"{name} status differs from {expected.name}")
    if len(run_ids) > 1:
        errors.append("status run ID changed during capture")
    if final_status.get("pending_frames") is None:
        incomplete.append("final pending_frames")
    elif final_status["pending_frames"]:
        errors.append("STOP left pending frames")
    for key, value in final_status.items():
        if (
            value
            and (
                key.endswith(
                    ("_errors", "_error_events", "_deadline_drops", "_resource_drops")
                )
                or key in ("packet_invalid_operations", "packet_encoding_rejections")
            )
            and int(value)
        ):
            errors.append("firmware reported " + key)

    host = raw["host"]
    usb = raw.get("usb", {})
    observed = {k: req["context"].get(k) for k in req["required_equal_observations"]}
    observed.update(
        host,
        hardware_serial=raw.get("board", {}).get("hardware_serial"),
        applied_settings_hex=raw.get("applied_settings_hex"),
        runtime_version=raw.get("browser", host["runtime_version"]),
        evidence_kind="simulation" if req["simulate"] else "physical",
        parser_sha256=req["page_sha256"]
        if req["transport"] == "webusb"
        else req["sdk_sha256"],
        host_controls_sha256=req["controls_sha256"],
        benchmark_policy_sha256=req["policy_sha256"],
    )
    for key, field in (
        ("usb_port_path", "port_path"),
        ("usb_controller", "controller"),
        ("negotiated_speed_mbps", "negotiated_mbps"),
        ("usb_configuration_value", "configuration_value"),
    ):
        if usb.get(field) is not None:
            observed[key] = usb[field]
    if raw.get("usb_configuration_value") is not None:
        observed["usb_configuration_value"] = raw["usb_configuration_value"]
    if workload in ("capacity", "read-pause", "lease-expiry", "reset-reconnect"):
        observed.update(
            stimulus_configuration=req["stimulus"], stimulus_id=req["stimulus"]
        )
    elif req["simulate"]:
        observed.update(
            stimulus_configuration=req["stimulus"],
            stimulus_id=req["page_sha256"]
            if req["transport"] == "webusb"
            else req["case"]["fixture_seed"],
        )
    board = raw.get("board", {})
    if (
        a
        and b
        and (
            board.get("simulated") is not req["simulate"]
            or board.get("hardware_serial") != req["hardware_serial"]
            or raw.get("applied_settings_hex") != req["case"]["v3_settings_hex"]
            or (
                not req["simulate"]
                and board.get("build_id") != req["build"]["build_id"]
            )
        )
    ):
        errors.append("observed INFO or settings differ from immutable request")
    unavailable = raw.get("unavailable")
    if incomplete and not unavailable:
        unavailable = "missing measurement evidence: " + ", ".join(incomplete)
    correctness = None
    if "sweep" in req["case"]:
        for field in ("pressure_evictions", "pool_exhaustions"):
            if metrics[field]:
                errors.append(f"rate screen reported {field}")
        if (
            metrics["stop_latency_seconds"] is not None
            and metrics["stop_latency_seconds"] > req["rate_limits"]["max_stop_seconds"]
        ):
            errors.append("STOP exceeded rate-sweep deadline")
        correctness = capture_checks(req, raw, metrics, errors)
        if unavailable and correctness["result"] == "VERIFIED":
            correctness["result"] = "UNVERIFIED"
    result = "OBSERVED"
    if errors:
        result = "FAILED"
    elif unavailable:
        result = "UNVERIFIED"
    return {
        "request_id": req["request_id"],
        "cell": req["cell"],
        "repetition": req["repetition"],
        "phase": req["phase"],
        "evidence_kind": "simulation" if req["simulate"] else "physical",
        "result": result,
        **({"capture_correctness": correctness} if correctness else {}),
        "errors": errors,
        "unavailable": unavailable,
        "metrics": metrics,
        "null_reasons": missing,
        "request": req,
        "provenance": provenance,
        "board": raw.get("board"),
        "observations": observed,
        "missing_comparison_fields": [
            k for k in req["required_equal_observations"] if observed[k] is None
        ],
        "scheduled_duration": req["duration"] == req["window_seconds"]
        and req["warmup_seconds"] == req["excluded_warmup_seconds"],
        "workload": workload or "acquisition",
        "recovery": raw.get("recovery"),
        "loss_evidence": {
            k: raw.get(k)
            for k in (
                "final_status",
                "gaps",
                "final_reader",
                "final_parser",
                "final_loss",
            )
        },
    }


def summarize(runs):
    groups = defaultdict(list)
    seen = set()
    for req, raw, provenance in runs:
        if req["request_id"] in seen:
            raise ValueError("duplicate run identity")
        seen.add(req["request_id"])
        try:
            row = normalize(req, raw, provenance)
        except CounterReset as error:
            failed = {
                **raw,
                "begin": {},
                "end": {},
                "errors": [*raw["errors"], str(error)],
            }
            row = normalize(req, failed, provenance)
        # Keep even incomplete/corrupt cells in their stratum. Job and repetition IDs vary within it.
        key = [
            req[k]
            for k in (
                "cell",
                "phase",
                "simulate",
                "hardware_serial",
                "duration",
                "warmup_seconds",
                "context_sha256",
                "policy_sha256",
                "build",
                "sdk_sha256",
                "page_sha256",
                "collector_sha256",
            )
        ]
        key.append(req.get("buffer_tuning"))
        key.append(row["observations"])
        if not req["simulate"] and row["missing_comparison_fields"]:
            key.append(req["request_id"])
        groups[json.dumps(key, sort_keys=True)].append(row)
    summaries = []
    for rows in groups.values():
        first = rows[0]
        reps = [r["repetition"] for r in rows]
        if len(set(reps)) != len(reps):
            raise ValueError("duplicate repetition within benchmark condition")
        complete = sorted(reps) == ([1, 2, 3] if first["phase"] == "measured" else [0])
        result = (
            "FAILED"
            if any(r["result"] == "FAILED" for r in rows)
            else "UNVERIFIED"
            if not complete
            or (
                first["evidence_kind"] == "physical"
                and first["missing_comparison_fields"]
            )
            or any(
                r["result"] != "OBSERVED" or not r["scheduled_duration"] for r in rows
            )
            else "OBSERVED"
        )
        summary = {}
        for name in first["metrics"]:
            values = [
                r["metrics"][name]
                for r in rows
                if isinstance(r["metrics"][name], (int, float))
            ]
            if values:
                summary[name] = {
                    "n": len(values),
                    "mean": fmean(values),
                    "stddev_population": pstdev(values),
                    "min": min(values),
                    "max": max(values),
                }
        summaries.append(
            {
                "cell": first["cell"],
                "phase": first["phase"],
                "evidence_kind": first["evidence_kind"],
                "result": result,
                "request_ids": [r["request_id"] for r in rows],
                "metrics": summary,
                **(
                    {"buffer_tuning": first["request"]["buffer_tuning"]}
                    if "buffer_tuning" in first["request"]
                    else {}
                ),
            }
        )
    all_rows = [r for rows in groups.values() for r in rows]
    return {
        "schema_version": 1,
        "kind": "composite-usb-benchmark-results",
        "units": "Decimal MB/s. Wire counts inbound transport bytes including control replies. Useful bytes are decoded samples. One ADC item is a pair, one GPIO item a word. Device cadence uses index and tick spans. Queue peaks are cumulative through the ending snapshot. IN length bin i counts completions whose byte count has bit length i.",
        "runs": all_rows,
        **(
            {"buffer_selection": select_buffers(all_rows)}
            if any("buffer_tuning" in r["request"] for r in all_rows)
            else {}
        ),
        "groups": summaries,
    }


def publish(runs, directory):
    report = summarize(runs)
    title = "Composite USB benchmark windows"
    lines = [
        "---",
        "type: report",
        f"title: {title}",
        f"created: {runs[0][1]['created']}",
        "tags: [usb, benchmark]",
        "related: ['[[composite-usb-platforms]]']",
        "---",
        "",
        "# " + title,
        "",
        report["units"],
        "",
        "| Run | Cell | Evidence | Result | Useful MB/s | Wire MB/s |",
        "|---|---|---|---|---:|---:|",
    ]
    for r in report["runs"]:
        m = r["metrics"]
        lines.append(
            " | ".join(
                [
                    r["request_id"],
                    r["cell"],
                    r["evidence_kind"],
                    r["result"],
                    *(
                        f"{m[k]:.4f}" if m[k] is not None else "—"
                        for k in ("useful_payload_MB_s", "wire_MB_s")
                    ),
                ]
            )
        )
    lines += [
        "",
        "## Repetitions",
        "",
        "| Cell / runs | Metric | n | Mean | SD | Min | Max |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for g in report["groups"]:
        for name, v in g["metrics"].items():
            lines.append(
                f"{g['cell']} ({', '.join(g['request_ids'])}) | {name} | {v['n']} | {v['mean']:.6g} | "
                f"{v['stddev_population']:.6g} | {v['min']:.6g} | {v['max']:.6g}"
            )
    rate_rows = [r for r in report["runs"] if "capture_correctness" in r]
    if rate_rows:
        lines += [
            "",
            "## Rate-screen capture correctness",
            "",
            "| Run | Capture | Stream | Requested Hz | Independent Hz | Checked words | Mismatches |",
            "|---|---|---|---:|---:|---:|---:|",
        ]
        for row in rate_rows:
            check = row["capture_correctness"]
            for stream, fields in check.get("streams", {"—": {}}).items():
                values = [
                    fields.get(key)
                    for key in (
                        "requested_hz",
                        "independent_hz",
                        "values_checked",
                        "mismatches",
                    )
                ]
                lines.append(
                    " | ".join(
                        [
                            row["request_id"],
                            check["result"],
                            stream,
                            *("—" if v is None else str(v) for v in values),
                        ]
                    )
                )
    if "buffer_selection" in report:
        lines += ["", "## Transfer and buffer tuning", ""]
        for r in report["runs"]:
            cfg = r["request"].get("buffer_tuning")
            if cfg:
                host = cfg["host"]
                lines.append(
                    f"- {r['request_id']} · {cfg['firmware_profile']} · "
                    f"{host['in_transfers']} × {host['transfer_bytes']} bytes"
                )
        comparisons = report["buffer_selection"]["comparisons"]
        if not comparisons:
            lines.append("- Retained control. No measured physical comparison.")
        for choice in comparisons:
            cfg = choice["selected"]
            label = (
                f"{cfg['firmware_profile']} · {cfg['host']['in_transfers']} × "
                f"{cfg['host']['transfer_bytes']} bytes"
                if cfg
                else "retain control"
            )
            lines.append(
                f"- {choice['cell']} · {label} ({', '.join(choice['request_ids'])})"
            )
    lines += ["", "## Retained evidence", ""]
    for r in report["runs"]:
        lines.append(
            f"- {r['request_id']} · {r['provenance']['directory']} · raw SHA-256 `{r['provenance']['raw_sha256']}`"
        )
        for msg in r["errors"] + ([r["unavailable"]] if r["unavailable"] else []):
            lines.append("  - " + msg)
    evidence.atomic_write_text(
        directory / "results.json", evidence.canonical_json_text(report)
    )
    evidence.atomic_write_text(directory / "results.md", "\n".join(lines) + "\n")
    return report
