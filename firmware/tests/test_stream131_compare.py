"""Offline integrity, qualification and rendering for the eight pinned reports."""

import json
import re
from copy import deepcopy

import pytest

from firmware.tests import test_stream131_campaign
from firmware.tools import stream131_cases as cases
from firmware.tools import stream131_compare as compare
from firmware.tools import stream131_report as report
from firmware.tools import stream131_series as ranking
from firmware.tools.stream131 import FULL, main
from firmware.tools.stream131_cases import ROOT, fingerprint
from firmware.tools.stream131_grade import fixture, grade
from firmware.tools.stream131_report import RESULTS

FLEX = "FLEXIO2_SHIFTBUF3_DMA"

capture = test_stream131_campaign.capture
prepared = test_stream131_campaign.prepared
control_history = test_stream131_campaign.control_history


def retained(name):
    return json.loads((RESULTS / f"{name}.json").read_text())


def physical_row(case, summary):
    return dict(
        case=case,
        case_id=case["case_id"],
        kind="physical",
        job_id=summary["test_id"],
        request_sha256=summary["evidence"][0]["request_sha256"],
        attempt="attempt-" + summary["test_id"],
        **grade(case, summary, summary.get("reference")),
    )


def campaign(seed, fault=None, *, experiment="control"):
    base, template, _ = seed
    rows = []
    summaries = {}
    for seconds, rep in ((10, 1), (60, 1), (60, 2), (600, 1)):
        case = dict(base, duration=seconds, repetition=rep, experiment=experiment)
        case.pop("case_id")
        case["case_id"] = fingerprint(case)
        summary = deepcopy(template)
        summary.pop("case_id")  # Only offline fixtures carry this field.
        summary["test_id"] = f"{experiment}-{seconds}-{rep}"
        raw = summary["evidence"][0]["raw"]
        fresh = fixture(case, "test")["evidence"][0]["raw"]
        for key in (
            "begin",
            "end",
            "final_status",
            "final_reader",
            "final_decoded",
            "request",
        ):
            raw[key] = fresh[key]
        test_stream131_campaign.reader_snapshots(case, raw)
        if fault:
            fault(case, summary, raw)
        row = physical_row(case, summary)
        rows.append(row)
        summaries[case["case_id"], row["attempt"]] = summary
    return rows, summaries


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
        test_stream131_campaign.gpio8_worker_totals(raw)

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


@pytest.mark.parametrize("fault", test_stream131_campaign.READER_CONTRADICTIONS)
def test_contradictory_reader_bounds(capture, fault):
    def contradict(case, summary, raw):
        test_stream131_campaign.contradict_reader(raw, fault)

    rows, group, matches = matched_campaign(capture, contradict)
    assert_windows_excluded(rows, group, matches, "FAIL")


@pytest.mark.parametrize("fault", ["short", "raw", "inactive"])
def test_contradictory_delivery_bounds(capture, fault):
    def contradict(case, summary, raw):
        test_stream131_campaign.gpio8_worker_totals(raw)
        end = raw["end"]
        if fault == "short":
            usb = end["transfers"]
            size = usb["transfer_bytes"]
            # The histogram and short count agree, but the bytes still fill every slot.
            test_stream131_campaign.record_short_completion(
                usb, size - 1, replace_full=True
            )
            usb["in_bytes"] += 1
            assert usb["in_bytes"] == usb["in_completions"] * size
        elif fault == "raw":
            end["status"]["gpio_logical_bytes_transmitted"] -= 1
        else:
            raw["final_status"].update(
                adc_logical_bytes_transmitted=4,
                adc_encoded_bytes_transmitted=4,
                adc_wire_bytes_transmitted=4 + test_stream131_campaign.OVERHEAD,
            )

    rows, group, matches = matched_campaign(capture, contradict)
    assert_windows_excluded(rows, group, matches, "FAIL")


def test_failed_repeat_excludes_only_its_pair(capture):
    def fail_repeat(case, summary, raw):
        test_stream131_campaign.gpio8_worker_totals(raw)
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


def test_tail_mismatch_excludes_independent_bounds(capture):
    def mismatch(case, summary, raw):
        test_stream131_campaign.add_reference(case, summary, raw)
        raw["final_mismatches"]["gpio"] = 1

    rows, group, pairs = compare_gpio8(
        capture, mismatch, test_stream131_campaign.add_reference
    )
    assert all(r["delivery"] == r["cadence"] == "PASS" for r in rows)
    bounds = group["bounds_hz"]
    assert group["profile"]["coverage"] == "unverified"
    assert all(r["pin_values"] == "FAIL" for r in rows)
    assert bounds["screened"] is bounds["repeated"] is bounds["confirmed_600s"] is None
    assert all(p["last_minus_first"] is None for p in pairs)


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
    with pytest.raises(ValueError, match="conflicting grade"):
        ranking.assess(row, summary)


