"""Regrade immutable attempts before measuring delivery limits."""

import json
import math
from copy import deepcopy
from pathlib import Path

import pytest
from thingdone_daq import ThingDAQ

from firmware.tests import test_release140_grade as worker
from firmware.tests.test_release140_static import add_bank_evidence, scope_observation
from firmware.tools import release140_admission as admission
from firmware.tools import release140_bench as bench
from firmware.tools import release140_series as ranking
from firmware.tools.release140_grade import BANK_BYTES, fixture, grade
from firmware.tools.release140_replay import FULL
from firmware.tools.release140_report import physical

capture = worker.capture
campaign = worker.campaign


def packed_observations(cell, flex, binding, raw):
    with ThingDAQ.simulated(
        protocol_version=3, experimental_rates=True, gpio4_packed=True, flexio4=flex
    ) as daq:
        profile = daq.get_capabilities(cell["rate_profile"]).gpio4_profile
    raw["gpio4_profile"] = json.loads(json.dumps(profile))
    if not flex:
        return
    clock = {
        "gpio_capture_id": 5,
        "gpio_capture_root_hz": 96000000,
        "gpio_capture_compare": 0xF05,
    }
    binding["build_flags"] = ["--flexio4"]
    binding["capture"] = {
        "profile": raw["gpio4_profile"],
        "hz": cell["gpio_rate_hz"],
        "samples_per_request": 8,
        "clock": clock,
    }
    raw["gpio_capture_id"] = 5
    for status in raw["begin"]["status"], raw["end"]["status"], raw["final_status"]:
        status.update(clock, encoding=3, page_mask=31, gpio_shifter_overflows=0)


@pytest.fixture
def physical_jobs(tmp_path, capture, monkeypatch):
    """Exercise the report and reducer together using offline job records."""
    slots = bench.plan(tmp_path, "a" * 40, False)["jobs"]
    rows, summaries = [], {}
    monkeypatch.setattr(
        admission,
        "validate_result",
        lambda meta, data: (data["native_request"], data["submission"]),
    )

    def run(name, rep=1, fault=None):
        spec = next(
            s
            for s in slots
            if s["stage"] == "trial" and s["name"] == name and s["repetition"] == rep
        )
        seed, data, raw = deepcopy(capture)
        data.pop("case_id")
        data["test_id"] = f"{name}-{rep}"
        binding = {
            k: seed[k] for k in ("build", "board", "cpus", "recovery", "build_flags")
        }
        binding["options"] = {}
        meta = {"spec": spec, "binding": binding, "attempt": data["test_id"]}
        cell = spec["cells"][0]
        experiment = spec["experiment"]
        seed["duration"] = spec["duration"]
        # Both four-lane backends use the packed reader snapshots.
        worker.worker_case(
            (seed, data, raw),
            cell,
            spec["settings"][0],
            experiment="gpio4" if cell["width"] == 4 else experiment,
        )
        if cell["width"] == 4:
            packed_observations(cell, experiment == "flexio4", binding, raw)
        case = next(bench.windows(meta))
        worker.bind_request(case, data)
        digest = data["evidence"][0]["request_sha256"]
        job = Path(spec["evidence"]) / "job"
        job.mkdir(parents=True)
        bench.record(job / "provenance.json", {"request_sha256": digest})
        if experiment == "static":
            add_bank_evidence(cell, raw)
            if cell["bank"] == "walk" and fault != "missing":
                obs = scope_observation(digest, raw["run_id"])
                if fault == "unlinked":
                    obs["run_id"] += 1
                elif fault == "levels":
                    obs["levels"][-1] = 0
                elif fault == "release":
                    obs["released_high_z"][0] = False
                elif fault == "partial":
                    del obs["released_high_z"]
                bench.record(job / "reference.json", {"outputs": obs})
        return physical(meta, data, rows, summaries)

    return run, rows, summaries


