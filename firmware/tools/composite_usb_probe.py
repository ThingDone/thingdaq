#!/usr/bin/env python3
"""Resolve the composite USB acquisition plan against the offline v3 persona."""

from __future__ import annotations

import argparse
import sys
from itertools import product
from pathlib import Path

from thingdone_daq import ThingDAQ
from thingdone_daq._generated import protocol_v3_constants as v3
from thingdone_daq.simulator_v3 import SimulatedV3Device

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from firmware.tools import experiment_evidence as evidence
from firmware.tools.composite_usb_transport import (
    PACKET_FRAGMENTED,
    SimulatedBulkTransport,
)

CONFIG = ROOT / "experiments/composite-usb.json"


def make_plan(
    config: dict, *, seed: int, frame_count: int, queue_capacity: int
) -> dict:
    if config["schema_version"] != 1 or config["protocol_version"] != 3:
        raise ValueError("expected composite USB schema 1 and wire protocol v3")
    limits = config["simulation"]
    cases = []
    transport = SimulatedBulkTransport(
        SimulatedV3Device(), policy=PACKET_FRAGMENTED, queue_capacity=queue_capacity
    )
    with ThingDAQ.open(
        transport,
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
        for inputs, stream, encoding in product(
            config["inputs"], config["streams"], config["encodings"]
        ):
            settings = capabilities.select_settings(
                adc={"digital-only": False, "combined": True}[stream],
                gpio=True,
                source=v3.Source.SYNTHETIC,
                cpu_profile=info.clocks.cpu_profile,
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
            cases.append(
                {
                    "gpio_width_bits": settings.gpio_width_bits,
                    "streams": stream,
                    **encoding,
                    "pattern_seed": seed ^ inputs["pattern_seed"],
                    "v3_settings_hex": settings.to_bytes().hex(),
                }
            )
    return {
        "schema_version": 1,
        "kind": "composite-usb-run-plan",
        "evidence_kind": "simulation",
        "baseline_commit": config["baseline_commit"],
        "simulator_build_id": info.build_id,
        "seed": seed,
        "frame_count": frame_count,
        "queue_capacity_bytes": queue_capacity,
        "cases": cases,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--simulate",
        required=True,
        action="store_true",
        help="use the offline v3 persona",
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
    args = parser.parse_args(argv)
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
    plan = make_plan(config, seed=seed, frame_count=frames, queue_capacity=capacity)
    args.output.mkdir(parents=True, exist_ok=True)
    path = args.output / "run-plan.json"
    path.write_text(evidence.canonical_json_text(plan), encoding="utf-8")
    print(
        f"Simulation preflight verified {len(plan['cases'])} v3 configurations. Plan in {path}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