@pytest.mark.parametrize("profile", [6, 7])
@pytest.mark.parametrize("experiment,tail", [("gpio4", 17), ("rle", 3), ("rle", 37)])
def test_branch_payloads(capture, profile, experiment, tail):
    case, summary, raw = capture
    source = next(
        row["case"]
        for row in retained(experiment)["attempts"]
        if row["case"]["cell"]["rate_profile"] == profile
        and row["case"]["cell"]["width"] == (4 if experiment == "gpio4" else 8)
        and row["case"]["cell"]["codecs"]
        == ("compressed" if experiment == "rle" else "raw")
    )
    case["duration"] = 600
    result = test_stream131_campaign.worker_case(
        capture,
        source["cell"],
        source["settings_hex"],
        experiment=experiment,
        tail=tail,
    )
    assert result["rankable"] and result["delivery"] == "PASS"
    assert result["cadence"] == "UNVERIFIED"
    cursor = raw["end"]["streams"]["gpio"]
    assert cursor["index"] > 2**32 and cursor["index"] < cursor["items"]
    assert cursor["tick"] == (None if profile == 7 else cursor["index"])
    if profile == 7:
        cursor["tick"] = cursor["index"]
        assert grade(case, summary)["delivery"] == "FAIL"
        cursor["tick"] = None
    if experiment == "rle":
        final = raw["final_status"]
        fallbacks = final.pop("gpio_codec_raw")
        assert 0 < fallbacks < final["gpio_codec_completed"]
        assert grade(case, summary)["delivery"] == "UNVERIFIED"
        final["gpio_codec_raw"] = final["gpio_codec_completed"]
        assert grade(case, summary)["delivery"] == "FAIL"
        final["gpio_codec_raw"] = fallbacks
    test_stream131_campaign.change_final_payload(raw, "gpio", -1)
    assert grade(case, summary)["delivery"] == "FAIL"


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


@pytest.mark.parametrize(
    "worker_words,coverage",
    [([1, 2], "independent"), ([2, 1], "unverified"), (None, "unverified")],
)
def test_evidence_scopes(capture, worker_words, coverage):
    def mixed(case, summary, raw):
        if case["duration"] == 10:
            raw["end"]["throttled_periods"] = 1
        elif case["duration"] == 600:
            case["stimulus"] = "synthetic"
        elif case["repetition"] == 2:
            test_stream131_campaign.add_reference(case, summary, raw)
            summary["reference"]["periodic_words_from_sample_zero"] = {"gpio": [1, 2]}
            if worker_words is None:
                del raw["request"]["reference_patterns"]
            else:
                raw["request"]["reference_patterns"] = {"gpio": worker_words}

    rows, summaries = campaign(capture, mixed)
    groups, _ = ranking.series(rows + retained("control")["attempts"], summaries)
    profiles = [g["profile"] for g in groups]
    assert len(profiles) == 5
    assert {p["kind"] for p in profiles} == {"synthetic", "physical", "simulation"}
    assert {p["coverage"] for p in profiles} >= {coverage, "unstimulated"}
    assert sum(p["coverage"] == "independent" for p in profiles) == (
        1 if coverage == "independent" else 0
    )
    assert sum(p["throttled"] for p in profiles) == 1
    assert all(g["bounds_hz"]["screened"] is None for g in groups)


def test_missing_output_observation(capture):
    rows, summaries = campaign(capture)
    for name in ("pattern", "static"):
        rows[0]["case"]["experiment"] = name
        result = ranking.assess(rows[0], next(iter(summaries.values())))
        assert (
            not result["metrics"]
            and "missing independent output observations" in result["exclusions"]
        )


def capture_statuses(raw):
    return raw["begin"]["status"], raw["end"]["status"], raw["final_status"]


def physical_screen(capture, experiment, arm, *, tail=None, page=None):
    """Use a pinned case shape with fresh counters and the fake service's recovery."""
    base, summary, raw = capture
    dimension = {
        "static": "bank",
        "pattern": "pattern",
        "flexio4": "backend",
        "zero": "checksum",
        "gpio8": "pins",
        "gpio4": "pins",
        "rle": "policy",
    }
    case = next(
        c
        for c in (r["case"] for r in retained(experiment)["attempts"])
        if c["duration"] == 10
        and c["cell"]["rate_profile"] in ((0, 6) if page is None else (page,))
        and ranking.dimensions(c)[dimension[experiment]] == arm
    )
    case.update({k: base[k] for k in ("board", "cpus", "recovery")})
    del case["case_id"]
    ident = case["case_id"] = fingerprint(compare.sealed_case({"case": case}))
    summary.update(case_id=ident, test_id=f"{experiment}-{arm}")
    raw["board"]["build_id"] = case["build"]["build_id"]
    # Match the pattern branch's four GPIO samples per ADC pair through STOP.
    if experiment == "pattern":
        tail = (4 * ((case["warmup"] + case["duration"]) * 1_000_000 + 32)) % FULL
    test_stream131_campaign.worker_case(
        (case, summary, raw),
        case["cell"],
        case["settings_hex"],
        experiment=experiment,
        tail=tail,
    )
    if experiment in ("flexio4", "zero"):
        for point in (raw["begin"], raw["end"]):
            gpio = point["streams"]["gpio"]
            gpio["consumed"] = gpio["index"]
    if experiment == "flexio4":
        spec = case["capture"]
        raw["gpio4_profile"] = deepcopy(spec["profile"])
        for status in capture_statuses(raw):
            status.update(
                spec["clock"], gpio_shifter_overflows=0, gpio_descriptor_errors=0
            )
    elif experiment == "gpio4" and arm == 4:
        raw["gpio4_profile"] = {
            "pins": [10, 11, 12, 13],
            "gpio2_bits": [0, 2, 1, 3],
            "backend": "GPIO2_PSR_DMA",
            "max_samples": 4032,
            "max_encoded_sample_bytes": 2016,
        }
    elif experiment == "zero":
        raw["integrity_checked"] = arm == "adler32"
    elif experiment == "static":
        raw["request"]["bank"] = {"mode": arm}
        raw["bank"] = bank_readback(arm)
    summary["evidence"][0]["request_sha256"] = fingerprint(raw["request"])
    row = physical_row(case, summary)
    assert row["delivery"] == "PASS" and row["rankable"] and row["recovered"]
    return row, summary, raw


