"""Offline release scheduling and host-delivery packet regressions."""

import json
from collections import Counter
from pathlib import Path

import pytest

from firmware.tests.test_release140_packet import REV, campaign, run, save
from firmware.tools import release140_plan as planner
from firmware.tools.native_transitions import transition_cases
from firmware.tools.release140_plan import cell
from tools import release140_packet as packet

CODECS = ("raw", "compressed")
ENDURANCE = ((10, 1), (60, 1), (60, 2), (600, 1))
RECOVERY = ("read-pause", "lease-expiry", "reset-reconnect")
LEGACY = {f"combined-4m-{codec}-adc{adc}" for codec in CODECS for adc in (0, 1)}


def usb140_assignment():
    return {
        "release_scope": {
            "playbook": "USB140",
            "vcc_logging": {
                "require_job_option": "vcc_logging",
                "affected_high_bandwidth_jobs": {"vcc_logging": False},
                "unrelated": "omit",
            },
        }
    }


def test_usb140_plan_binds_only_affected_slots(tmp_path):
    original = planner.plan(tmp_path, REV, False)
    owner = usb140_assignment()
    save(tmp_path / "assignment.json", owner)
    document = planner.plan(tmp_path, REV, False)
    save(tmp_path / "plan.json", document)
    affected = {
        (stage, name, 1)
        for stage in ("control", "candidate", "final")
        for name in ("usb-8m", "usb-8m-long")
    } | {("final", f"gpio8-8m-raw-unstimulated-{s}s", rep) for s, rep in ENDURANCE}
    for old, row in zip(original["jobs"], document["jobs"], strict=True):
        assert "vcc_logging" not in old
        key = row["stage"], row["name"], row["repetition"]
        if key in affected:
            assert row["vcc_logging"] is False
            assert row["slot"] != old["slot"]
            assert row["evidence"] == str(tmp_path / "jobs" / row["slot"])
        else:
            assert row == old
    rows = list(
        packet.supporting_plan(tmp_path, REV, ("control", "candidate")).values()
    )
    rows += packet.schedule(
        tmp_path,
        {
            "revision": REV,
            "assignment": owner,
            "qualification_scope": packet.DELIVERY,
            "images": {"serial": {}, "composite": {}},
        },
    )
    assert len(rows) == 59
    assert {
        (r["stage"], r["name"], r["repetition"]) for r in rows if "vcc_logging" in r
    } == affected
    next(r for r in document["jobs"] if "vcc_logging" in r)["vcc_logging"] = 0
    save(tmp_path / "plan.json", document)
    with pytest.raises(ValueError, match="changed or simulated"):
        packet.supporting_plan(tmp_path, REV, ("control",))


@pytest.mark.parametrize("value", [None, True, 0, "false", "missing"])
def test_usb140_cannot_fall_back_to_logging(tmp_path, value):
    owner = usb140_assignment()
    policy = owner["release_scope"]["vcc_logging"]
    if value == "missing":
        del owner["release_scope"]["vcc_logging"]
    else:
        policy["affected_high_bandwidth_jobs"]["vcc_logging"] = value
    save(tmp_path / "assignment.json", owner)
    with pytest.raises(ValueError, match="vcc_logging"):
        planner.plan(tmp_path, REV, False)


def test_usb140_replay_rejects_default_logging_campaign(tmp_path, monkeypatch):
    f, q = campaign(tmp_path, monkeypatch, scope=packet.DELIVERY, trials=())
    f["assignment"].update(usb140_assignment())
    verdict, _ = run(tmp_path, q)
    assert verdict["verdict"] == "HOLD"
    assert verdict["reasons"] == dict.fromkeys(
        ("10", "13"), "vcc_logging differs from assignment"
    )


@pytest.mark.parametrize("stage", ["control", "candidate", "final"])
def test_host_delivery_workloads(tmp_path, stage):
    if stage == "final":
        freeze = {
            "revision": REV,
            "qualification_scope": packet.DELIVERY,
            "images": {"serial": {}, "composite": {}},
        }
        rows = packet.schedule(tmp_path, freeze)
    else:
        save(tmp_path / "plan.json", planner.plan(tmp_path, REV, False))
        rows = list(packet.supporting_plan(tmp_path, REV, (stage,)).values())

    jobs = {(r["name"], r["repetition"]): r for r in rows}
    assert len(jobs) == len(rows) == len({r["slot"] for r in rows})

    def check(name, cells, seconds, *, rep=1, mode="baseline", warmup=5):
        row = jobs.pop((name, rep))
        transport = "serial" if name.startswith("serial-") else "usb"
        assert row["stage"] == stage
        assert row["profile"] == row["transport"] == transport
        assert (row["duration"], row["warmup"]) == (seconds, warmup)
        assert row["experiment"] == mode
        assert row["stimulus"] == ("synthetic" if mode in RECOVERY else "unstimulated")
        assert row["cells"] == cells
        if mode != "transitions":
            assert row["settings"] == [
                packet.settings_for(c).to_bytes().hex() for c in cells
            ]

    check(
        "serial-1m",
        [
            cell(1, w, "combined", c, adc)
            for w in (8, 16)
            for adc, c in enumerate(CODECS)
        ],
        15,
        warmup=3,
    )
    check("usb-1m", [cell(1, 16, "combined")], 10)
    for rate in (2, 4, 8):
        check(f"usb-{rate}m", [cell(rate)], 10)
    check("usb-8m-long", [cell(8)], 60)
    transitions = transition_cases()
    assert len(transitions) == 40
    for transport in ("serial", "usb"):
        check(f"{transport}-transitions", transitions, 1, mode="transitions", warmup=0)

    if stage != "control":
        for adc, codec in enumerate(CODECS):
            check(f"adc-{codec}", [cell(1, streams="adc", adc=adc)], 60)
            for width in (8, 16):
                check(f"gpio{width}-{codec}", [cell(1, width, codec=codec)], 60)
                check(
                    f"adc+gpio{width}-{codec}",
                    [cell(1, width, "combined", codec, adc)],
                    60,
                )
        for codec in CODECS:
            for adc in (0, 1):
                check(
                    f"combined-2m-{codec}-adc{adc}",
                    [cell(2, 8, "combined", codec, adc)],
                    60,
                )

    if stage == "final":
        assert [
            (r["duration"], r["repetition"]) for r in rows if r["experiment"] == "rle"
        ] == list(ENDURANCE)
        for seconds, rep in ENDURANCE:
            check(
                f"gpio8-8m-raw-unstimulated-{seconds}s",
                [cell(8)],
                seconds,
                rep=rep,
                mode="rle",
            )
        for mode in RECOVERY:
            check(mode, [dict(cell(1, 16), source="synthetic")], 10, mode=mode)
    assert not jobs, sorted(jobs)


