"""Offline release schedule. Each row is one separately restorable job."""

import shlex

from firmware.tools.native_transitions import INPUTS, transition_cases
from firmware.tools.release140_cases import fingerprint, settings_for
from firmware.tools.release140_static import CELL

PAGES = {1: 4, 2: 5, 4: 0, 8: 6, 12: 7, 16: 8, 20: 9, 24: 10}
STIMULI = (
    "constant",
    "long",
    "sparse",
    "tie",
    "alternating",
    "dense",
    "burst-short",
    "burst-nominal",
    "burst-long",
)


def cell(rate, width=8, streams="gpio", codec="raw", adc=0):
    return {
        "source": "hardware",
        "width": width,
        "streams": streams,
        "codecs": codec,
        "adc_policy": adc,
        "gpio_rate_hz": rate * 1000000,
        "rate_profile": PAGES[rate],
    }


def schedule():
    rows = []

    def add(
        name,
        cells,
        seconds=10,
        *,
        rep=1,
        transport="usb",
        warmup=5,
        mode="baseline",
        stimulus="unstimulated",
        profile=None,
    ):
        transitions = mode == "transitions"
        budget = (
            len(cells) * (seconds * (2 if transitions else 1) + warmup + 8) + 45 + 180
        )
        if budget > 850:
            raise ValueError("split job to preserve rollback")
        rows.append(
            {
                "stage": stage,
                "name": name,
                "repetition": rep,
                "cells": cells,
                "duration": seconds,
                "warmup": warmup,
                "transport": transport,
                "experiment": mode,
                "stimulus": stimulus,
                "profile": profile or transport,
                "in_transfers": 8,
                "transfer_bytes": 16384,
                "read_size": 65536,
                "planned_program_seconds": budget,
                "rollback_seconds": 180,
            }
        )

    for stage in ("control", "candidate", "final"):
        add(
            "serial-1m",
            [
                cell(1, w, "combined", c, int(c == "compressed"))
                for w in (8, 16)
                for c in ("raw", "compressed")
            ],
            15,
            transport="serial",
            warmup=3,
        )
        add("usb-1m", [cell(1, 16, "combined")])
        for rate in (2, 4, 8):
            add(f"usb-{rate}m", [cell(rate)])
        add("usb-8m-long", [cell(8)], 60)
        for transport in ("serial", "usb"):
            add(
                transport + "-transitions",
                transition_cases(),
                1,
                transport=transport,
                warmup=0,
                mode="transitions",
            )
        if stage == "control":
            continue
        for label, (streams, width) in INPUTS.items():
            for compressed in (False, True):
                codec = "compressed" if compressed and streams != "adc" else "raw"
                adc = int(compressed and streams != "gpio")
                add(
                    label + ("-compressed" if compressed else "-raw"),
                    [cell(1, width, streams, codec, adc)],
                    60,
                )
        for rate in (2, 4):
            for codec in ("raw", "compressed"):
                for adc in (0, 1):
                    add(
                        f"combined-{rate}m-{codec}-adc{adc}",
                        [cell(rate, 8, "combined", codec, adc)],
                        60,
                    )

    for stage in ("trial", "final"):

        def windows(name, c, mode, stimulus, profile="usb", stage=stage):
            slots = [(10, 1), (60, 1), (60, 2)]
            if stage == "final":
                slots.append((600, 1))
            for duration, rep in slots:
                add(
                    f"{name}-{duration}s",
                    [c],
                    duration,
                    rep=rep,
                    mode=mode,
                    stimulus=stimulus,
                    profile=profile,
                )

        for rate in (8, 12):
            for codec in ("raw", "compressed"):
                for stimulus in ("unstimulated", "counter", "walking", *STIMULI):
                    windows(
                        f"gpio8-{rate}m-{codec}-{stimulus}",
                        cell(rate, codec=codec),
                        "rle",
                        stimulus,
                    )
        for profile, rates in (("gpio4", (8, 12)), ("flexio4", (8, 12, 16, 20, 24))):
            for rate in rates:
                for stimulus in ("unstimulated", "counter"):
                    windows(
                        f"{profile}-{rate}m-{stimulus}",
                        cell(rate, 4),
                        profile,
                        stimulus,
                        profile,
                    )
        for bank in ("control", "walk"):
            windows(
                "static-" + bank,
                dict(CELL, bank=bank),
                "static",
                "unstimulated",
                "static",
            )
    for mode in ("read-pause", "lease-expiry", "reset-reconnect"):
        add(
            mode,
            [dict(cell(1, 16), source="synthetic")],
            mode=mode,
            stimulus="synthetic",
        )
    for rate in (2, 4):
        add(f"webusb-{rate}m", [cell(rate)], mode="webusb")
    return rows


def plan(root, revision, simulated):
    rows = schedule()
    for row in rows:
        if row["experiment"] != "transitions":
            row["settings"] = [settings_for(c).to_bytes().hex() for c in row["cells"]]
        row["slot"] = fingerprint([revision, simulated, row])
        row["evidence"] = str(root / "jobs" / row["slot"])
        base = [".venv/bin/python", "-m", "firmware.tools.release140_bench"]
        flags = [
            "--root",
            str(root.parent if simulated else root),
            "--stage",
            row["stage"],
            "--case",
            row["name"],
            "--repetition",
            str(row["repetition"]),
        ]
        if simulated:
            flags.append("--simulate")
        for action in ("run", "grade"):
            row[action] = shlex.join([*base, action, *flags])
    return {"revision": revision, "simulated": simulated, "jobs": rows}