def bank_readback(arm):
    """Phase 08 command replies, including STOP hold and release to inputs."""
    commands = [("status", 0, 0)]
    if arm == "walk":
        commands.append(("enable", 0, 255))
        commands.extend(("write", n, 255) for n in (1, 2, 4, 8, 16, 32, 64, 128, 133))
        commands.extend([("status", 133, 255), ("release", 133, 0), ("status", 133, 0)])
    else:
        commands *= 3
    # Only mutations advance the bank ticket. STATUS echoes the previous one.
    tickets = [2, *range(3, 13), 12, 13, 13] if arm == "walk" else [2, 2, 2]
    return {
        "drive_requests": 10 if arm == "walk" else 0,
        "commands": [
            {
                "name": name,
                "op": ("status", "enable", "write", "release").index(name),
                "ticket": ticket,
                "ns": 1000,
                "advertised": True,
                "hold_on_stop": True,
                "fault": 0,
                "requested": value,
                "latch": value,
                "direction": direction,
            }
            for (name, value, direction), ticket in zip(commands, tickets, strict=True)
        ],
    }


def assert_ineligible(row, summary, *, failed=None):
    result = ranking.assess(row, summary)
    assert result["cadence"] == result["pin_values"] == "UNVERIFIED"
    assert not result["metrics"] and result["exclusions"]
    if failed is not None:
        assert result["failed"] is failed
    return result


def assert_regrade_veto(row, summary, verdict):
    result = ranking.assess(row, summary)
    assert result["delivery"] == verdict
    assert result["failed"] == (verdict == "FAIL")
    assert result["exclusions"] and not result["metrics"]


@pytest.mark.parametrize(
    "experiment,arm",
    [
        ("gpio8", 8),
        ("zero", "zero"),
        ("rle", "compressed"),
        ("gpio4", 4),
        ("flexio4", FLEX),
    ],
)
def test_foreground_page_six(capture, experiment, arm):
    row, summary, raw = physical_screen(capture, experiment, arm, page=6)
    assert ranking.assess(row, summary)["metrics"]
    del raw["end"]["streams"]["gpio"]["consumed"]
    assert_regrade_veto(row, summary, "UNVERIFIED")


@pytest.mark.parametrize("page", [6, 7])
@pytest.mark.parametrize("fault", ["absent", "backend", "permutation"])
def test_packed_gpio4_evidence(capture, page, fault):
    row, summary, raw = physical_screen(capture, "gpio4", 4, page=page)
    assert ranking.assess(row, summary)["metrics"]
    if fault == "absent":
        del raw["gpio4_profile"]
    elif fault == "backend":
        raw["gpio4_profile"]["backend"] = FLEX
    else:
        raw["gpio4_profile"]["gpio2_bits"] = [0, 1, 2, 3]
    assert_regrade_veto(row, summary, "UNVERIFIED" if fault == "absent" else "FAIL")


@pytest.mark.parametrize(
    "fault", ["ticket", "opcode", "binding", "declaration", "missing"]
)
def test_no_drive_status(capture, fault):
    row, summary, raw = physical_screen(capture, "static", "control")
    assert ranking.assess(row, summary)["metrics"]
    last = raw["bank"]["commands"][-1]
    if fault == "ticket":
        last["ticket"] += 1
    elif fault == "opcode":
        last["op"] = 2  # WRITE
    elif fault in ("binding", "declaration"):
        raw["request"]["bank"][fault] = [123, 7] if fault == "binding" else {}
        row["request_sha256"] = summary["evidence"][0]["request_sha256"] = fingerprint(
            raw["request"]
        )
    else:
        del last["ticket"]
    assert_regrade_veto(row, summary, "UNVERIFIED" if fault == "missing" else "FAIL")


