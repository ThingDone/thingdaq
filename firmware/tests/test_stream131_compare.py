"""Offline integrity, qualification and rendering for the eight pinned reports."""

import json
import re
from copy import deepcopy

import pytest

from firmware.tests import test_stream131_campaign
from firmware.tools import stream131_compare as compare
from firmware.tools import stream131_series as ranking
from firmware.tools.stream131 import FULL, main
from firmware.tools.stream131_cases import ROOT, fingerprint
from firmware.tools.stream131_grade import fixture, grade
from firmware.tools.stream131_report import RESULTS

capture = test_stream131_campaign.capture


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


def matched_campaign(capture, fault):
    control, summaries = campaign(capture)
    rows, candidate = campaign(capture, fault, experiment="gpio8")
    groups, matches = ranking.series(control + rows, summaries | candidate)
    arms = {g["profile"]["experiment"]: g for g in groups}
    assert arms["control"]["bounds_hz"]["confirmed_600s"] == 8000000
    assert len(matches) == len(rows) == 4
    return rows, arms["gpio8"], matches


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
    rows, group, matches = matched_campaign(capture, fault)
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


def test_evidence_scopes(capture):
    def mixed(case, summary, raw):
        if case["duration"] == 10:
            raw["end"]["throttled_periods"] = 1
        elif case["duration"] == 600:
            case["stimulus"] = "synthetic"
        elif case["repetition"] == 2:
            case["stimulus"] = "walking"
            raw["applied_timing"] = {"timestamp_hz": 8000000}
            for k in ("begin", "end"):
                raw[k]["checked"] = {"gpio": raw[k]["streams"]["gpio"]["index"]}
                raw[k]["mismatches"] = {"gpio": 0}
            summary["reference"] = {
                "request_id": "request",
                "v3_settings_hex": case["settings_hex"],
                "gpio_measured_hz": 8000000,
                "periodic_words_from_sample_zero": {"gpio": [1, 2]},
            }

    rows, summaries = campaign(capture, mixed)
    groups, _ = ranking.series(rows + retained("control")["attempts"], summaries)
    profiles = [g["profile"] for g in groups]
    assert len(profiles) == 5
    assert {p["kind"] for p in profiles} == {"synthetic", "physical", "simulation"}
    assert {p["coverage"] for p in profiles} >= {"independent", "unstimulated"}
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


def physical_screen(capture, experiment, arm, *, tail=None):
    """Use a pinned case shape with fresh counters and the fake service's recovery."""
    base, summary, raw = capture
    dimension = {
        "static": "bank",
        "pattern": "pattern",
        "flexio4": "backend",
        "zero": "checksum",
    }
    case = next(
        c
        for c in (r["case"] for r in retained(experiment)["attempts"])
        if c["duration"] == 10
        and c["cell"]["rate_profile"] in (0, 6)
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
    return {
        "drive_requests": 10 if arm == "walk" else 0,
        "commands": [
            {
                "name": name,
                "ns": 1000,
                "advertised": True,
                "hold_on_stop": True,
                "fault": 0,
                "requested": value,
                "latch": value,
                "direction": direction,
            }
            for name, value, direction in commands
        ],
    }


class WrongEligibility(AssertionError):
    """Only the known comparison decision may fail at this test-only checkpoint."""


# Remove these strict marks and the two WrongEligibility guards with the regrade fix.
false_pass = pytest.mark.xfail(
    strict=True,
    raises=WrongEligibility,
    reason="Generic delivery overrides missing or invalid branch evidence",
)


def assert_ineligible(row, summary, *, failed=None):
    result = ranking.assess(row, summary)
    assert result["cadence"] == result["pin_values"] == "UNVERIFIED"
    if (
        result["delivery"] == "PASS"
        and result["metrics"] == {k: row["metrics"][k] for k in ranking.METRICS}
        and not result["failed"]
        and not result["exclusions"]
    ):
        raise WrongEligibility(
            f"Unexpectedly ranked {row['attempt']}: {result['metrics']}"
        )
    assert not result["metrics"] and result["exclusions"]
    if failed is not None:
        assert result["failed"] is failed
    return result


@pytest.mark.parametrize("experiment", ["static", "pattern"])
@pytest.mark.parametrize(
    "fault",
    [
        "absent",
        pytest.param("fail", marks=false_pass),
        pytest.param("linked_fail", marks=false_pass),
        pytest.param("stale", marks=false_pass),
        pytest.param("other_run", marks=false_pass),
        pytest.param("other_case", marks=false_pass),
        pytest.param("other_job", marks=false_pass),
        pytest.param("other_request", marks=false_pass),
        pytest.param("incomplete", marks=false_pass),
        pytest.param("latch_only", marks=false_pass),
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
    elif fault == "latch_only":
        observation.update(observer="latch", latch=133 if experiment == "static" else 8)
    if fault != "absent":
        summary["output_observations"] = observation
    result = assert_ineligible(row, summary)
    if fault in ("absent", "incomplete", "latch_only"):
        assert not result["failed"]
    if fault == "linked_fail":
        assert any(
            "fail" in reason.lower() or observation["reason"] in reason
            for reason in result["exclusions"]
        )


@pytest.mark.xfail(
    strict=True,
    raises=WrongEligibility,
    reason="No-drive input controls require an output observer",
)
@pytest.mark.parametrize("experiment,arm", [("static", "control"), ("pattern", "off")])
def test_no_drive_input_delivery(capture, experiment, arm):
    row, summary, _ = physical_screen(capture, experiment, arm)
    result = ranking.assess(row, summary)
    assert result["delivery"] == "PASS" and not result["failed"]
    assert result["cadence"] == result["pin_values"] == "UNVERIFIED"
    if (
        result["exclusions"] == ["missing independent output observations"]
        and not result["metrics"]
    ):
        raise WrongEligibility(f"Excluded {experiment} {arm} without drive")
    assert result["metrics"] and not result["exclusions"]


FLEX = "FLEXIO2_SHIFTBUF3_DMA"
ALTERNATE_CLOCK = {"gpio_capture_root_hz": 80_000_000, "gpio_capture_compare": 0xF04}


@pytest.mark.parametrize(
    "backend,alternate", [("GPIO2_PSR_DMA", False), (FLEX, False), (FLEX, True)]
)
def test_capture_readback(capture, backend, alternate):
    row, summary, raw = physical_screen(capture, "flexio4", backend)
    if alternate:
        # Phase 07 permits reuse of an exact PLL3 root if stable through STOP.
        for status in capture_statuses(raw):
            status.update(ALTERNATE_CLOCK)
    result = ranking.assess(row, summary)
    assert result["metrics"] and not result["exclusions"]
    assert result["cadence"] == result["pin_values"] == "UNVERIFIED"


@false_pass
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


@false_pass
def test_flexio_regrade_partial_dma_word(capture):
    # A seven-sample tail is valid packed GPIO4 but cannot fill a FlexIO DMA word.
    row, summary, _ = physical_screen(capture, "flexio4", FLEX, tail=7)
    assert_ineligible(row, summary, failed=True)


@pytest.mark.parametrize("mode", ["adler32", "zero"])
@pytest.mark.parametrize(
    "flag",
    [
        "correct",
        pytest.param("wrong", marks=false_pass),
        pytest.param("absent", marks=false_pass),
        pytest.param("integer", marks=false_pass),
    ],
)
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
    assert_ineligible(row, summary, failed=flag != "absent")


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