def test_verified_static_delivery_delta(physical_jobs):
    run, rows, summaries = physical_jobs
    for seconds, rep in ((10, 1), (60, 1), (60, 2)):
        for mode in ("control", "walk"):
            result = run(f"static-{mode}-{seconds}s", rep)
            assert result["verdict"] == "PASS", result["reasons"]
            assert not result["rankable"]
    groups, matches = ranking.series(rows, summaries)
    assert len(matches) == 3
    for match in matches:
        assert match["contrast"] == "static"
        first, last = match["arms"]
        assert first["arm"] == "control" and last["arm"] == "walk"
        assert last["attempt"] == first["attempt"].replace("control", "walk")
        seconds = 10 if "10s" in first["attempt"] else 60
        assert match["last_minus_first"] == {
            "cpu_percent": 10,
            "gpio_items_s": 0,
            "wire_MB_s": pytest.approx(9 * BANK_BYTES / (seconds * 1e6)),
        }
    for group in groups:
        assert all(v is None for v in group["bounds_hz"].values())
        for window in group["rates"][4000000]["windows"].values():
            for attempt in window["attempts"]:
                assert attempt["cadence"] == attempt["pin_values"] == "UNVERIFIED"
                if group["profile"]["bank"] == "walk":
                    assert attempt["output"] == "PASS"


@pytest.mark.parametrize(
    "fault", ["missing", "unlinked", "partial", "levels", "release"]
)
def test_static_requires_linked_levels_and_release(physical_jobs, fault):
    run, rows, summaries = physical_jobs
    run("static-control-10s")
    walk = run("static-walk-10s", fault=fault)
    expected = "FAIL" if fault in ("levels", "release") else "UNVERIFIED"
    assert walk["verdict"] == expected
    groups, (match,) = ranking.series(rows, summaries)
    assert match["last_minus_first"] is None
    assert all(v is None for g in groups for v in g["bounds_hz"].values())
    group = next(g for g in groups if g["profile"]["bank"] == "walk")
    [attempt] = group["rates"][4000000]["windows"][10]["attempts"]
    assert attempt["output"] == expected


@pytest.mark.parametrize("fault", ["throttled", "incomplete", "simulated", "stale"])
def test_static_regrade_vetoes_delta(physical_jobs, fault):
    run, rows, summaries = physical_jobs
    run("static-control-10s")
    run("static-walk-10s")
    control, walk = summaries.values()
    if fault == "throttled":
        control["unthrottled"] = False
    elif fault == "incomplete":
        del control["evidence"][0]["raw"]["stop_counters"]
    elif fault == "simulated":
        walk["evidence"][0]["raw"]["board"]["simulated"] = True
    elif fault == "stale":
        walk["reference"]["outputs"]["request_sha256"] = "f" * 64
    _, (match,) = ranking.series(rows, summaries)
    assert match["last_minus_first"] is None


@pytest.mark.parametrize("name", ["gpio8-8m-raw", "gpio4-8m", "flexio4-8m"])
def test_unstimulated_inputs_stay_unranked(physical_jobs, name):
    run, rows, summaries = physical_jobs
    result = run(name + "-unstimulated-10s")
    assert result["verdict"] == "PASS", result["reasons"]
    assert not result["rankable"]
    (group,), _ = ranking.series(rows, summaries)
    assert group["bounds_hz"]["screened"] is None
    assert group["bounds_hz"]["independent_repeated"] is None
    assert not group["rates"][8000000]["windows"][10]["statistics"]


def compare_gpio8(capture, fault, control_setup=None):
    control, summaries = campaign(capture, control_setup)
    rows, candidate = campaign(capture, fault, experiment="gpio8")
    groups, matches = ranking.series(control + rows, summaries | candidate)
    arms = {g["profile"]["experiment"]: g for g in groups}
    assert arms["control"]["bounds_hz"]["confirmed_600s"] == 8000000
    return rows, arms["gpio8"], matches


def matched_campaign(capture, fault):
    rows, group, matches = compare_gpio8(capture, fault)
    assert len(matches) == len(rows) == 4
    return rows, group, matches


def test_gpio8_worker_totals_bounds(capture):
    def complete(case, summary, raw):
        worker.gpio8_worker_totals(raw)

    rows, group, matches = matched_campaign(capture, complete)
    assert all(r["rankable"] and r["delivery"] == "PASS" for r in rows)
    assert group["bounds_hz"]["confirmed_600s"] == 8000000
    assert all(m["last_minus_first"] is not None for m in matches)