def test_walk_grade_seal(capture):
    row, summary, _ = physical_screen(capture, "static", "walk")
    case = row["case"]
    # Mirror the static grader's extra fields, independently of GRADE_KEYS.
    record = dict(
        grade(case, summary),
        case_id=case["case_id"],
        evidence_sha256=fingerprint(summary),
        output="UNVERIFIED",
        output_exclusions=["missing independent output observations"],
        output_rankable=False,
    )
    row.update(record, attempt="attempt-walk")
    pin = retained("inputs")["branches"]["static"]
    pin["records"] = {
        row["attempt"]: {
            "case.json": fingerprint(case),
            "job/summary.json": fingerprint(summary),
            "grade.json": fingerprint(record),
        }
    }
    trees = {k: case[k] for k in ("runner_tree", "sdk_tree", "worker_blob")}
    assert not ranking.assess(row, summary)["metrics"]
    for change in (
        {"output": "PASS"},
        {"output_exclusions": []},
        {"output_rankable": True},
    ):
        with pytest.raises(ValueError, match="stale evidence or grade"):
            compare.validate_row("static", pin, dict(row, **change), trees)
    for key in ("output", "output_exclusions", "output_rankable"):
        incomplete = row.copy()
        del incomplete[key]
        with pytest.raises(ValueError, match="stale evidence or grade"):
            compare.validate_row("static", pin, incomplete, trees)
    compare.validate_row("static", pin, row, trees)


@pytest.mark.parametrize("experiment", ["static", "pattern"])
@pytest.mark.parametrize(
    "fault",
    [
        "absent",
        "fail",
        "linked_fail",
        "stale",
        "other_run",
        "other_case",
        "other_job",
        "other_request",
        "unrelated_failure",
        "malformed",
        "private_failure",
        "incomplete",
        "latch_only",
    ],
)
def test_output_observations(capture, experiment, fault):
    row, summary, raw = physical_screen(capture, experiment, "walk")
    # Even a linked PASS from a named observer supplies no independent samples.
    observation = {
        "verdict": "PASS",
        "case_id": row["case_id"],
        "job_id": row["job_id"],
        "request_sha256": row["request_sha256"],
        "run_id": raw["run_id"],
        "observer": "logic-analyzer",
    }
    if fault == "fail":
        observation = {"verdict": "FAIL"}
    elif fault == "linked_fail":
        observation.update(verdict="FAIL", reason="wrong output state")
    elif fault == "stale":
        observation["expires_at"] = 1
    elif fault == "other_run":
        observation["run_id"] += 1
    elif fault == "other_case":
        observation["case_id"] = "0" * 64
    elif fault == "other_job":
        observation["job_id"] = "job-unrelated"
    elif fault == "other_request":
        observation["request_sha256"] = "f" * 64
    elif fault == "unrelated_failure":
        observation.update(job_id="other", verdict="FAIL", reason="other failure")
    elif fault == "malformed":
        observation = ["PASS"]
    elif fault == "private_failure":
        observation.update(verdict="FAIL", reason="details at /private/record")
    elif fault == "latch_only":
        observation.update(observer="latch", latch=133 if experiment == "static" else 8)
    if fault != "absent":
        summary["output_observations"] = observation
    result = assert_ineligible(row, summary)
    assert result["delivery"] == "PASS"  # Host delivery is an independent result.
    assert result["failed"] is (fault in ("linked_fail", "private_failure"))
    assert result["output"] == ("FAIL" if result["failed"] else "UNVERIFIED")
    if fault == "linked_fail":
        assert "wrong output state" in result["exclusions"]
    if fault in ("private_failure", "unrelated_failure"):
        assert observation["reason"] not in str(result)
    if fault.startswith("other_") or fault == "unrelated_failure":
        assert "unlinked output observation" in result["exclusions"]


@pytest.mark.parametrize("experiment,arm", [("static", "control"), ("pattern", "off")])
def test_no_drive_input_delivery(capture, experiment, arm):
    row, summary, _ = physical_screen(capture, experiment, arm)
    result = ranking.assess(row, summary)
    assert result["delivery"] == "PASS" and not result["failed"]
    assert result["cadence"] == result["pin_values"] == "UNVERIFIED"
    assert result["metrics"] and not result["exclusions"]
    assert "output" not in result


@pytest.mark.parametrize(
    "arm,prepare,writes,finish", [("control", 1, 0, 2), ("walk", 3, 9, 3)]
)
def test_static_worker_replies(capture, arm, prepare, writes, finish):
    row, summary, raw = physical_screen(capture, "static", arm)
    # One STATUS in the window. Each bank ACK has a 48-byte envelope and
    # 16-byte payload. enable() also queries the bank before taking ownership.
    raw["status_latency"] = {"count": 1}
    for key, count, replies in (("begin", prepare, 1), ("end", prepare + writes, 2)):
        p = raw[key]
        p["wire_bytes"] += 64 * count
        p["reader"].update(
            bytes_read=p["wire_bytes"], responses_matched=replies + count
        )
    final = raw["final_reader"]
    count = prepare + writes + finish
    final["bytes_read"] += 64 * count
    final["responses_matched"] = 4 + count
    row = physical_row(row["case"], summary)
    result = ranking.assess(row, summary)
    assert result["delivery"] == "PASS"
    assert bool(result["metrics"]) == (arm == "control")
    final["responses_matched"] -= 1
    assert (
        "responses_matched"
        in assert_ineligible(row, summary, failed=True)["exclusions"]
    )


