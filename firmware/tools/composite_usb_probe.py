#!/usr/bin/env python3
"""Capture protocol-v3 simulation evidence for the composite USB experiment."""

from __future__ import annotations

import argparse
import os
import shlex
import subprocess
import sys
from datetime import datetime
from itertools import product
from pathlib import Path

from thingdone_daq import ThingDAQ
from thingdone_daq._generated import protocol_v3_constants as v3
from thingdone_daq.simulator_v3 import SimulatedV3Device

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from firmware.tools import build_firmware
from firmware.tools import experiment_evidence as evidence
from firmware.tools.composite_usb_capture import capture, capture_scenarios
from firmware.tools.composite_usb_report import render
from firmware.tools.composite_usb_transport import (
    BATCHED,
    PACKET_FRAGMENTED,
    SimulatedBulkTransport,
    host_transport,
)

CONFIG = ROOT / "experiments/composite-usb.json"


def settings_cases(config, capabilities, *, source, cpu_profile, seed):
    """Resolve the common GPIO/ADC matrix against a v3 capability table."""
    for inputs, stream, encoding in product(
        config["inputs"], config["streams"], config["encodings"]
    ):
        settings = capabilities.select_settings(
            adc={"digital-only": False, "combined": True}[stream],
            gpio=True,
            source=source,
            cpu_profile=cpu_profile,
            gpio_sample_rate_hz=config["gpio_sample_rate_hz"],
            adc_pair_rate_hz=config["adc_pair_rate_hz"],
            aux_bank_mode=v3.AuxBankMode[inputs["aux_bank_mode"]],
            gpio_policy=v3.GpioPolicy[encoding["gpio_policy"]],
            adc_policy=v3.AdcPolicy[encoding["adc_policy"]],
        )
        if settings.gpio_width_bits != inputs["gpio_width_bits"]:
            raise ValueError(
                "configured input width differs from advertised bank width"
            )
        yield {
            "gpio_width_bits": settings.gpio_width_bits,
            "streams": stream,
            **encoding,
            "pattern_seed": seed ^ inputs["pattern_seed"],
            "v3_settings_hex": settings.to_bytes().hex(),
        }


def make_plan(
    config: dict,
    *,
    seed: int,
    frame_count: int,
    queue_capacity: int,
    fake_libusb: bool = False,
) -> dict:
    if config["schema_version"] != 1 or config["protocol_version"] != 3:
        raise ValueError("expected composite USB schema 1 and wire protocol v3")
    limits = config["simulation"]
    transport = SimulatedBulkTransport(
        SimulatedV3Device(), policy=PACKET_FRAGMENTED, queue_capacity=queue_capacity
    )
    with ThingDAQ.open(
        host_transport(transport, fake_libusb=fake_libusb),
        max_buffered_blocks=limits["max_buffered_blocks"],
        max_buffered_events=limits["max_buffered_events"],
        max_pending_requests=limits["max_pending_requests"],
    ) as daq:
        info = daq.device_info
        if (
            not info.simulated
            or info.clocks.cpu_clock_hz != config["firmware"]["cpu_clock_hz"]
        ):
            raise ValueError(
                "simulator identity or CPU profile differs from configuration"
            )
        capabilities = daq.get_capabilities()
        cases = list(
            settings_cases(
                config,
                capabilities,
                source=v3.Source.SYNTHETIC,
                cpu_profile=info.clocks.cpu_profile,
                seed=seed,
            )
        )
    return {
        "schema_version": 1,
        "kind": "composite-usb-run-plan",
        "backend": "fake-libusb" if fake_libusb else "byte-stream",
        "evidence_kind": "simulation",
        "baseline_commit": config["baseline_commit"],
        "simulator_build_id": info.build_id,
        "seed": seed,
        "frame_count": frame_count,
        "queue_capacity_bytes": queue_capacity,
        "cases": cases,
    }