def test_consistent_gpio8_accounting(capture):
    def faster_host(case, summary, raw):
        raw["end"]["cpu_ns"] -= case["duration"] * 100_000_000

    rows, group, matches = matched_campaign(capture, faster_host)
    assert all(r["rankable"] and r["delivery"] == "PASS" for r in rows)
    assert all(r["cadence"] == r["pin_values"] == "UNVERIFIED" for r in rows)
    # The 10 s screen received 19,841 full blocks and consumed one fewer.
    assert rows[0]["metrics"]["gpio_items"] == 19_841 * FULL
    assert group["bounds_hz"]["confirmed_600s"] == 8000000
    assert all(m["last_minus_first"]["cpu_percent"] == -10 for m in matches)


def assert_excluded(capture, fault, verdict):
    assert_windows_excluded(*matched_campaign(capture, fault), verdict)


def assert_windows_excluded(rows, group, matches, verdict):
    bounds = group["bounds_hz"]
    claims = [bounds[k] for k in ("screened", "repeated", "confirmed_600s")]
    deltas = [m["last_minus_first"] for m in matches]
    assert claims == [None] * 3
    assert deltas == [None] * 4
    assert all(r["delivery"] == verdict and not r["rankable"] for r in rows)
    windows = group["rates"][8000000]["windows"]
    assert set(windows) == {10, 60, 600}
    for window in windows.values():
        assert window["verdict"] == verdict
        assert window["excluded"] == len(window["attempts"])
        assert not window["statistics"]
        assert all(a["exclusions"] and not a["metrics"] for a in window["attempts"])


@pytest.mark.parametrize("fault", worker.READER_CONTRADICTIONS)
def test_contradictory_reader_bounds(capture, fault):
    def contradict(case, summary, raw):
        worker.contradict_reader(raw, fault)

    rows, group, matches = matched_campaign(capture, contradict)
    assert_windows_excluded(rows, group, matches, "FAIL")


@pytest.mark.parametrize("fault", ["short", "raw", "inactive"])
def test_contradictory_delivery_bounds(capture, fault):
    def contradict(case, summary, raw):
        worker.gpio8_worker_totals(raw)
        end = raw["end"]
        if fault == "short":
            usb = end["transfers"]
            size = usb["transfer_bytes"]
            # The histogram and short count agree, but the bytes still fill every slot.
            worker.record_short_completion(usb, size - 1, replace_full=True)
            usb["in_bytes"] += 1
            assert usb["in_bytes"] == usb["in_completions"] * size
        elif fault == "raw":
            end["status"]["gpio_logical_bytes_transmitted"] -= 1
        else:
            raw["final_status"].update(
                adc_logical_bytes_transmitted=4,
                adc_encoded_bytes_transmitted=4,
                adc_wire_bytes_transmitted=4 + worker.OVERHEAD,
            )

    rows, group, matches = matched_campaign(capture, contradict)
    assert_windows_excluded(rows, group, matches, "FAIL")


def test_failed_repeat_excludes_only_its_pair(capture):
    def fail_repeat(case, summary, raw):
        worker.gpio8_worker_totals(raw)
        if case["duration"] == 60 and case["repetition"] == 2:
            raw["errors"] = ["failed repetition"]

    rows, group, matches = matched_campaign(capture, fail_repeat)
    bounds = group["bounds_hz"]
    assert bounds["screened"] == 8000000
    assert bounds["repeated"] is bounds["confirmed_600s"] is None
    window = group["rates"][8000000]["windows"][60]
    assert window["verdict"] == "FAIL" and window["excluded"] == 1
    [failed] = [r for r in rows if r["delivery"] == "FAIL"]
    assert failed["case"]["duration"] == 60 and failed["case"]["repetition"] == 2
    assert not failed["rankable"]
    [excluded] = [m for m in matches if m["last_minus_first"] is None]
    assert {"arm": "gpio8", "attempt": failed["attempt"]} in excluded["arms"]


@pytest.mark.parametrize("fault", ["wire", "frames", "index"])
def test_contradictory_gpio8_accounting(capture, fault):
    def contradict(case, summary, raw):
        if fault == "wire":
            raw["end"]["wire_bytes"] = raw["begin"]["wire_bytes"] + 1
        elif fault == "frames":
            raw["final_status"]["gpio_frames_produced"] = 1
            raw["final_reader"]["gpio_frames_received"] = 1
            raw["final_decoded"]["gpio"]["frames"] = 1
        else:
            raw["end"]["streams"]["gpio"]["index"] = (
                raw["begin"]["streams"]["gpio"]["index"] - 1
            )

    assert_excluded(capture, contradict, "FAIL")