@pytest.mark.parametrize(
    "fault", ["missing", "request", "drive", "direction", "fault", "write"]
)
def test_static_control_requires_idle_bank(capture, fault):
    row, summary, raw = physical_screen(capture, "static", "control")
    if fault == "missing":
        del raw["bank"]
    elif fault == "request":
        raw["request"]["bank"]["mode"] = "walk"
    elif fault == "drive":
        raw["bank"]["drive_requests"] = 1
    elif fault == "write":
        raw["bank"]["commands"][1]["name"] = "write"
    else:
        raw["bank"]["commands"][-1][fault] = 1
    assert_ineligible(row, summary, failed=fault != "missing")


@pytest.mark.parametrize("fault", ["program", "arm", "bank"])
def test_pattern_off_conflict(capture, fault):
    row, summary, raw = physical_screen(capture, "pattern", "off")
    if fault == "program":
        row["case"]["program"] = [0, 1, [[1, 1]]]
    elif fault == "arm":
        raw["pattern"] = {"arm_requests": 1}
    else:
        raw["request"]["bank"] = {"mode": "walk"}
    assert_ineligible(row, summary, failed=True)


@pytest.mark.parametrize("field", ["case_id", "test_id", "request_sha256"])
def test_unrelated_output_job(capture, field):
    row, summary, _ = physical_screen(capture, "static", "walk")
    record = summary["evidence"][0] if field == "request_sha256" else summary
    record[field] = "different"
    with pytest.raises(ValueError, match="unrelated job"):
        ranking.assess(row, summary)


ALTERNATE_CLOCK = {"gpio_capture_root_hz": 80_000_000, "gpio_capture_compare": 0xF04}


@pytest.mark.parametrize(
    "backend,page,alternate",
    [
        ("GPIO2_PSR_DMA", 6, False),
        ("GPIO2_PSR_DMA", 7, False),
        *((FLEX, p, False) for p in range(6, 11)),
        (FLEX, 6, True),
    ],
)
def test_capture_readback(capture, backend, page, alternate):
    row, summary, raw = physical_screen(capture, "flexio4", backend, page=page)
    if alternate:
        # Phase 07 permits reuse of an exact PLL3 root if stable through STOP.
        for status in capture_statuses(raw):
            status.update(ALTERNATE_CLOCK)
    result = ranking.assess(row, summary)
    assert result["metrics"] and not result["exclusions"]
    assert result["cadence"] == result["pin_values"] == "UNVERIFIED"
    groups, _ = ranking.series([row], {(row["case_id"], row["attempt"]): summary})
    hz = row["case"]["cell"]["gpio_rate_hz"]
    assert groups[0]["bounds_hz"]["screened"] == hz
    assert groups[0]["rates"][hz]["clock"] == {
        k: raw["final_status"][k] for k in row["case"]["capture"]["clock"]
    }


def test_flexio_regrade_keeps_both_failures(capture):
    row, summary, raw = physical_screen(capture, "flexio4", FLEX)
    raw["sequence_errors"] = 1
    raw["final_status"]["gpio_shifter_overflows"] = 1
    sealed = physical_row(row["case"], summary)
    assert sealed["failures"] == ["sequence_errors"]
    result = assert_ineligible(sealed, summary, failed=True)
    assert result["exclusions"] == ["gpio_shifter_overflows", "sequence_errors"]


@pytest.mark.parametrize(
    "fault",
    [
        "backend",
        "gpio_capture_id",
        "gpio_capture_root_hz",
        "gpio_capture_compare",
        "clock_change",
        "gpio_descriptor_errors",
        "gpio_shifter_overflows",
        "early_overflow",
        "boolean_counter",
        "non_pll_root",
        "missing_profile",
        "missing_clock",
        "missing_descriptor_errors",
        "missing_overflows",
    ],
)
def test_flexio_regrade(capture, fault):
    row, summary, raw = physical_screen(capture, "flexio4", FLEX)
    final = raw["final_status"]
    if fault == "backend":
        raw["gpio4_profile"]["backend"] = "GPIO2_PSR_DMA"
    elif fault == "clock_change":
        raw["end"]["status"].update(ALTERNATE_CLOCK)
    elif fault == "early_overflow":
        raw["begin"]["status"]["gpio_shifter_overflows"] = 1
    elif fault == "boolean_counter":
        final["gpio_descriptor_errors"] = False
    elif fault == "non_pll_root":
        for status in capture_statuses(raw):
            status.update(gpio_capture_root_hz=112_000_000, gpio_capture_compare=0xF06)
    elif fault == "missing_profile":
        del raw["gpio4_profile"]["lane_pins"]
    elif fault == "missing_clock":
        del raw["begin"]["status"]["gpio_capture_id"]
    elif fault == "missing_descriptor_errors":
        del raw["end"]["status"]["gpio_descriptor_errors"]
    elif fault == "missing_overflows":
        del final["gpio_shifter_overflows"]
    elif fault.startswith("gpio_capture_"):
        # Consistent but impossible readback at all three checkpoints.
        for status in capture_statuses(raw):
            status[fault] += 1
    else:
        final[fault] = 1
    assert_ineligible(row, summary, failed=not fault.startswith("missing_"))