@pytest.mark.parametrize("stage", ["candidate", "final"])
def test_bench_excludes_retired_cases(tmp_path, stage):
    # Check the raw plan as well as packet selection. Static-bank research
    # uses a separate profile and is outside the stock release schedule.
    rows = planner.plan(tmp_path, REV, False)["jobs"]
    names = {r["name"] for r in rows if r["stage"] == stage}
    assert not names & LEGACY


def test_packet_accepts_reduced_host_delivery_plan(tmp_path, monkeypatch):
    _, q = campaign(tmp_path, monkeypatch, scope=packet.DELIVERY, trials=())
    result = packet.read(tmp_path / "controls/results.json")
    assert Counter(r["job"]["stage"] for r in result["jobs"]) == {
        "control": 8,
        "candidate": 22,
    }
    verdict, sources = run(tmp_path, q)
    assert verdict["verdict"] == "GO", verdict
    validation = json.loads(packet.render(verdict, sources)["release-validation.json"])
    assert validation["physical_jobs"] == validation["restorations"] == 29


def test_packet_rejects_superseded_campaign(tmp_path, monkeypatch):
    # Generate a self-consistent old plan with real slots, counts and matching
    # qualification seals. Only the schedule used to collect the jobs differs.
    schedule = planner.schedule

    def previous():
        rows = []
        for row in schedule():
            if row["name"] in LEGACY:
                continue
            rows.append(row)
            if row["name"] == "combined-2m-compressed-adc1":
                rows.extend(
                    dict(
                        row,
                        name=f"combined-4m-{codec}-adc{adc}",
                        cells=[cell(4, 8, "combined", codec, adc)],
                    )
                    for codec in CODECS
                    for adc in (0, 1)
                )
        return rows

    with monkeypatch.context() as old:
        old.setattr(planner, "schedule", previous)
        _, q = campaign(tmp_path, monkeypatch, scope=packet.DELIVERY, trials=())
    assert packet.read(tmp_path / "controls/results.json")["physical_jobs"] == 34
    assert len(q["cases"]) == 33
    verdict, _ = run(tmp_path, q)
    assert verdict["verdict"] == "HOLD"
    assert verdict["reasons"] == {
        "10": "changed or simulated campaign plan",
        "13": "missing or changed mandatory slots",
    }


@pytest.mark.parametrize("stage", ["control", "candidate", "final"])
@pytest.mark.parametrize("fault", ["stale", "missing", "duplicate", "substitution"])
def test_packet_rejects_changed_delivery_rows(tmp_path, monkeypatch, stage, fault):
    f, q = campaign(tmp_path, monkeypatch, scope=packet.DELIVERY, trials=())
    if stage == "final":
        path = Path(f["case_plan"])
        rows = json.loads(path.read_text())
        records = q["cases"]
    else:
        path = tmp_path / "controls/results.json"
        result = packet.read(path)
        records = result["jobs"]
        rows = [r["job"] for r in records]

    target = "usb-4m" if stage == "control" else "combined-2m-compressed-adc1"
    i = next(
        i
        for i, row in enumerate(rows)
        if row["stage"] == stage and row["name"] == target
    )
    if fault == "stale":
        rows[i]["slot"] = packet.fingerprint(["old revision", rows[i]])
    elif fault == "missing":
        rows.pop(i)
        records.pop(i)
    elif fault == "duplicate":
        j = next(
            j
            for j, row in enumerate(rows)
            if row["stage"] == stage and row["name"] == "usb-8m"
        )
        rows[i], records[i] = rows[j], records[j]
    else:
        # Keep the name and slot, but swap the actual workload and its wire bytes.
        replacement = (
            cell(8) if stage == "control" else cell(4, 8, "combined", "compressed", 1)
        )
        rows[i].update(
            cells=[replacement],
            settings=[packet.settings_for(replacement).to_bytes().hex()],
        )

    # Update counts and seals so the selector itself must detect the change.
    if stage == "final":
        q["plan_sha256"] = packet.sha(save(path, rows))
        if fault == "stale":
            records[i]["slot"] = rows[i]["slot"]
        q["physical_attempts"] = q["physical_passes"] = len(rows)
        reason = {"13": "missing or changed mandatory slots"}
    else:
        result["physical_jobs"] = result["verified_restorations"] = len(rows)
        save(path, result)
        reason = {
            "10": "incomplete control or candidate results"
            if fault == "missing"
            else "missing, repeated or changed control slot"
        }
    verdict, _ = run(tmp_path, q)
    assert verdict["verdict"] == "HOLD"
    assert verdict["reasons"] == reason