@pytest.mark.parametrize(
    "path",
    [
        "end.wire_bytes",
        "final_reader.gpio_frames_received",
        "begin.reader",
        "end.reader.gpio_wire_bytes_received",
        "end.streams.gpio.index",
        "final_status.gpio_items_per_frame",
        "final_status.gpio_max_frame_bytes",
        "final_status.gpio_encoded_bytes_transmitted",
        "final_status.gpio_logical_bytes_transmitted",
        "final_status.gpio_wire_bytes_transmitted",
        "final_reader.gpio_wire_bytes_received",
        "final_reader.bytes_read",
        "final_decoded.gpio.items",
        "begin.streams.gpio.tick",
        "begin.reader.gpio_items_received",
        "end.reader.gpio_frames_received",
        "end.reader.gpio_decoded_bytes_received",
        "end.reader.queued_blocks",
        "end.reader.bytes_read",
    ],
)
def test_omitted_gpio8_accounting(capture, path):
    def omit(case, summary, raw):
        *parents, key = path.split(".")
        for name in parents:
            raw = raw[name]
        del raw[key]

    assert_excluded(capture, omit, "UNVERIFIED")


@pytest.mark.parametrize("missing", [False, True])
def test_regrade_vetoes_legacy_physical_pass(capture, missing):
    rows, summaries = campaign(capture)
    row = rows[0]
    summary = summaries[row["case_id"], row["attempt"]]
    reader = summary["evidence"][0]["raw"]["end"]["reader"]
    if missing:
        del reader["gpio_wire_bytes_received"]
    else:
        reader["gpio_frames_received"] += 1
    result = ranking.assess(row, summary)
    assert row["delivery"] == "PASS"
    assert result["delivery"] == ("UNVERIFIED" if missing else "FAIL")
    assert result["failed"] is not missing
    assert result["exclusions"] and not result["metrics"]


def test_fixture_cannot_be_promoted(capture):
    case = capture[0]
    summary = fixture(case, "offline")
    row = dict(
        case=case,
        case_id=case["case_id"],
        kind="simulation",
        attempt="legacy",
        **grade(case, summary),
    )
    assert row["fixture_check"] == "PASS"
    assert not ranking.assess(row, summary)["metrics"]
    row["rankable"] = True
    assert not ranking.assess(row, summary)["metrics"]


def test_full_campaign_and_missing_soak(capture):
    rows, summaries = campaign(capture)
    groups, _ = ranking.series(rows, summaries)
    bounds = groups[0]["bounds_hz"]
    assert (
        bounds["screened"] == bounds["repeated"] == bounds["confirmed_600s"] == 8000000
    )
    window = groups[0]["rates"][8000000]["windows"][60]
    assert window["statistics"]["cpu_percent"] == {
        "minimum": 50,
        "maximum": 50,
        "median": 50,
    }
    assert ranking.series(rows[::-1], summaries)[0] == groups
    truncated, _ = ranking.series(rows[:-1], summaries)
    assert truncated[0]["bounds_hz"]["confirmed_600s"] is None
    assert truncated[0]["bounds_hz"]["repeated"] == 8000000
    assert not ranking.assess(rows[0])["metrics"]


@pytest.mark.parametrize("delayed", [None, "before", "running", "after"])
def test_endurance_packet_rechecks_temperature(capture, monkeypatch, delayed):
    from firmware.tests.test_composite_usb_window import campaign_window
    from tools.release140_packet import Campaign, check_endurance

    window = campaign_window(monkeypatch, 600, delayed=delayed)

    def populate(case, summary, raw):
        worker.complete_worker_totals(raw)
        if case["duration"] == 600:
            worker.apply_temperature_probes(raw, window)

    rows, summaries = campaign(capture, populate, experiment="rle")
    packet = Campaign("a" * 40, "fixture", {}, set(), rows, summaries)
    jobs = {r["job_id"] for r in rows}
    check_endurance(packet, jobs)
    soak = rows[-1]
    summary = summaries[soak["case_id"], soak["attempt"]]
    raw = summary["evidence"][0]["raw"]
    if delayed:
        probe = next(p for p in raw["temperature_probes"] if p["phase"] == delayed)
        probe["attempts"][0]["status"] = "UNAVAILABLE"
    else:
        raw["temperatures"][0] = None
    assert soak["delivery"] == "PASS"
    replay = ranking.assess(soak, summary)
    assert replay["delivery"] == "FAIL" and not replay["metrics"]
    with pytest.raises(ValueError, match="incomplete rle unstimulated series"):
        check_endurance(packet, jobs)