def test_flexio_regrade_partial_dma_word(capture):
    # A seven-sample tail is valid packed GPIO4 but cannot fill a FlexIO DMA word.
    row, summary, _ = physical_screen(capture, "flexio4", FLEX, tail=7)
    assert_ineligible(row, summary, failed=True)


@pytest.mark.parametrize("mode", ["adler32", "zero"])
@pytest.mark.parametrize("flag", ["correct", "wrong", "absent", "integer"])
def test_integrity_regrade(capture, mode, flag):
    row, summary, raw = physical_screen(capture, "zero", mode)
    if flag == "correct":
        result = ranking.assess(row, summary)
        assert result["metrics"] and not result["exclusions"]
        assert result["integrity"] == ("unchecked" if mode == "zero" else "Adler-32")
        return
    if flag == "absent":
        del raw["integrity_checked"]
    elif flag == "integer":
        raw["integrity_checked"] = int(raw["integrity_checked"])
    else:
        raw["integrity_checked"] = not raw["integrity_checked"]
    result = assert_ineligible(row, summary, failed=flag != "absent")
    assert result["integrity"] == "UNVERIFIED"
    assert "integrity_checked" in result["exclusions"]


@pytest.mark.parametrize(
    "experiment,control,candidate,verdict",
    [
        ("static", "control", "walk", "UNVERIFIED"),
        ("pattern", "off", "walk", "UNVERIFIED"),
        ("flexio4", "GPIO2_PSR_DMA", FLEX, "FAIL"),
        ("zero", "adler32", "zero", "FAIL"),
    ],
)
def test_branch_exclusion_blocks_screen_and_delta(
    capture, experiment, control, candidate, verdict
):
    rows, summaries = [], {}
    for arm in (control, candidate):
        row, summary, raw = physical_screen(deepcopy(capture), experiment, arm)
        rows.append(row)
        summaries[row["case_id"], row["attempt"]] = summary
    if experiment == "flexio4":
        raw["final_status"]["gpio_shifter_overflows"] = 1
    elif experiment == "zero":
        raw["integrity_checked"] = True
    else:
        summary["output_observations"] = {"verdict": "PASS"}
    groups, matches = ranking.series(rows, summaries)
    assert len(matches) == 1 and matches[0]["last_minus_first"] is None
    hz = row["case"]["cell"]["gpio_rate_hz"]
    assert {g["bounds_hz"]["screened"] for g in groups} == {hz, None}
    screens = [g["rates"][hz]["windows"][10] for g in groups]
    windows = {w["verdict"]: w for w in screens}
    assert set(windows) == {"PASS", verdict}
    assert not windows[verdict]["statistics"] and windows[verdict]["excluded"] == 1


@pytest.mark.parametrize("receipt", [None, "job/start.json", "job/submission.json"])
def test_interrupted_control_case_seal(tmp_path, receipt):
    case = cases.plan()[0]
    attempt = cases.attempt_dir(tmp_path, case)
    hashes = {"case.json": cases.sha256_file(attempt / "case.json")}
    if receipt:
        (attempt / "job").mkdir()
        record = (
            {"test_id": "job-retained"}
            if receipt == "job/start.json"
            else {"agent_name": "teensy_daq-fixture"}
        )
        cases.write_once(attempt / receipt, record)
        hashes[receipt] = cases.sha256_file(attempt / receipt)
    (row,) = report.collect(tmp_path, "control")["attempts"]
    pin = {
        "branch": case["branch"],
        "source": case["branch_sha"],
        "builds": {case["build"]["build_id"]: case["build"]},
        "records": {attempt.name: hashes},
    }
    trees = {key: case[key] for key in ("runner_tree", "sdk_tree", "worker_blob")}
    compare.validate_row("control", pin, row, trees)
    if receipt:
        assert row["receipt_sha256"] == {receipt: hashes[receipt]}
        assert ("job_id" in row) == (receipt == "job/start.json")
        assert ("submission_tag" in row) == (receipt == "job/submission.json")
        with pytest.raises(ValueError, match="stale receipt"):
            compare.validate_row(
                "control", pin, dict(row, receipt_sha256={receipt: "0" * 64}), trees
            )
    for change in (
        {"evidence_sha256": "0" * 64},
        {"rankable": True},
        {"delivery": "PASS"},
        {"missing": []},
    ):
        with pytest.raises(ValueError, match="incomplete evidence"):
            compare.validate_row("control", pin, dict(row, **change), trees)
    hashes["grade.json"] = "1" * 64
    with pytest.raises(ValueError, match="incomplete evidence"):
        compare.validate_row("control", pin, row, trees)
    del hashes["grade.json"]
    hashes["case.json"] = "0" * 64
    with pytest.raises(ValueError, match="case seal"):
        compare.validate_row("control", pin, row, trees)


