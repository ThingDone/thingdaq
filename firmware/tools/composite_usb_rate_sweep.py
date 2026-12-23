"""Plan or execute one ordered composite rate sweep using the retained window collector."""

import argparse
from dataclasses import replace
from pathlib import Path

from thingdone_daq._generated import protocol_v3_constants as v3
from thingdone_daq.models_v3 import V3Rate, V3Settings
from thingdone_daq.protocol_v3 import V3FrameValidationError

from firmware.tools import experiment_evidence as evidence
from firmware.tools.composite_usb_benchmark import make_plan


def rate_sweeps(plan):
    """Each stratum has its own control, source, pin condition and encoding."""
    sweeps = {}
    rates = sorted(
        # Stock sweeps must not opt into GPIO8 qualification by enum growth.
        map(V3Rate.from_bytes, v3.RATE_PROFILES + v3.EXPERIMENTAL_RATE_PROFILES),
        key=lambda r: r.gpio_sample_rate_hz,
    )
    for case in plan["workload_cells"].values():
        workload = case["workload"]
        if case["required_mbps"] != 480 or case["condition"] == "native-serial":
            continue
        if workload != "capacity" and workload != (
            "high-transition" if case["gpio_policy"] == "RAW" else "static"
        ):
            continue
        series = f"{case['condition']}-{case['streams']}-gpio{case['gpio_width_bits']}-{workload}"
        settings = V3Settings.from_bytes(bytes.fromhex(case["v3_settings_hex"]))
        cells = {}
        for rate in rates[:1] if workload == "capacity" else rates:
            # Higher rate pages can support a subset of the control tuples.
            try:
                selected = replace(
                    settings,
                    rate_profile=rate.rate_profile,
                    gpio_sample_rate_hz=rate.gpio_sample_rate_hz,
                )
            except V3FrameValidationError as error:
                if error.error_code != v3.ErrorCode.UNSUPPORTED_CONFIGURATION:
                    raise
                continue
            if (
                rate.rate_profile == v3.RateProfile.ADC_1MHZ_GPIO_8MHZ
                and selected.to_bytes() not in v3.EXPERIMENTAL_CONFIGURATIONS
            ):
                continue
            ident = f"rate/{series}/{rate.gpio_sample_rate_hz}"
            cells[ident] = {
                **case,
                "sweep": series,
                "rate_profile": int(rate.rate_profile),
                "gpio_sample_rate_hz": rate.gpio_sample_rate_hz,
                "v3_settings_hex": selected.to_bytes().hex(),
            }
        if series in sweeps:
            raise ValueError(f"duplicate rate sweep {series}")
        sweeps[series] = cells
    return sweeps


def reference_patterns(reference, case, run_id):
    if not reference:
        return {}
    if not isinstance(reference, dict):
        raise TypeError("expected an independent reference object")
    if (
        reference.get("request_id") != run_id
        or reference.get("v3_settings_hex") != case["v3_settings_hex"]
    ):
        raise ValueError("rate reference must match this request ID and exact tuple")
    patterns = reference.get("periodic_words_from_sample_zero", {})
    if not isinstance(patterns, dict):
        raise TypeError("expected independent sample-zero-aligned periodic words")
    for stream, pattern in patterns.items():
        if stream not in ("gpio", "adc") or (
            stream == "adc" and case["streams"] != "combined"
        ):
            raise ValueError("reference contains an inactive stream")
        limit = (1 << case["gpio_width_bits"]) - 1 if stream == "gpio" else 0x0FFF0FFF
        if (
            not isinstance(pattern, list)
            or not 1 <= len(pattern) <= 4096
            or any(
                type(word) is not int or word < 0 or word & ~limit for word in pattern
            )
        ):
            raise ValueError(f"invalid {stream} periodic reference words")
    return patterns


def capture_checks(req, raw, metrics, errors):
    """An instrument provides cadence and the sample-zero-aligned expected words."""
    if req["case"]["workload"] == "capacity":
        return {"result": "NOT_APPLICABLE"}
    case = req["case"]
    missing = []
    streams = {}
    for stream in ("gpio", "adc") if case["streams"] == "combined" else ("gpio",):
        nominal = case["gpio_sample_rate_hz"] if stream == "gpio" else 1_000_000
        reference = metrics[stream + "_reference_hz"]
        device = metrics[stream + "_device_items_s"]
        a, b = raw.get("begin", {}), raw.get("end", {})
        checked = int(b.get("checked", {}).get(stream, 0)) - int(
            a.get("checked", {}).get(stream, 0)
        )
        mismatches = b.get("mismatches", {}).get(stream)
        if mismatches is not None:
            mismatches = int(mismatches)
        streams[stream] = {
            "requested_hz": nominal,
            "independent_hz": reference,
            "timestamp_derived_hz": device,
            "values_checked": checked,
            "mismatches": mismatches,
        }
        if (
            req["simulate"]
            or stream not in a.get("checked", {})
            or checked != metrics[stream + "_device_index_span"]
            or reference is None
            or device is None
            or checked <= 0
            or not req["reference_patterns"].get(stream)
            or mismatches is None
        ):
            missing.append(stream)
        if mismatches:
            errors.append(f"{stream} samples disagree with independent reference")
        for label, hz in (
            ("device timestamps", device),
            ("independent reference", reference),
        ):
            if (
                hz is not None
                and abs(hz - nominal) * 1e6
                > nominal * req["rate_limits"]["cadence_tolerance_ppm"]
            ):
                errors.append(f"{stream} {label} outside cadence tolerance")
    result = "FAILED" if errors else "UNVERIFIED" if missing else "VERIFIED"
    return {
        "result": "UNVERIFIED" if req["simulate"] else result,
        "streams": streams,
        "applied_timing": raw.get("applied_timing"),
    }