@pytest.mark.parametrize("fault", ["stop", "counts", "rate", "repeat", "both"])
def test_no_false_confirmation(capture, fault):
    def break_counter(case, summary, raw):
        if case["duration"] != 60 or (case["repetition"] != 2 and fault != "both"):
            return
        if fault == "stop":
            raw.pop("stop_counters")
        elif fault == "counts":
            raw["final_decoded"]["gpio"]["items"] -= 1
        elif fault == "rate":
            raw["end"]["streams"]["gpio"]["items"] *= 100
        else:
            raw["sequence_errors"] = 1

    groups, _ = ranking.series(*campaign(capture, break_counter))
    bounds = groups[0]["bounds_hz"]
    assert bounds["repeated"] is bounds["confirmed_600s"] is None
    assert bounds["first_reproducible_failure"] == (
        8000000 if fault == "both" else None
    )
    w = groups[0]["rates"][8000000]["windows"][60]
    assert w["excluded"] == (2 if fault == "both" else 1)
    assert w["verdict"] == ("UNVERIFIED" if fault == "stop" else "FAIL")


@pytest.mark.parametrize("damage", ["time", "digit", "suffix", "absent", "build", None])
def test_bound_submission(capture, damage):
    rows, summaries = campaign(capture)
    row = rows[0]
    summary = summaries[row["case_id"], row["attempt"]]
    request = summary["native_request"]
    tag = row["submission_tag"]
    if damage == "build":
        request["firmware_sha256"] = "d" * 64
    row["request_sha256"] = summary["evidence"][0]["request_sha256"] = (
        worker.cases.digest((json.dumps(request, sort_keys=True) + "\n").encode())
    )
    saved = summary["submission"]
    if damage == "time":
        saved["created_at"] = math.nextafter(saved["created_at"], math.inf)
    elif damage == "suffix":
        saved["agent_name"] += "0"
    elif damage == "digit":
        saved["agent_name"] = tag[:-9] + format(int(tag[-9], 16) ^ 1, "x") + tag[-8:]
    elif damage == "absent":
        del summary["submission"]
    before = deepcopy(summary)
    if damage:
        with pytest.raises(ValueError, match="submission|native request"):
            ranking.series(rows, summaries)
    else:
        assert ranking.assess(row, summary)["metrics"]
    assert summary == before