def test_interrupted_control_comparison(control_history, tmp_path, monkeypatch):
    work, case, scenario = control_history
    reports = {"control": report.collect(work, "control")}
    # Substitute only the frozen import. Use the actual comparison and both renderers.
    pin = {
        "branch": case["branch"],
        "source": case["branch_sha"],
        "parent": compare.LAB,
        "report_commit": case["branch_sha"],
        "planned": [case["case_id"]],
    }
    manifest = {"branches": {"control": pin}}
    summaries = {
        (case["case_id"], attempt.name): cases.load_json_object(attempt / filename)
        for attempt in work.glob("runs/control/*/attempt-*")
        for filename in ("fixture.json", "job/summary.json")
        if (attempt / filename).exists()
    }
    monkeypatch.setattr(
        compare, "load_inputs", lambda _: (manifest, reports, {}, summaries)
    )
    output = tmp_path / "comparison"
    args = ["compare", "--output-dir", str(output)]
    if scenario == "conflict":
        with pytest.raises(ValueError, match="conflicting job"):
            main(args)
        assert not output.exists()
        return
    assert main(args) == 0
    assert main([*args, "--check"]) == 0
    rows = compare.unique_rows(reports)
    assert len(rows) == (2 if scenario in ("retry", "later") else 1)
    data = cases.load_json_object(output / "comparison.json")
    md = (output / "comparison.md").read_text()
    groups = {g["profile"]["kind"]: g for g in data["groups"]}
    windows = {
        kind: g["rates"]["8000000"]["windows"]["10"] for kind, g in groups.items()
    }
    attempts = [a for w in windows.values() for a in w["attempts"]]
    assert len(attempts) == len(rows)
    assert {a["attempt"] for a in attempts} == {r["attempt"] for r in rows}
    assert all(a["case_id"] == case["case_id"] for a in attempts)
    assert f"retained {len(rows)} distinct attempts" in md
    if scenario in ("completed", "later"):
        window = windows["physical"]
        assert window["attempts"][0]["job_id"] == "job-retained"
        assert window["verdict"] == "PASS" and window["excluded"] == 0
    if scenario == "completed":
        return

    assert not data["matches"]
    for kind, window in windows.items():
        if kind != "physical":
            assert window["verdict"] == "UNVERIFIED" and window["excluded"] == 1
            assert not window["statistics"]
            assert groups[kind]["bounds_hz"]["screened"] is None
    (interrupted,) = windows["incomplete"]["attempts"]
    assert not interrupted["metrics"] and interrupted["rankable"] is False
    assert (
        interrupted["delivery"]
        == interrupted["cadence"]
        == interrupted["pin_values"]
        == interrupted["integrity"]
        == "UNVERIFIED"
    )
    (source,) = [r for r in rows if r["kind"] == "incomplete"]
    assert set(source["missing"]) <= set(interrupted["exclusions"])
    assert interrupted["missing"] == source["missing"]
    assert interrupted["evidence_sha256"] == source["evidence_sha256"]
    assert case["case_id"] in md and interrupted["evidence_sha256"] in md
    if scenario in ("saved", "duplicate"):
        assert interrupted["job_id"] == "job-retained"
        for key in ("submission_tag", "request_sha256", "receipt_sha256"):
            assert interrupted[key] == source[key]
        assert (
            interrupted["submission_tag"] in md and interrupted["request_sha256"] in md
        )
        assert all(h in md for h in interrupted["receipt_sha256"].values())
    if scenario == "retry":
        assert {a["kind"] for a in attempts} == {"incomplete", "simulation"}
    assert interrupted["attempt"] in md and "UNVERIFIED" in md
    assert all(reason in md for reason in source["missing"])
    if interrupted["job_id"]:
        assert interrupted["job_id"] in md


def test_interrupted_pattern_arms_do_not_contribute_ticks_or_matches(tmp_path):
    pattern = retained("pattern")
    for row in pattern["attempts"]:
        if row["case"]["duration"] == 10:
            cases.attempt_dir(tmp_path, row["case"])
    pattern["attempts"] = report.collect(tmp_path, "pattern")["attempts"]
    groups, matches = ranking.series(pattern["attempts"], {})
    assert len(groups) > 1 and not matches
    analysis = {"groups": groups, "missing": []}
    compare.decisions(retained("inputs"), {"pattern": pattern}, analysis)
    assert analysis["offline"]["register_ticks"] == 0


def test_fabricated_metrics_and_duplicate_job(capture):
    rows, summaries = campaign(capture)
    first = deepcopy(rows[0])
    first["attempt"] = "attempt-copy"
    reports = {"control": {"attempts": [first, *rows]}}
    assert len(compare.unique_rows(reports)) == 4
    first["metrics"]["gpio_items_s"] = 1e12
    with pytest.raises(ValueError, match="conflicting job"):
        compare.unique_rows(reports)
    with pytest.raises(ValueError, match="conflicting metrics"):
        ranking.assess(first, next(iter(summaries.values())))