def run_series(cells, measure):
    control = next(iter(cells))
    for cell in cells:
        result = measure(cell, "screen")
        if result != "PASS":
            if cells[cell]["workload"] != "capacity":
                measure(control, "recovery")
            break


def main(argv=None):
    from firmware.tools import collect_composite_benchmark as collector

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--series", help="omit to list the ordered sweeps")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--build-manifest", type=Path)
    parser.add_argument("--buffer-profile", choices=collector.BUFFER_PROFILES)
    parser.add_argument("--hardware-serial")
    parser.add_argument(
        "--inputs",
        type=Path,
        help="JSON keyed by screen-Hz or recovery-Hz, each with context/reference file paths",
    )
    parser.add_argument("--simulate", action="store_true")
    parser.add_argument("--browser-profile", type=Path)
    parser.add_argument("--duration", type=float)
    parser.add_argument("--warmup", type=float)
    args = parser.parse_args(argv)
    plan = make_plan()
    sweeps = rate_sweeps(plan)
    if args.series is None:
        collector.write_json(args.output, sweeps)
        return 0
    if not args.build_manifest or not args.hardware_serial:
        parser.error("execution requires --build-manifest and --hardware-serial")
    if args.series not in sweeps:
        parser.error("unknown series")
    if not args.simulate and (args.duration is not None or args.warmup is not None):
        parser.error("physical rate screens use the frozen window duration and warmup")
    cells = sweeps[args.series]
    inputs = evidence.load_json_object(args.inputs) if args.inputs else {}
    for step, files in inputs.items():
        if not isinstance(files, dict) or files.keys() - {"context", "reference"}:
            parser.error(f"invalid input file mapping for {step}")
    args.output.mkdir(exist_ok=False, parents=True)
    rows = []

    def measure(cell, role):
        case = cells[cell]
        key = f"{role}-{case['gpio_sample_rate_hz']}"
        directory = args.output / key
        run_id = f"{args.output.name}-{args.series}-{key}"
        command = [
            "collect",
            "--cell",
            cell,
            "--transport",
            plan["policy"]["conditions"][case["condition"]]["transport"],
            "--hardware-serial",
            args.hardware_serial,
            "--build-manifest",
            str(args.build_manifest),
            "--run-id",
            run_id,
            "--repetition",
            "0",
            "--output",
            str(directory),
        ]
        for name in ("duration", "warmup", "browser_profile", "buffer_profile"):
            value = getattr(args, name)
            if value is not None:
                command.extend(["--" + name.replace("_", "-"), str(value)])
        for name, value in inputs.get(key, {}).items():
            command.extend(["--" + name, str(args.inputs.parent / value)])
        if args.simulate:
            command.append("--simulate")
        attempt = {"role": role, "cell": cell, "directory": key, "request_id": run_id}
        try:
            collector.main(command)
            row = evidence.load_json_object(directory / "results.json")["runs"][0]
        except (OSError, ValueError) as exc:
            # A rejected manifest or reference can fail before a window opens.
            # Keep its identity and still run the recovery control.
            result = "FAILED"
            attempt.update(error=str(exc), capture_correctness={"result": "UNVERIFIED"})
        else:
            result = row["result"]
            correctness = row["capture_correctness"]
            if result == "OBSERVED":
                result = (
                    "PASS"
                    if args.simulate
                    or correctness["result"] in ("VERIFIED", "NOT_APPLICABLE")
                    else "UNVERIFIED"
                )
            attempt.update(
                capture_correctness=correctness,
                raw_sha256=row["provenance"]["raw_sha256"],
            )
        rows.append({**attempt, "result": result})
        collector.write_json(
            args.output / "sweep.json",
            {"series": args.series, "simulation": args.simulate, "attempts": rows},
        )
        return result

    run_series(cells, measure)
    if any(row["result"] == "FAILED" for row in rows):
        return 1
    return 2 if any(row["result"] == "UNVERIFIED" for row in rows) else 0


if __name__ == "__main__":
    raise SystemExit(main())