@pytest.mark.parametrize(
    "fault",
    [
        "duplicate",
        "job",
        "request",
        "case",
        "metrics",
        "throttled",
        "incomplete",
        "sealed",
        "missing-stop",
        "unbound",
    ],
)
def test_exclusions(capture, fault):
    rows, summaries = campaign(capture)
    row = rows[0]
    summary = summaries[row["case_id"], row["attempt"]]
    if fault == "duplicate":
        rows.append(row)
    elif fault == "job":
        rows.append(dict(row, attempt="copy"))
    elif fault == "request":
        row["request_sha256"] = "other"
    elif fault == "case":
        row["case"]["build"]["hex_sha256"] = "changed"
    elif fault == "metrics":
        row["metrics"]["gpio_items_s"] = 1e12
    elif fault == "throttled":
        summary["resources"]["cpu_throttled_periods"] = 1
    elif fault == "incomplete":
        row.update(kind="incomplete", receipt_sha256="saved", submission_tag="retained")
        attempt = ranking.assess(row)
        assert not attempt["metrics"] and attempt["receipt_sha256"] == "saved"
        return
    elif fault == "sealed":
        row.update(delivery="FAIL", failures=["retained fault"], rankable=False)
        assert ranking.assess(row, summary)["failed"]
    elif fault == "missing-stop":
        del summary["evidence"][0]["raw"]["stop_counters"]
        assert ranking.assess(row, summary)["delivery"] == "UNVERIFIED"
    elif fault == "unbound":
        row.pop("job_id")
    if fault in {"duplicate", "job", "request", "case", "metrics", "unbound"}:
        with pytest.raises(ValueError):
            ranking.series(rows, summaries)
    else:
        assert not ranking.assess(row, summary)["metrics"]


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "loss",
        "reference",
        "throttle",
        "firmware",
        "restore",
        "stage",
        "fallback",
        "duplicate",
    ],
)
def test_independent_repeats(capture, fault):
    def observe(case, summary, raw):
        case["stage"] = "trial"
        second = case["repetition"] == 2
        if second and fault == "firmware":
            case["build"] = dict(case["build"], git_commit="d" * 40)
        if second and fault == "stage":
            case["stage"] = "final"
        worker.add_reference(case, summary, raw)
        worker.bind_request(case, summary)
        summary["reference"]["request_id"] = summary["evidence"][0]["request_sha256"]
        if case["cell"]["rate_profile"] == 7:
            summary["test_id"] += "-fast"
            summary["evidence"][0]["case"] = case["cell"]
            raw["advertised_settings_hex"] = raw["applied_settings_hex"] = case[
                "settings_hex"
            ]
            for snapshot in ("begin", "end"):
                stream = raw[snapshot]["streams"]["gpio"]
                stream["consumed"] = stream["index"]
            count = raw["final_decoded"]["gpio"]["items"]
            summary["reference"].update(
                instrument="counter",
                gpio_edges=count,
                gpio_elapsed_ns=round(count * 1e9 / 12000000),
                gpio_measured_hz=12000000,
            )
            if second:
                raw["sequence_errors"] = 1
        if second:
            if fault == "loss":
                raw["sequence_errors"] = 1
            if fault == "reference":
                del raw["final_checked"]
            if fault == "throttle":
                summary["resources"]["cpu_throttled_periods"] = 1
            if fault == "restore":
                summary["rollback"][0]["build_id"] = "stale"

    rows, summaries = campaign(capture, observe)
    if fault == "fallback":
        fast = deepcopy(capture)
        fast[0]["cell"] = dict(fast[0]["cell"], rate_profile=7, gpio_rate_hz=12000000)
        fast[0]["settings_hex"] = (
            worker.cases.settings_for(fast[0]["cell"]).to_bytes().hex()
        )
        more, evidence = campaign(fast, observe)
        rows.extend(more)
        summaries.update(evidence)
    if fault == "duplicate":
        extra = deepcopy(rows[2])
        extra["attempt"] = extra["job_id"] = "conflicting"
        extra.update(delivery="FAIL", rankable=False)
        extra.pop("submission_tag")
        rows.append(extra)
    groups, _ = ranking.series(rows, summaries)
    if fault == "fallback":
        assert len(groups) == 1
        assert groups[0]["bounds_hz"]["screened"] == 12000000
        assert groups[0]["rates"][12000000]["windows"][60]["verdict"] == "FAIL"
    assert {g["bounds_hz"]["independent_repeated"] for g in groups} == (
        {8000000} if fault in (None, "fallback") else {None}
    )
    for group in groups:
        for hz, rate in group["rates"].items():
            assert rate["independent_repeated"] is (
                hz == 8000000 and fault in (None, "fallback")
            )


def test_best_repeatable_hz():
    def group(experiment, policy, stimulus, *rates, stage="trial"):
        return {
            "profile": {
                "stage": stage,
                "experiment": experiment,
                "policy": policy,
                "stimulus": stimulus,
            },
            "rates": {hz: {"independent_repeated": True} for hz in rates},
        }

    groups = [
        group("rle", "raw", "counter", 8000000, 12000000),
        group("rle", "raw", "walking", 8000000, 12000000),
        group("rle", "compressed", "counter", 8000000, 12000000),
        group("rle", "compressed", "walking", 8000000),
        group("rle", "compressed", "walking", 12000000, stage="final"),
        group("rle", "compressed", "dense", 12000000),
        group("gpio4", "raw", "counter", 8000000),
        group("gpio4", "raw", "walking", 12000000),
        group("flexio4", "raw", "counter", 8000000, 16000000),
    ]
    expected = {
        "gpio8_raw": 12000000,
        "gpio8_rle_auto": 8000000,
        "gpio2_packed": 8000000,
        "flexio4": 16000000,
    }
    assert ranking.best_repeatable_hz(groups) == expected
    assert ranking.best_repeatable_hz(json.loads(json.dumps(groups))) == expected