def run_acquisition(plan: dict, config: dict) -> dict:
    runs = []
    for case, slow in capture_scenarios(plan):
        pair = []
        for name, policy in (
            ("packet-fragmented", PACKET_FRAGMENTED),
            ("batched", BATCHED),
        ):
            result = capture(
                case,
                policy=policy,
                frame_count=3 if slow else plan["frame_count"],
                capacity=plan["queue_capacity_bytes"],
                limits=config["simulation"],
                slow=slow,
                fake_libusb=plan.get("backend") == "fake-libusb",
            )
            result["chunk_policy"] = name
            pair.append(result)
        if any(pair[0][s] != pair[1][s] for s in ("adc", "gpio")):
            for result in pair:
                result["errors"].append(
                    "chunk policies disagree on logical samples or stream counters"
                )
                result["passed"] = False
        runs.extend(pair)
    commit = subprocess.check_output(
        ["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True
    ).strip()
    return {
        "schema_version": 1,
        "kind": "composite-usb-acquisition",
        "backend": plan.get("backend", "byte-stream"),
        "evidence_kind": plan["evidence_kind"],
        "source_commit": commit,
        "source_sha256": build_firmware.source_fingerprint(
            [
                *Path(__file__).parent.glob("composite_usb_*.py"),
                *(ROOT / "daq_api/src/thingdone_daq").rglob("*.py"),
                Path(evidence.__file__),
                Path(build_firmware.__file__),
            ]
        ),
        "configuration_sha256": evidence.sha256_file(CONFIG),
        "baseline_commit": plan["baseline_commit"],
        "simulator_build_id": plan["simulator_build_id"],
        "seed": plan["seed"],
        "cases": runs,
        "passed": all(run["passed"] for run in runs),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--simulate",
        required=True,
        action="store_true",
        help="use the offline v3 persona",
    )
    parser.add_argument(
        "--fake-libusb",
        action="store_true",
        help="route the simulated wire through the SDK vendor session and asynchronous transfer pool",
    )
    parser.add_argument("--output", required=True, type=Path, help="output directory")
    parser.add_argument(
        "--seed", type=int, help="unsigned 32-bit pattern seed modifier"
    )
    parser.add_argument(
        "--frame-count", type=int, help="requested data frames per case"
    )
    parser.add_argument(
        "--queue-capacity", type=int, help="simulated host byte queue capacity"
    )
    parser.add_argument(
        "--markdown", type=Path, help="also publish the simulated summary at this path"
    )
    args = parser.parse_args(argv)
    if args.markdown and args.markdown.suffix.lower() != ".md":
        parser.error("--markdown requires a .md file")
    config = evidence.load_json_object(CONFIG)
    defaults = config["simulation"]
    seed = defaults["seed"] if args.seed is None else args.seed
    frames = defaults["frame_count"] if args.frame_count is None else args.frame_count
    capacity = (
        defaults["queue_capacity_bytes"]
        if args.queue_capacity is None
        else args.queue_capacity
    )
    if not 0 <= seed <= 0xFFFFFFFF:
        parser.error("--seed must be an unsigned 32-bit integer")
    if frames <= 0 or capacity <= 0:
        parser.error("--frame-count and --queue-capacity must be positive")
    plan = make_plan(
        config,
        seed=seed,
        frame_count=frames,
        queue_capacity=capacity,
        fake_libusb=args.fake_libusb,
    )
    path = args.output / "run-plan.json"
    evidence.atomic_write_text(path, evidence.canonical_json_text(plan))
    report = run_acquisition(plan, config)
    # Record a replay from the worktree root, including resolved defaults.
    replay = [
        "python",
        "firmware/tools/composite_usb_probe.py",
        "--simulate",
        "--output",
        os.path.relpath(args.output.resolve(), ROOT),
        "--seed",
        str(seed),
        "--frame-count",
        str(frames),
        "--queue-capacity",
        str(capacity),
    ]
    if args.fake_libusb:
        replay.append("--fake-libusb")
    if args.markdown:
        replay.extend(["--markdown", os.path.relpath(args.markdown.resolve(), ROOT)])
    report.update(
        created=datetime.now().astimezone().date().isoformat(),
        reproduction_command=shlex.join(replay),
    )
    console, html, markdown = render(report, plan)
    result_path = args.output / "acquisition.json"
    evidence.atomic_write_text(result_path, evidence.canonical_json_text(report))
    evidence.atomic_write_text(args.output / "acquisition.html", html)
    if args.markdown:
        evidence.atomic_write_text(args.markdown, markdown)
    print(console)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