@pytest.mark.parametrize(
    "key",
    [
        "cpus",
        "transfer_bytes",
        "board",
        "duration",
        "warmup",
        "build_flags",
        "transport",
    ],
)
def test_only_declared_changes_match(key):
    arms = retained("zero")["attempts"][:2]
    assert len(ranking.series(arms, {})[1]) == 1
    arms[1]["case"][key] = "changed"
    assert ranking.series(arms, {})[1] == []


def test_sealed_zero_and_burst_data():
    result = retained("comparison")
    assert result["decisions"]["zero"]["branch_recommendation"] == "defer"
    assert result["decisions"]["zero"]["decision"] == "reject"
    zero = result["offline"]["checksum"]
    assert (
        zero["corruption"]["zero"] == "accepted"
        and zero["corruption"]["adler32"] == "rejected"
    )
    pairs = [p for p in result["matches"] if p["contrast"] == "zero"]
    assert len(pairs) == 8 and all(p["last_minus_first"] is None for p in pairs)
    codec = result["offline"]["codec"]
    assert codec["wire_bytes"]["constant"]["RLE_AUTO"] == 252
    assert codec["wire_bytes"]["noise"]["RLE_AUTO"] == 12373
    assert {b["longest_clean_us"] for b in codec["bursts"]} == {86016, 172032}
    assert codec["assumed_service_Bps"] == 10_000_000


@pytest.mark.parametrize("field", ["parent", "sha256", "build", "grade"])
def test_bad_identity(tmp_path, field):
    manifest = retained("inputs")
    pin = manifest["branches"]["control"]
    if field == "parent":
        pin["parent"] = manifest["release"]
    elif field == "sha256":
        pin["reports"]["json"]["sha256"] = "0" * 64
    elif field == "build":
        pin["builds"] = {}
    else:
        next(iter(pin["records"].values()))["grade.json"] = "0" * 64
    path = tmp_path / "inputs.json"
    path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="wrong parent|stale report|index drift"):
        compare.load_inputs(path)


def test_relocation_and_stale_local_file(tmp_path):
    pin = retained("inputs")["branches"]["control"]
    index = {
        "lab_base": compare.LAB,
        "lab_branch": pin["branch"],
        "control": {
            "report_commit": pin["report_commit"],
            "reports": {
                k: dict(v, path=str(tmp_path / v["path"]))
                for k, v in pin["reports"].items()
            },
            "evidence_index": {
                "path": str(tmp_path / "absent.json"),
                "sha256": pin["evidence_index_sha256"],
            },
        },
    }
    assert compare.import_branch(index, "control", pin) == pin
    (tmp_path / "absent.json").write_text("{}")
    with pytest.raises(ValueError, match="stale"):
        compare.import_branch(index, "control", pin)


def test_missing_cases(tmp_path):
    manifest = retained("inputs")
    del manifest["branches"]["gpio4"]
    path = tmp_path / "partial.json"
    path.write_text(json.dumps(manifest))
    output = tmp_path / "partial"
    main(["compare", "--index", str(path), "--output-dir", str(output)])
    data = json.loads((output / "comparison.json").read_text())
    assert data["missing"] == [
        {"experiment": "gpio4", "delivery": "UNVERIFIED", "reason": "missing report"}
    ]
    gaps = compare.missing_cases(manifest, [])
    assert any(
        g["reason"] == "missing attempt" and g["delivery"] == "UNVERIFIED" for g in gaps
    )


def test_all_attempts_links_and_headlines(tmp_path):
    manifest = retained("inputs")
    path = tmp_path / "portable.json"
    manifest["branches"] = dict(reversed(manifest["branches"].items()))
    path.write_text(json.dumps(manifest))
    assert main(["compare", "--index", str(path), "--check"]) == 0
    result = retained("comparison")
    rows = [
        a
        for g in result["groups"]
        for rate in g["rates"].values()
        for window in rate["windows"].values()
        for a in window["attempts"]
    ]
    expected = {
        a["case_id"]: a for n in compare.PARENTS for a in retained(n)["attempts"]
    }
    assert len(rows) == len(expected) == 112
    assert {a["case_id"] for a in rows} == set(expected)
    assert all(
        a["exclusions"] and not a["metrics"] and a["delivery"] == "UNVERIFIED"
        for a in rows
    )
    for model in result["offline"]["modeled_full_frames"]:
        cell = expected[model["case_id"]]["case"]["cell"]
        assert model["target_hz"] == cell["gpio_rate_hz"]
        assert model["useful_bits_s"] == cell["gpio_rate_hz"] * cell["width"]
        assert model["wire_MB_s"] == pytest.approx(
            (60 + 504 * cell["width"]) * cell["gpio_rate_hz"] / 4032e6
        )
    for n in compare.PARENTS:
        assert (
            result["decisions"][n]["branch_recommendation"]
            == retained(n)["recommendation"]
        )
    for md in RESULTS.glob("*.md"):
        text = md.read_text()
        for link in re.findall(r"\]\(([^)]+)\)", text):
            if not link.startswith("https://"):
                assert (RESULTS / link).is_file()
        for name in re.findall(r"\[\[([^\]]+)\]\]", text):
            assert any((ROOT / "doc").rglob(name + ".md"))
        assert "/home/" not in text
