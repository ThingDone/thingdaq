"""Separate measured deltas from acquisition-wide conservation and recovery."""

from thingdone_daq import _usb_contract as usb
from thingdone_daq._generated import protocol_v2_constants as v2
from thingdone_daq._generated import protocol_v3_constants as v3
from thingdone_daq._generated.protocol_v3_constants import DeviceState

from firmware.tools.composite_usb_native_window import (
    shared_clock_error,
    stop_tail_errors,
)
from firmware.tools.composite_usb_rate_sweep import capture_checks
from firmware.tools.composite_usb_window_report import delta
from firmware.tools.experiment_evidence import (
    SHA256_PATTERN,
    load_json_object,
    sha256_file,
)
from firmware.tools.protocol_v3_qualification import (
    TEMPERATURE_MAX_ATTEMPTS,
    TEMPERATURE_READY_SECONDS,
    THERMAL_LIMIT_C,
    finite,
    temperature_retry_ns,
    valid_counter,
)
from firmware.tools.release140_cases import (
    compressed_policy,
    digest,
    restored,
    settings_for,
    stimulus_patterns,
    write_once,
)
from firmware.tools.release140_replay import FULL

FRAME_OVERHEAD = v3.MIN_FRAME_BYTES + v3.DATA_PREFIX_BYTES
STATUS_BYTES = v3.MIN_FRAME_BYTES + v3.STATUS_RESPONSE_PAYLOAD_SIZE
TEMPERATURE_PHASES = ("before", "running", "after")
STOP_BYTES = v3.MIN_FRAME_BYTES + v3.STOP_RESPONSE_PAYLOAD_SIZE
BANK_BYTES = v3.MIN_FRAME_BYTES + v3.STATIC_BANK_RESPONSE_PAYLOAD_SIZE
STATUS_ZERO = (
    "transport_errors",
    "parser_errors",
    "packet_invalid_operations",
    "packet_encoding_rejections",
)
READER_ZERO = (
    "host_block_queue_drops",
    "host_event_queue_drops",
    "loss_report_queue_drops",
    "stale_blocks_discarded",
    "boundary_blocks_discarded",
    "protocol_failures",
    "disconnects",
    "request_timeouts",
)
DRAIN = ("pending_requests", "queued_blocks", "queued_events", "queued_loss_reports")
PARSER_ZERO = (
    "checksum_errors",
    "corruption_events",
    "buffered_bytes",
    "header_errors",
    "payload_errors",
    "bytes_discarded",
    "resynchronizations",
)
FAULTS = {
    "gpio": ("gpio_hardware_errors",),
    "adc": ("adc_dma_error_events", "adc_etc_error_events"),
}
STOP = {
    "gpio": ("gpio_raw_samples_lost", "gpio_packer_samples_dropped"),
    "adc": ("adc_raw_pairs_lost",),
}


def streams(case):
    if case["cell"]["streams"] == "adc":
        return ("adc",)
    return ("gpio", "adc") if case["cell"]["streams"] == "combined" else ("gpio",)


def stream_snapshot(point, s):
    return ((point or {}).get("streams") or {}).get(s) or {}


def width(case, s):
    return 4 if s == "adc" else (case["cell"]["width"] + 7) // 8


def rate(case, s):
    return 1000000 if s == "adc" else case["cell"]["gpio_rate_hz"]


def stream_faults(s):
    return (
        *FAULTS[s],
        *(
            s + "_" + key
            for key in (
                "raw_invariant_errors",
                "codec_deadline_drops",
                "codec_resource_drops",
                "frames_dropped",
                "items_dropped",
            )
        ),
    )


def check_stop_counts(case, raw, expect, failures, *, simulated):
    settings = settings_for(case["cell"])
    if not simulated and (error := shared_clock_error(settings, raw)):
        failures.append(error)
    counters = raw.get("stop_counters") or {}
    tails = raw.get("stop_tail_items") or {}
    for stream in streams(case):
        expect(counters, stream + "_raw_ring_overruns", 0)
        if tails.get(stream) or (
            stream == "gpio" and counters.get("gpio_packer_samples_dropped")
        ):
            failures.extend(stop_tail_errors(settings, raw, stream))
        else:
            expect(tails, stream, 0)
            for key in STOP[stream]:
                expect(counters, key, 0)


def fixture(case, reason):
    """Construct counter snapshots only. No simulated numbers are hardware results."""

    def snapshot(seconds):
        items = {
            s: {
                "items": seconds * rate(case, s),
                "index": seconds * rate(case, s),
                "tick": None
                if rate(case, s) > v3.TIMESTAMP_HZ
                else seconds * v3.TIMESTAMP_HZ,
            }
            for s in streams(case)
        }
        logical = sum(v["items"] * width(case, s) for s, v in items.items())
        return {
            "time_ns": seconds * 10**9,
            "cpu_ns": seconds * 500000000,
            "throttled_periods": 0,
            "streams": items,
            "decoded_bytes": logical,
            "wire_bytes": logical + FRAME_OVERHEAD * ((logical + FULL - 1) // FULL),
            "transfers": {k: case[k] for k in ("in_transfers", "transfer_bytes")},
            "status": {"run_id": 1, "state": DeviceState.RUNNING},
            "sequence_errors": 0,
            "checksum_errors": 0,
            "parser_errors": 0,
        }

    a = snapshot(case["warmup"])
    b = snapshot(case["warmup"] + case["duration"])
    status = dict.fromkeys(STATUS_ZERO, 0)
    status.update(run_id=1, state=DeviceState.STOPPED, pending_frames=0)
    reader = dict.fromkeys((*DRAIN, *READER_ZERO), 0)
    decoded = {}
    stop = {"packet_owned_depth": 0}
    for s in streams(case):
        logical = b["streams"][s]["items"] + 32
        frames = (logical * width(case, s) + FULL - 1) // FULL
        decoded[s] = {"items": logical, "frames": frames}
        status.update(dict.fromkeys(stream_faults(s), 0))
        stop.update(dict.fromkeys((*STOP[s], s + "_raw_ring_overruns"), 0))
        for unit, value in decoded[s].items():
            status[f"{s}_{unit}_produced"] = reader[f"{s}_{unit}_received"] = value
        reader[s + "_decoded_bytes_received"] = logical * width(case, s)
        reader[s + "_block_queue_drops"] = reader[s + "_item_queue_drops"] = 0
    raw = {
        "board": {"build_id": case["build"]["build_id"], "simulated": True},
        "run_id": 1,
        "request": {
            "transport": case["transport"],
            "warmup_seconds": case["warmup"],
            "duration": case["duration"],
            "case": {"v3_settings_hex": case["settings_hex"]},
            "controls": {"native": {"read_size": case["read_size"]}},
        },
        "advertised_settings_hex": case["settings_hex"],
        "applied_settings_hex": case["settings_hex"],
        "errors": [],
        "gaps": {},
        "sequence_errors": 0,
        "usb": {"negotiated_mbps": 480},
        "started_ns": 0,
        "begin": a,
        "end": b,
        "final_decoded": decoded,
        "final_status": status,
        "final_reader": reader,
        "final_parser": dict.fromkeys(PARSER_ZERO, 0),
        "stop_counters": stop,
        "stop_tail_items": dict.fromkeys(streams(case), 0),
    }
    return {
        "fixture_reason": reason,
        "case_id": case["case_id"],
        "evidence": [{"evidence_kind": "simulation", "case": case["cell"], "raw": raw}],
    }


def physical_checks(case, raw, reference, request_id, missing=None):
    """A stale reference cannot verify cadence or sample-zero alignment."""
    cadence = pins = "UNVERIFIED"
    if not request_id or case["stimulus"] in ("unstimulated", "synthetic"):
        return cadence, pins
    cell = dict(
        case["cell"],
        v3_settings_hex=case["settings_hex"],
        gpio_width_bits=case["cell"]["width"],
        gpio_sample_rate_hz=case["cell"]["gpio_rate_hz"],
        workload=case["stimulus"],
    )
    try:
        patterns = stimulus_patterns(case["stimulus"], reference, cell, request_id)
    except (ValueError, TypeError) as exc:
        if missing is not None:
            missing.append(str(exc))
        return cadence, pins
    metrics = {}
    for s in streams(case):
        a, b = (stream_snapshot(raw.get(k), s) for k in ("begin", "end"))
        try:
            ticks = None if rate(case, s) > v3.TIMESTAMP_HZ else delta(a, b, "tick")
            span = delta(a, b, "index")
        except (TypeError, ValueError, OverflowError):
            return "FAIL", pins
        hz = raw.get("applied_timing", {}).get("timestamp_hz")
        metrics[s + "_device_index_span"] = span
        metrics[s + "_device_items_s"] = (
            hz * span / ticks if hz and span and ticks else None
        )
        metrics[s + "_reference_hz"] = reference.get(s + "_measured_hz")
    req = {
        "case": cell,
        "reference_patterns": patterns,
        "simulate": False,
        "rate_limits": {"cadence_tolerance_ppm": 10000},
    }
    errors = []
    result = capture_checks(req, raw, metrics, errors)["streams"]
    if any("cadence" in e for e in errors):
        cadence = "FAIL"
    elif all(
        v["independent_hz"] and v["timestamp_derived_hz"] for v in result.values()
    ):
        cadence = "PASS"
    elif streams(case) == ("gpio",) and rate(case, "gpio") > v3.TIMESTAMP_HZ:
        # Indexed pages have no device tick. Require independent edge counts
        # over exactly the same sample-zero to STOP interval.
        count = reference.get("gpio_edges")
        ns = reference.get("gpio_elapsed_ns")
        hz = reference.get("gpio_measured_hz")
        if (
            reference.get("instrument")
            and valid_counter(count)
            and count
            and valid_counter(ns)
            and ns
            and type(hz) in (float, int)
            and hz > 0
        ):
            observed = count * 1e9 / ns
            cadence = (
                "PASS"
                if (
                    count == raw.get("final_decoded", {}).get("gpio", {}).get("items")
                    and abs(observed / rate(case, "gpio") - 1) <= 0.01
                    and abs(observed / hz - 1) <= 0.01
                )
                else "FAIL"
            )
    # The sweep covers the measured interval. The owned worker also checks
    # warmup and every block drained after the last running snapshot.
    complete = raw.get("request", {}).get("reference_patterns") == patterns
    start, end = (raw.get(k) or {} for k in ("begin", "end"))
    for s, values in result.items():
        if (
            not patterns.get(s)
            or values["values_checked"] <= 0
            or values["values_checked"] != metrics[s + "_device_index_span"]
        ):
            complete = False
        decoded = (raw.get("final_decoded") or {}).get(s) or {}
        for point, prefix, expected in (
            (start, "", stream_snapshot(start, s).get("index")),
            (end, "", stream_snapshot(end, s).get("index")),
            (raw, "final_", decoded.get("items")),
        ):
            checked = (point.get(prefix + "checked") or {}).get(s)
            mismatches = (point.get(prefix + "mismatches") or {}).get(s)
            if mismatches is not None and (not valid_counter(mismatches) or mismatches):
                return cadence, "FAIL"
            if mismatches is None or not valid_counter(checked) or checked != expected:
                complete = False
    return cadence, "PASS" if complete else "UNVERIFIED"


def valid_payload(case, stream, capacity, frames, items, encoded, fallbacks=None):
    """Check one span of whole frames, allowing a short last frame."""
    if min(items, frames, encoded) < 0 or frames != (items + capacity - 1) // capacity:
        return False
    size = width(case, stream)
    compressed = compressed_policy(case, stream)
    if stream == "adc":
        # A decoded item is an ADC0/ADC1 pair, including under PACK12.
        return encoded == items * (3 if compressed else 4)
    if case["cell"]["width"] == 4:
        return encoded == (items + 1) // 2
    if not compressed:
        return encoded == items * size

    # RLE_AUTO chooses whole (u16, value) records only for strict savings.
    # A short final frame may itself be RAW, even in an otherwise RLE run.
    full, tail = divmod(items, capacity)
    record = 2 + size
    block = capacity * size
    # A drained count is exact. Running STATUS can bound the released
    # fallbacks, while the reader alone has no codec breakdown.
    if fallbacks is None:
        least, most = 0, frames
    elif isinstance(fallbacks, tuple):
        least, most = fallbacks
    else:
        least = most = fallbacks
    for raw_tail in (False, True) if tail else (False,):
        short = tail * size
        minimum = maximum = short
        if tail and not raw_tail:
            minimum = record
            maximum = (short - 1) // record * record
            if maximum < minimum:
                continue
        # Both layouts have full RAW blocks divisible by the RLE record
        # size. Replacing the largest compressed block adds one record.
        first = max(0, least - raw_tail)
        last = min(full, most - raw_tail)
        if first > last:
            continue
        low = first * block + (full - first) * record
        high = last * block + (full - last) * (block - record)
        if (
            low + minimum <= encoded <= high + maximum
            and (encoded - low - minimum) % record == 0
        ):
            return True
    return False


def check_temperatures(raw, failures, missing):
    """Each endurance checkpoint needs both runtime health and a valid die reading."""
    phases = TEMPERATURE_PHASES
    health = raw.get("health_samples")
    if not (
        isinstance(health, list)
        and len(health) == len(phases)
        and all(isinstance(sample, dict) and sample for sample in health)
    ):
        missing.append("incomplete temperature and runtime health evidence")
    readings = raw.get("temperatures")
    if not isinstance(readings, list):
        missing.append("temperature samples")
        return
    if len(readings) > len(phases):
        failures.append("unexpected temperature sample count")
    for i, phase in enumerate(phases):
        sample = readings[i] if i < len(readings) else None
        if not isinstance(sample, dict):
            missing.append(f"{phase} temperature")
            continue
        status = sample.get("status")
        value = sample.get("celsius")
        if sample.get("phase") != phase or status != "VALID" or value is None:
            missing.append(f"{phase} temperature")
        if status not in (None, "VALID", "NOT_READY") or (
            value is not None and not (finite(value) and -40 <= value < THERMAL_LIMIT_C)
        ):
            failures.append(f"invalid or unsafe {phase} temperature")


def diagnostic_bytes(raw, index):
    """Legacy single-shot evidence. A typed refusal returns just the prefix."""
    total = 2 * v2.MIN_FRAME_BYTES
    for key, size in (
        ("health_samples", v2.RUNTIME_HEALTH_RESPONSE_PAYLOAD_SIZE),
        ("temperatures", v2.TEMPERATURE_RESPONSE_PAYLOAD_SIZE),
    ):
        samples = raw.get(key)
        if (
            raw.get("diagnostics_unavailable")
            and isinstance(samples, list)
            and len(samples) > index
            and samples[index] is None
        ):
            size = v2.RESPONSE_PREFIX_PAYLOAD_SIZE
        total += size
    return total


def _probe_reply(row, kind, size, sample):
    """A request timeout has no matched reply. A refusal still has wire bytes."""
    if not valid_run_id(row["request_id"]):
        raise ValueError("invalid diagnostic request ID")
    if "error" in row:
        if sample is not None:
            raise ValueError("failed diagnostic has a sample")
        if row["error"] == "timeout":
            return 0
        if row["error"] == v2.FrameKind.ERROR_RESPONSE.name:
            size = v2.ERROR_RESPONSE_PAYLOAD_SIZE
        elif row["error"] == kind.name:
            size = v2.RESPONSE_PREFIX_PAYLOAD_SIZE
        else:
            raise ValueError("unknown diagnostic error")
    elif not isinstance(sample, dict) or not sample:
        raise ValueError("missing diagnostic sample")
    return v2.MIN_FRAME_BYTES + size


def _phase_traffic(probe, phase, health_sample, sample):
    """Validate one health command followed by a bounded temperature sequence."""
    begin, end = probe["begin"], probe["end"]
    attempts = probe["attempts"]
    if (
        probe["phase"] != phase
        or not isinstance(attempts, list)
        or not 1 <= len(attempts) <= TEMPERATURE_MAX_ATTEMPTS
        or not all(
            valid_counter(p[k])
            for p in (begin, end)
            for k in ("time_ns", "responses_matched", "bytes_read")
        )
    ):
        raise ValueError("invalid diagnostic phase")
    health = probe["health"]
    sizes = [
        _probe_reply(
            health,
            v2.FrameKind.GET_RUNTIME_HEALTH_RESPONSE,
            v2.RUNTIME_HEALTH_RESPONSE_PAYLOAD_SIZE,
            health_sample,
        )
    ]
    earliest = begin["time_ns"]
    first = attempts[0]["issue_ns"]
    for i, row in enumerate(attempts):
        issue, ack = row["issue_ns"], row["ack_ns"]
        if (
            not valid_counter(issue)
            or not valid_counter(ack)
            or not earliest <= issue <= ack <= end["time_ns"]
            or ack - first >= TEMPERATURE_READY_SECONDS * 10**9
            or not valid_run_id(row["request_id"])
            or row["request_id"] != (health["request_id"] + i) % 0xFFFFFFFF + 1
        ):
            raise ValueError("invalid temperature request or deadline")
        if i < len(attempts) - 1:
            if (
                "error" in row
                or row["status"] != "NOT_READY"
                or row["celsius"] is not None
            ):
                raise ValueError("non-transient retry")
            earliest = ack + temperature_retry_ns(i)
            sizes.append(v2.MIN_FRAME_BYTES + v2.TEMPERATURE_RESPONSE_PAYLOAD_SIZE)
        else:
            sizes.append(
                _probe_reply(
                    row,
                    v2.FrameKind.GET_TEMPERATURE_RESPONSE,
                    v2.TEMPERATURE_RESPONSE_PAYLOAD_SIZE,
                    sample,
                )
            )
            if sample is not None and (
                sample["phase"] != phase
                or row["status"] != sample["status"]
                or not finite(row["celsius"])
                or round(row["celsius"], 3) != row["celsius"]
                or row["celsius"] != sample["celsius"]
            ):
                raise ValueError("temperature differs from last attempt")
    replies, wire = sum(bool(n) for n in sizes), sum(sizes)
    observed = end["bytes_read"] - begin["bytes_read"]
    if (
        end["responses_matched"] - begin["responses_matched"] != replies
        or observed < wire
        or (phase != "running" and observed != wire)
    ):
        raise ValueError("diagnostic reader delta")
    return replies, wire


def _probe_traffic(raw, readers):
    """Bind each ordered retry to its own phase, sample and reader counters."""
    probes = raw["temperature_probes"]
    if not isinstance(probes, list) or len(probes) != len(TEMPERATURE_PHASES):
        raise ValueError("wrong probe count")
    if (
        raw.get("diagnostics_unavailable")
        and all(raw["health_samples"])
        and all(raw["temperatures"])
    ):
        raise ValueError("conflicting diagnostic errors")
    before, running, after = probes
    times = [
        before["end"]["time_ns"],
        raw["start_requested_ns"],
        raw["started_ns"],
        raw["begin"]["time_ns"],
        raw["end"]["time_ns"],
        running["begin"]["time_ns"],
        running["end"]["time_ns"],
        raw["stop_requested_ns"],
        raw["drained_ns"],
        after["begin"]["time_ns"],
    ]
    if not all(map(valid_counter, times)) or times != sorted(times):
        raise ValueError("diagnostic timing")
    traffic = []
    # The dedicated reader assigns sequential nonzero uint32 request IDs.
    # A timeout consumes an ID but adds no reply to responses_matched.
    timeouts = 0
    for i, phase in enumerate(TEMPERATURE_PHASES):
        probe = probes[i]
        replies, wire = _phase_traffic(
            probe, phase, raw["health_samples"][i], raw["temperatures"][i]
        )
        offset = (
            probe["begin"]["responses_matched"]
            - before["begin"]["responses_matched"]
            + timeouts
        )
        if (
            probe["health"]["request_id"]
            != (before["health"]["request_id"] - 1 + offset) % 0xFFFFFFFF + 1
        ):
            raise ValueError("discontinuous diagnostic request IDs")
        timeouts += 1 + len(probe["attempts"]) - replies
        traffic.append((replies, wire))
    # The running pair follows end without any intervening commands. The
    # post-drain pair follows exactly one legacy STOP-tail STATUS.
    if (
        running["begin"]["responses_matched"] != readers[1]["responses_matched"]
        or running["begin"]["bytes_read"] < readers[1]["bytes_read"]
        or after["begin"]["responses_matched"] != readers[2]["responses_matched"] + 1
        or after["begin"]["bytes_read"]
        != readers[2]["bytes_read"]
        + v2.MIN_FRAME_BYTES
        + v2.STATUS_RESPONSE_PAYLOAD_SIZE
    ):
        raise ValueError("diagnostic boundary")
    return before["end"], traffic[1]


def _warmup_bytes(case, replies, capture_bytes):
    """Replies after the baseline through the begin snapshot, excluding data."""
    # V3Session.start reads SETTINGS and INFO before the START settings echo.
    size = (
        3 * v3.MIN_FRAME_BYTES
        + 2 * v3.SETTINGS_RESPONSE_PAYLOAD_SIZE
        + v3.INFO_RESPONSE_PAYLOAD_SIZE
    )
    replies -= 3
    if (
        capture_bytes
        or case["cell"].get("rate_profile") == v3.RateProfile.GPIO8_INDEX_12MHZ
    ):
        # START refreshes the rate page. A packed page also reads the GPIO
        # capture backend, which the worker reads again at the begin snapshot.
        size += (
            v3.MIN_FRAME_BYTES
            + v3.CAPABILITIES_RESPONSE_PAYLOAD_SIZE
            + 2 * capture_bytes
        )
        replies -= 1 + 2 * int(bool(capture_bytes))
    if case["experiment"] == "static":
        # Prepare queries the bank. Enable queries it once more before writing.
        commands = 3 if case["cell"].get("bank") == "walk" else 1
        size += commands * BANK_BYTES
        replies -= commands
    # At least the begin STATUS, plus one per elapsed warmup interval.
    if replies < 1:
        return None
    return size + replies * STATUS_BYTES


def check_control_bytes(case, raw, readers, data, failures, missing):
    """Allow USB reads ahead of dispatch, but never count controls as data."""
    totals = [r.get("bytes_read") for r in readers]
    if not all(valid_counter(t) for t in totals) or None in data:
        return
    start, end, drained = (t - d for t, d in zip(totals, data))
    # The native worker polls once per second and once at each boundary.
    # SDK stop() can poll STATUS again while DRAINING, before the worker's
    # final STATUS. Only bulk replies contribute to the reader byte count.
    polls = (raw.get("status_latency") or {}).get("count")
    # One separate packed readback at each boundary and after final STATUS.
    packed = case.get("cell", {}).get("width") == 4
    capture_bytes = (
        v3.MIN_FRAME_BYTES + v3.GPIO_CAPTURE_RESPONSE_PAYLOAD_SIZE if packed else 0
    )
    tail_bytes = STOP_BYTES + STATUS_BYTES + capture_bytes
    # The first pair precedes START. The running pair follows the end
    # snapshot, and the last pair is outside even the drained reader totals.
    # Legacy 600 s workers had neither a role nor temperature probes.
    # Lost role metadata still withholds the grade even if the probes remain.
    endurance = case["duration"] == 600 and (
        raw.get("request", {}).get("qualification_role") == "endurance"
        or "temperatures" in raw
    )
    before_count = before_bytes = running_count = 0
    probes = "temperature_probes_required" in case or not {
        "temperature_probes",
        "start_requested_ns",
        "stop_requested_ns",
        "drained_ns",
    }.isdisjoint(raw)
    if probes:
        if not endurance:
            failures.append("unexpected temperature probes")
            return
        try:
            baseline, (running_count, running_bytes) = _probe_traffic(raw, readers)
            before_count = baseline["responses_matched"]
            before_bytes = baseline["bytes_read"]
        except (KeyError, IndexError, TypeError, ValueError, OverflowError):
            failures.append("temperature probe evidence")
            return
        tail_bytes += running_bytes
    elif endurance:
        before_count = running_count = 2
        before_bytes = diagnostic_bytes(raw, 0)
        tail_bytes += diagnostic_bytes(raw, 1)
    writes = 0
    if endurance or any("responses_matched" in r for r in readers):
        replies = [r.get("responses_matched") for r in readers]
        if None in replies:
            missing.append("responses_matched")
            return
        if not all(valid_counter(n) for n in replies):
            failures.append("responses_matched")
            return
        begin_count, end_count, final_count = replies
        extra = final_count - end_count - 2 - int(packed)
        if endurance:
            if begin_count < before_count + 1 + int(packed):
                failures.append("responses_matched")
            extra -= running_count
        measured = end_count - begin_count - int(packed)
        if case["experiment"] == "static":
            # Walk.step writes nine times in the measured interval. After
            # STOP, Walk.finish queries the bank twice and releases a walk.
            drive = case["cell"].get("bank") == "walk"
            writes = 9 if drive else 0
            finish = 3 if drive else 2
            measured -= writes
            extra -= finish
            tail_bytes += finish * BANK_BYTES
        if extra < 0 or (polls is not None and polls != measured):
            failures.append("responses_matched")
            return
        polls = measured
        tail_bytes += extra * STATUS_BYTES
    max_polls = case["duration"] + 1
    if polls is not None and (not valid_counter(polls) or not 1 <= polls <= max_polls):
        failures.append("STATUS count")
        return
    # bytes_read advances before the parser dispatches the read and any
    # partial frame from the previous read. No partial data remains at STOP.
    pending = case["read_size"] + v3.MAX_DATA_FRAME_BYTES - 1
    controls = drained - tail_bytes
    before_writes = controls - writes * BANK_BYTES - capture_bytes
    if probes:
        # Only the drained snapshot has no read-ahead. Subtract the measured
        # and post-window commands to reconcile the baseline exactly. Reserve
        # every STOP and final readback byte after the running diagnostic.
        running_end = raw["temperature_probes"][1]["end"]["bytes_read"]
        if (
            before_writes - polls * STATUS_BYTES - before_bytes
            != _warmup_bytes(case, begin_count - before_count, capture_bytes)
            or totals[2] - running_end < tail_bytes - running_bytes
        ):
            failures.append("temperature probe evidence")
    if not (
        totals[0] < totals[1] <= totals[2] - tail_bytes
        and start >= before_bytes + STATUS_BYTES
        and before_writes >= before_bytes + (1 + (polls or 1)) * STATUS_BYTES
        and 0 <= end - controls <= pending
        and before_writes - (polls or max_polls) * STATUS_BYTES
        <= start
        <= before_writes - (polls or 1) * STATUS_BYTES + pending
    ):
        failures.append("control and data bytes")


def valid_completions(size, direction, total, count, short, timeouts, *bins):
    """Bound bytes in one span of the SDK's atomic completion counters."""
    # Missing counters already prevent ranking. Check what remains for
    # contradictions even when a different field was omitted.
    if any(n is not None and n < 0 for n in (total, count, short, timeouts)):
        return False
    if bins:
        observed = sum(bins)
        if min(bins) < 0 or count not in (None, observed):
            return False
        count = observed
    if count is None:
        return True
    # A timeout can carry data. Its status places no constraint on length.
    if any(n is not None and n > count for n in (short, timeouts)):
        return False
    full = count - short if short is not None else 0
    if not bins:
        # Unlike IN buffers, OUT requests can be any positive length up to size.
        minimum = full * size if direction == "in" else full
        return total is None or minimum <= total <= count * size - (short or 0)
    if bins[-1] < full:
        return False

    # Remove the full reads from the highest bin. For a non-power-of-two
    # buffer, that same bin can also contain shorts up to size - 1.
    low = high = full * size
    limit = size - 1 if short is not None else size
    for bits, n in enumerate(bins):
        if bits == size.bit_length():
            n -= full
        if not n:
            continue
        # actual.bit_length() == 0 denotes exactly zero bytes.
        first = (1 << bits) // 2
        last = min((1 << bits) - 1, limit)
        if first > last:
            return False
        low += n * first
        high += n * last
    return total is None or low <= total <= high


def check_transfers(case, points, counter, failures, missing):
    """USB is sampled after the reader. Read-ahead can vary within one lease."""
    size = case.get("transfer_bytes")
    depth = case.get("in_transfers")
    if (
        not valid_counter(size)
        or not 1 <= size <= 65536
        or size % usb.HIGH_SPEED_PACKET
    ):
        failures.append("transfer_bytes")
        return
    if not valid_counter(depth) or not 1 <= depth <= 8:
        failures.append("in_transfers")

    # Older captures retain only geometry, or generation and bytes. Once
    # completion statistics are present, both boundaries must support a delta.
    stats = [p.get("transfers") for p in points]
    keys = {key for t in stats if isinstance(t, dict) for key in t}
    fields = ("completions", "short_completions", "timeouts")
    directions = []
    if "in_length_bins" in keys or any("in_" + k in keys for k in fields):
        directions.append("in")
    if "out_bytes" in keys or any("out_" + k in keys for k in fields):
        directions.append("out")
    if not directions and not keys.intersection(("in_bytes", "generation")):
        return
    generation = None
    previous = {}
    last_bytes = 0
    for point, transfers in zip(points, stats):
        if not isinstance(transfers, dict):
            continue  # Missing or malformed geometry is reported by grade().
        current = counter(transfers, "generation")
        if current is not None:
            if not 1 <= current <= 0xFFFF or generation not in (None, current):
                failures.append("USB generation")
            generation = current
            diagnostics = point.get("diagnostics")
            if isinstance(diagnostics, dict):
                for key, expected in (
                    ("generation", current),
                    ("previous_generation", current - 1),
                ):
                    if key in diagnostics and counter(diagnostics, key) != expected:
                        failures.append("USB generation")
        completed = counter(transfers, "in_bytes")
        read = (point.get("reader") or {}).get("bytes_read")
        if completed is not None:
            if completed < last_bytes or (valid_counter(read) and completed < read):
                failures.append("in_bytes")
            last_bytes = completed
        bins = ()
        if "in_length_bins" in keys:
            bins = transfers.get("in_length_bins")
            if bins is None:
                missing.append("in_length_bins")
                bins = ()
            elif (
                not isinstance(bins, (tuple, list))
                or len(bins) != size.bit_length() + 1
                or not all(valid_counter(n) and n < 1 << 64 for n in bins)
            ):
                failures.append("in_length_bins")
                bins = ()
        for direction in directions:
            total = completed if direction == "in" else counter(transfers, "out_bytes")
            counts = tuple(counter(transfers, f"{direction}_{k}") for k in fields)
            totals = (total, *counts)
            if direction == "in":
                totals += tuple(bins)
            if not valid_completions(size, direction, *totals):
                failures.append("USB completion capacity")
            if direction in previous:
                # If a histogram is missing, still check the shared counters.
                span = (
                    b - a if a is not None and b is not None else None
                    for a, b in zip(previous[direction], totals)
                )
                if not valid_completions(size, direction, *span):
                    failures.append("USB completion interval")
            previous[direction] = totals


def prefix_errors(case, s, capacity, a, b):
    """Compare two snapshots of the same lossless stream in frame order."""
    if a[0] > b[0]:
        a, b = b, a
    old_frames, old_items, old_encoded, low, high = a
    frames, items, encoded, least, most = b
    blocks = frames - old_frames
    # Only STOP can leave a short frame. Production can prove a later
    # frame even when neither prefix has an encoded byte count.
    if blocks and capacity:
        if old_items is not None and old_items != old_frames * capacity:
            yield s + " prefix items"
        if old_items is None:
            old_items = old_frames * capacity
    if (
        capacity
        and None not in (items, old_items)
        and not blocks <= items - old_items <= blocks * capacity
    ):
        yield s + " prefix items"
    if encoded is None or old_encoded is None:
        return
    payload = encoded - old_encoded
    if not blocks <= payload <= blocks * FULL:
        yield s + " transmitted framing"
    if (
        capacity
        and None not in (items, old_items)
        and not valid_payload(
            case,
            s,
            capacity,
            blocks,
            items - old_items,
            payload,
            (least - high, most - low),
        )
    ):
        yield s + " transmitted payload"


def wire_frame_bounds(wire, prefixes, min_full, max_full, min_tail):
    """Intersect the wire-length bounds on each side of every known prefix."""
    lower, upper = 0, wire // min_tail
    for frames, _, encoded, _, _ in prefixes:
        if encoded is None:
            continue
        delta = wire - frames * FRAME_OVERHEAD - encoded
        fewest = (abs(delta) + max_full - 1) // max_full
        most = 1 + (abs(delta) - min_tail) // min_full
        if delta < 0:
            fewest, most = -most, -fewest
        lower = max(lower, frames + fewest)
        upper = min(upper, frames + most)
    return lower, upper


def check_transmissions(case, s, capacity, statuses, observations, counter, failures):
    """Reconcile packet production and release independently of reader timing."""
    size = width(case, s)
    compressed = compressed_policy(case, s)
    previous = {}

    def supplied(status, field):
        key = s + "_" + field
        if key not in status or (
            status[key] is None and not field.endswith("_produced")
        ):
            return None
        value = counter(status, key)
        if value is not None:
            if value < previous.get(key, 0):
                failures.append(key)
            previous[key] = value
        return value

    def release_prefix(frames, items, encoded, completed, raw):
        # Deferred codec completions may include READY frames awaiting USB.
        least, most = 0, frames
        if compressed and completed is not None and raw is not None:
            least = max(0, raw - (completed - frames))
            most = min(frames, raw)
        return frames, items, encoded, least, most

    previous_frames = previous_items = 0
    releases = {}
    sparse = []
    prefixes = [(0, 0, 0, 0, 0)]
    for i, status in enumerate(statuses):
        produced = supplied(status, "frames_produced")
        count = supplied(status, "items_produced")
        if capacity and count is not None and produced is None:
            # An item total fixes the frame count even for a short STOP tail.
            produced = (count + capacity - 1) // capacity
        if capacity and produced is not None and count is not None:
            added = produced - previous_frames
            if not added <= count - previous_items <= added * capacity:
                failures.append(s + " production capacity")
            previous_frames, previous_items = produced, count
        if produced is not None:
            # Even a frame count alone can rule out an earlier short tail.
            prefixes.append((produced, count, None, 0, produced))

        logical = supplied(status, "logical_bytes_transmitted")
        encoded = supplied(status, "encoded_bytes_transmitted")
        wire = supplied(status, "wire_bytes_transmitted")
        items = frames = None
        if logical is not None:
            items, remainder = divmod(logical, size)
            if remainder:
                failures.append(s + " transmitted items")
        # RAW and PACK12 have fixed encoded strides, even when STATUS
        # omits the logical counter. A pair is one four-byte logical item.
        stride = (
            (3 if compressed else 4)
            if s == "adc"
            else (None if compressed or case["cell"]["width"] == 4 else size)
        )
        if stride and encoded is None and wire is not None and capacity:
            # All frames preceding a possible short tail are full.
            full, tail = divmod(wire, capacity * stride + FRAME_OVERHEAD)
            encoded = wire - (full + bool(tail)) * FRAME_OVERHEAD
        if stride and encoded is not None:
            inferred, remainder = divmod(encoded, stride)
            if remainder or inferred < 0 or (items is not None and inferred != items):
                failures.append(s + " encoded stride")
            if items is None:
                items = inferred
        if wire is not None and encoded is not None:
            frames, remainder = divmod(wire - encoded, FRAME_OVERHEAD)
            if remainder:
                failures.append(s + " transmitted framing")
        elif capacity and items is not None:
            # Only the last frame can be short. Bound a sparse STATUS by
            # that layout without filling in any missing evidence.
            frames = (items + capacity - 1) // capacity
            if wire is not None:
                encoded = wire - frames * FRAME_OVERHEAD

        if capacity and frames is not None and items is None:
            # Variable-length encodings leave item counts ambiguous. A later
            # frame proves this prefix is full. Equal counts identify the
            # same tail, without converting inferred values to observations.
            if produced is not None and frames < produced:
                items = frames * capacity
            for arrived, blocks, _ in observations:
                if blocks is not None and frames < blocks:
                    items = frames * capacity
                elif blocks == frames and arrived is not None:
                    items = arrived
        if items is not None and count is not None and items > count:
            failures.append(s + " transmitted items")

        # Releases can consume frames queued before this interval. The
        # remaining items must fit the frames still awaiting release.
        if produced is not None and frames is not None:
            pending = produced - frames
            if pending == 0 and items is None:
                # No queued frame can hold any produced items. This constrains
                # the payload even if logical bytes were not reported.
                items = count
            if pending < 0 or (
                capacity
                and count is not None
                and items is not None
                and not pending <= count - items <= pending * capacity
            ):
                failures.append(s + " outstanding production")

        # The current reader can lead or lag STATUS. The preceding reader
        # had already dispatched its data before this STATUS was requested.
        for arrived, blocks, received in observations[:i]:
            for value, seen in (
                (count, arrived),
                (produced, blocks),
                (items, arrived),
                (frames, blocks),
                (wire, received),
            ):
                if value is not None and seen is not None and value < seen:
                    failures.append(s + " behind prior reader")

        completed = supplied(status, "codec_completed")
        raw = supplied(status, "codec_raw")
        if (
            compressed
            and completed is not None
            and (
                (frames is not None and frames > completed)
                or (produced is not None and completed > produced)
                or (raw is not None and raw > completed)
            )
        ):
            failures.append(s + " codec completion")
        if s == "adc" and raw:
            failures.append("ADC PACK12 fallback")
        if frames is None:
            if capacity and wire is not None:
                # Wait for all production, release and reader prefixes.
                sparse.append((i, wire, produced, completed, raw))
            continue
        if max(releases.values(), default=0) > frames:
            failures.append(s + " release regression")
        releases[i] = frames
        prefixes.append(release_prefix(frames, items, encoded, completed, raw))

    # A prefix is identified by its frame count, regardless of snapshot
    # order. Check every pair so a sparse middle point cannot mask a gap.
    for items, frames, wire in observations:
        if frames is not None:
            payload = None if wire is None else wire - frames * FRAME_OVERHEAD
            prefixes.append((frames, items, payload, 0, frames))
    for i, prefix in enumerate(prefixes):
        for other in prefixes[:i]:
            failures.extend(prefix_errors(case, s, capacity, other, prefix))

    if not sparse:
        return

    # A full frame needs a packed page or at least one RLE record. A short
    # last frame can carry just one item (RAW for RLE_AUTO).
    packed = case["cell"]["width"] == 4
    max_full = FRAME_OVERHEAD + (capacity // 2 if packed else capacity * size)
    min_full = max_full if packed else FRAME_OVERHEAD + 2 + size
    min_tail = FRAME_OVERHEAD + size
    last = max(p[0] for p in prefixes)
    tail = next((n for f, n, *_ in prefixes if f == last and n is not None), None)

    def fits(index, observed):
        # At most three STATUS snapshots. Try a joint layout without
        # promoting a possible count to an observed counter.
        if index == len(sparse):
            return True
        i, wire, produced, completed, raw = sparse[index]
        if wire % size:
            return False  # Even a short GPIO16 RAW tail carries whole samples.
        lower, upper = wire_frame_bounds(wire, observed, min_full, max_full, min_tail)
        for j, frames in releases.items():
            if j < i:
                lower = max(lower, frames)
            else:
                upper = min(upper, frames)
        for _, blocks, _ in observations[:i]:
            if blocks is not None:
                lower = max(lower, blocks)
        if produced is not None:
            upper = min(upper, produced)
        if compressed and completed is not None:
            upper = min(upper, completed)
            if raw is not None:
                # At most completed - raw frames can save space through
                # RLE. Allow one additional short frame at STOP.
                savings = (completed - raw) * (max_full - min_full)
                upper = min(upper, (wire + savings + max_full - min_tail) // max_full)
        if tail is not None and tail < last * capacity:
            upper = min(upper, last)
        # Full RAW blocks and the header are also record-aligned for
        # GPIO8 and GPIO16. Only a short RAW tail could break alignment.
        later_wire = sparse[-1][1] > wire
        if not packed and wire % (2 + size):
            if later_wire or (completed is not None and raw == 0):
                return False
            lower = max(lower, last)

        for frames in range(lower, upper + 1):
            items = tail if frames == last else None
            if frames < last or later_wire:
                items = frames * capacity
            encoded = wire - frames * FRAME_OVERHEAD
            candidate = release_prefix(frames, items, encoded, completed, raw)
            if any(
                error
                for p in observed
                for error in prefix_errors(case, s, capacity, p, candidate)
            ):
                continue
            if fits(index + 1, [*observed, candidate]):
                return True
        return False

    if not fits(0, prefixes):
        failures.append(s + " transmitted framing")


def check_packed(case, raw, statuses, expect, failures):
    cell = case["cell"]
    if cell["width"] != 4:
        if raw.get("gpio_encoding") == v3.Encoding.GPIO4_PACKED:
            failures.append("unexpected packed encoding")
        return
    if case.get("experiment") == "gpio4":
        expect(raw, "gpio_capture_id", 4)
        expect(raw, "gpio_encoding", int(v3.Encoding.GPIO4_PACKED))
        for status in statuses:
            expect(status, "gpio_capture_id", 4)
            expect(status, "gpio_capture_root_hz", 24000000)
            expect(status, "gpio_capture_compare", 8 - cell["rate_profile"])
            expect(status, "active_page", cell["rate_profile"])
            expect(status, "gpio_descriptor_errors", 0)
        return
    expect(raw, "gpio_capture_id", 5)
    expect(raw, "gpio_encoding", int(v3.Encoding.GPIO4_PACKED))
    if cell["source"] != "hardware":
        return
    expect(raw.get("stop_tail_items") or {}, "gpio", 0)
    for status in statuses:
        expect(status, "gpio_capture_id", 5)
        expect(status, "active_page", cell["rate_profile"])
        expect(status, "encoding", 3)
        mask = status.get("page_mask")
        if (
            not valid_counter(mask)
            or mask > 31
            or not mask & (1 << (cell["rate_profile"] - 6))
        ):
            failures.append("packed page mask")
        expect(status, "gpio_shifter_overflows", 0)
        expect(status, "gpio_descriptor_errors", 0)
        root = status.get("gpio_capture_root_hz")
        compare = status.get("gpio_capture_compare")
        if not (
            valid_counter(root)
            and 0 < root <= 120_000_000
            and any(
                root * a * b == 480_000_000 for a in range(1, 9) for b in range(1, 9)
            )
            and valid_counter(compare)
            and compare >> 8 == 15
            and root == 2 * ((compare & 255) + 1) * cell["gpio_rate_hz"]
        ):
            failures.append("FlexIO2 clock readback")
    count = statuses[-1].get("gpio_items_produced")
    if not valid_counter(count) or count % 8:
        failures.append("FlexIO2 incomplete STOP word")


def check_native_queues(case, raw, points, readers, counter, expect, failures, missing):
    queued = [0, 0]
    native = raw.get("request", {}).get("controls", {}).get("native", {})
    # The owned native worker configures at most 64 buffered blocks.
    limit = native.get("max_buffered_blocks", 64)
    if not valid_counter(limit) or not 1 <= limit <= 64:
        failures.append("max_buffered_blocks")
        limit = 64
    high_water = 0
    last_frames = 0
    min_other_frames = 0
    check_transfers(case, points, counter, failures, missing)
    for i, r in enumerate(readers):
        total = counter(r, "bytes_read")
        if i < len(points) and total is not None:
            expect(points[i], "wire_bytes", total)
        if "block_queue_high_water" in r:
            high = counter(r, "block_queue_high_water")
            if high is not None:
                if not high_water <= high <= limit:
                    failures.append("block_queue_high_water")
                high_water = high
        depth = counter(r, "queued_blocks")
        if depth is not None:
            if depth > limit or ("block_queue_high_water" in r and depth > high_water):
                failures.append("queued_blocks")
            high_water = max(high_water, depth)
        # Events stay in the aggregate. At most one envelope can be counted
        # before its block or reply is dispatched by the single reader.
        if "frames_received" in r:
            frames = counter(r, "frames_received")
            counts = [r.get(s + "_frames_received") for s in streams(case)]
            counts.append(r.get("responses_matched", 0))
            if frames is not None:
                if frames < last_frames:
                    failures.append("frames_received")
                last_frames = frames
                if all(map(valid_counter, counts)):
                    extra = frames - sum(counts)
                    if extra < min_other_frames:
                        failures.append("frames_received")
                    min_other_frames = max(min_other_frames, extra - 1)
    # The worker snapshots the drained parser before post-STOP diagnostics.
    parser = raw.get("final_parser") or {}
    if "frames_decoded" in parser or "bytes_received" in parser:
        for source, key in (
            ("frames_received", "frames_decoded"),
            ("bytes_read", "bytes_received"),
        ):
            received = counter(readers[-1], source)
            if received is not None:
                expect(parser, key, received)
    return queued


def check_webusb(case, raw, points, statuses, counter, expect, failures, missing):
    """Recheck the browser's lease, read-only CDC witness and STOP boundary."""
    from thingdone_daq import usb_transport

    from firmware.tools.release140_plan import cell

    if (
        case["cell"] not in (cell(2), cell(4))
        or case["transport"] != "usb"
        or case["stimulus"] != "unstimulated"
    ):
        failures.append("unexpected WebUSB case")
    request = raw.get("request") or {}
    expect(request, "webusb_release", True)
    expect(request, "simulate", False)
    expect(request.get("case") or {}, "required_mbps", 480)
    expect(request.get("case") or {}, "rate_profile", case["cell"]["rate_profile"])
    serial = (raw.get("board") or {}).get("hardware_serial")
    if serial:
        expect(request, "hardware_serial", serial)
    page = request.get("page_sha256")
    if not page:
        missing.append("page_sha256")
    elif not isinstance(page, str) or not SHA256_PATTERN.fullmatch(page):
        failures.append("page_sha256")
    else:
        expect(raw.get("page") or {}, "source_sha256", page)
    timing = raw.get("applied_timing") or {}
    expect(timing, "v3_settings_hex", case["settings_hex"])
    expect(timing, "gpio_sample_rate_hz", rate(case, "gpio"))
    expect(timing, "gpio_sample_period_ticks", v3.TIMESTAMP_HZ // rate(case, "gpio"))
    expect(timing, "timestamp_hz", v3.TIMESTAMP_HZ)
    expect(timing, "adc_pair_rate_hz", 0)
    expect(raw, "vid_pid", [usb.VID, usb.PID])
    expect(raw, "usb_configuration_value", usb.CONFIGURATION)
    endpoints = raw.get("endpoints") or {}
    expect(endpoints, "in", usb.BULK_IN & 15)
    expect(endpoints, "out", usb.BULK_OUT)
    expect(endpoints, "packetSize", usb.HIGH_SPEED_PACKET)
    # GET_URL returns bLength, URL descriptor type, HTTPS scheme and UTF-8 suffix.
    suffix = usb.LANDING_URL.removeprefix("https://").encode()
    expect(
        raw, "landing_descriptor_hex", (bytes([len(suffix) + 3, 3, 1]) + suffix).hex()
    )

    run = raw.get("run_id")
    if valid_run_id(run):
        expect(timing, "run_id", run)
    generation = counter(raw, "generation")
    if generation is not None and not 1 <= generation <= 0xFFFF:
        failures.append("USB generation")
    for status in statuses:
        expect(status, "response_status", 0)
        expect(status, "error_code", 0)
        for unit in ("frames", "items"):
            counter(status, "gpio_" + unit + "_produced")
            expect(status, "gpio_" + unit + "_dropped", 0)
            expect(status, "adc_" + unit + "_produced", 0)
            expect(status, "adc_" + unit + "_dropped", 0)
    for unit in ("frames", "items"):
        expect(raw.get("final_reader") or {}, "adc_" + unit + "_received", 0)
        expect((raw.get("final_decoded") or {}).get("adc") or {}, unit, 0)
    for point in points:
        expect(point, "missing_items", 0)
        diagnostic = point.get("diagnostic_hex")
        if diagnostic is None or point.get("diagnostics") is None:
            missing.append("vendor diagnostics")
        elif generation is not None:
            try:
                decoded = usb_transport.decode_vendor_diagnostics(
                    bytes.fromhex(diagnostic), generation
                )
            except (
                ValueError,
                TypeError,
                usb_transport.UsbSessionError,
                usb_transport.UsbLeaseLostError,
            ):
                failures.append("vendor ownership")
            else:
                expect(point, "diagnostics", decoded)
        for s in ("adc", "gpio"):
            stream = stream_snapshot(point, s)
            expect(stream, "gaps", 0)
            for unit in ("items", "frames"):
                received = counter(point.get("reader") or {}, f"{s}_{unit}_received")
                if received is not None:
                    expect(stream, unit, received)
            if s == "gpio" and valid_counter(stream.get("items")):
                expect(stream, "index", stream["items"])
        wire = counter(point, "wire_bytes")
        payload = counter(point.get("reader") or {}, "gpio_wire_bytes_received")
        if wire is not None and payload is not None and wire < payload:
            failures.append("WebUSB wire bytes")

    cdc = raw.get("cdc") or {}
    expect(cdc, "simulated", False)
    expect(cdc, "build_id", case["build"]["build_id"])
    cdc_status = cdc.get("status") or {}
    expect(cdc_status, "state", DeviceState.RUNNING)
    for key in (*STATUS_ZERO, *stream_faults("gpio")):
        if cdc_status.get(key):
            failures.append("CDC " + key)
    owner = raw.get("final_owner") or {}
    expect(owner, "state", 1)
    if generation is not None:
        expect(owner, "generation", generation)
    stop = raw.get("stop_response") or {}
    if valid_run_id(run):
        expect(cdc_status, "run_id", run)
        expect(stop, "run_id", run)
    expect(stop, "response_status", 0)
    expect(stop, "error_code", 0)
    pending = counter(stop, "pending_frames")
    if pending is not None:
        expect(stop, "state", DeviceState.DRAINING if pending else DeviceState.STOPPED)
    for key in (
        "missing_items",
        "sequence_errors",
        "parser_errors",
        "checksum_errors",
        "buffered_bytes",
        "discarded_bytes",
        "queued_blocks",
        "queued_bytes",
    ):
        expect(raw.get("final_loss") or {}, key, 0)
    expect(raw, "transport_closed", True)
    found = raw.get("rediscovery") or {}
    expect(found, "vid_pid", [usb.VID, usb.PID])
    if serial:
        expect(cdc, "hardware_serial", serial)
        expect(found, "hardware_serial", serial)


def check_reader(case, raw, expect, failures, missing, *, zero_start=False):
    """Reconcile warmup, window and drain separately from foreground delivery."""

    def counter(record, key):
        value = record.get(key)
        if value is None:
            missing.append(key)
        elif not valid_counter(value) or value >= 1 << 64:
            failures.append(key)
        else:
            return value
        return None

    points = [raw.get(k) or {} for k in ("begin", "end")]
    readers = [p.get("reader") or {} for p in points] + [raw.get("final_reader") or {}]
    final = raw.get("final_status") or {}
    statuses = [p.get("status") or {} for p in points] + [final]
    check_packed(case, raw, statuses, expect, failures)
    data_bytes = [0, 0, 0]
    decoded = [0, 0]
    browser = case.get("experiment") == "webusb"
    if browser:
        check_webusb(case, raw, points, statuses, counter, expect, failures, missing)
        # The page decodes synchronously in the worker. There is no SDK block queue.
        queued = [None, None]
    else:
        queued = check_native_queues(
            case, raw, points, readers, counter, expect, failures, missing
        )
    fields = ("items", "frames", "wire_bytes")
    if "gpio" not in streams(case):
        for record in [*readers, *statuses]:
            for key in record:
                if (
                    record[key] is not None
                    and key.startswith("gpio_")
                    and key.endswith(
                        (
                            "_received",
                            "_produced",
                            "_transmitted",
                            "_dropped",
                            "_errors",
                            "_overruns",
                        )
                    )
                ):
                    expect(record, key, 0)
        for k in ("items", "frames"):
            if k in raw.get("final_decoded", {}).get("gpio", {}):
                expect(raw["final_decoded"]["gpio"], k, 0)
    if "adc" not in streams(case):
        # Older captures omit inactive counters. Any supplied activity or
        # loss still contradicts the GPIO-only tuple.
        def inactive(record, *keys):
            if not isinstance(record, dict):
                failures.append("inactive ADC counters")
                return
            for key in keys:
                if key in record:
                    expect(record, key, 0)

        for r in readers:
            inactive(
                r, *(f"adc_{field}_received" for field in (*fields, "decoded_bytes"))
            )
        # V3 exposes both layouts even on a GPIO-only run. The other ADC
        # STATUS fields count activity or loss. None means unavailable.
        layout = {"adc_items_per_frame", "adc_max_frame_bytes", "adc_retention_ticks"}
        for status in statuses:
            for key, value in status.items():
                if (
                    key.startswith("adc_")
                    and key not in layout
                    and (value is not None or key.endswith(("_produced", "_dropped")))
                ):
                    expect(status, key, 0)
        for point in points:
            adc = stream_snapshot(point, "adc")
            if not isinstance(adc, dict):
                failures.append("inactive ADC stream")
            else:
                for key in ("items", "frames", "index", "tick", "consumed"):
                    if adc.get(key) is not None:
                        expect(adc, key, 0)
            for key in ("checked", "mismatches"):
                inactive(point.get(key) or {}, "adc")
        for key in ("final_checked", "final_mismatches", "synthetic_bad_frames"):
            inactive(raw.get(key) or {}, "adc")
        inactive((raw.get("final_decoded") or {}).get("adc") or {}, "items", "frames")
        inactive(raw.get("stop_counters") or {}, *STOP["adc"], "adc_raw_ring_overruns")
        inactive(raw.get("stop_tail_items") or {}, "adc")
    settings = bytes.fromhex(case["settings_hex"])
    for s in streams(case):
        size = width(case, s)
        compressed = compressed_policy(case, s)
        offset = (
            v3.SETTINGS_GPIO_POLICY_OFFSET
            if s == "gpio"
            else v3.SETTINGS_ADC_POLICY_OFFSET
        )
        if settings[offset] != int(compressed):
            failures.append(s + " policy")
        capacity = counter(final, s + "_items_per_frame")
        if capacity is not None and capacity * size != FULL:
            failures.append(s + " frame capacity")
        capacity = FULL // size
        peak = FULL // 2 if s == "gpio" and case["cell"]["width"] == 4 else FULL
        expect(final, s + "_max_frame_bytes", FRAME_OVERHEAD + peak)

        observations = [
            tuple(counter(r, f"{s}_{field}_received") for field in fields)
            for r in readers
        ]
        check_transmissions(
            case, s, capacity, statuses, observations, counter, failures
        )
        before = (0, 0, 0)
        for i, current in enumerate(observations):
            items, frames, wire = current
            if wire is None or data_bytes[i] is None:
                data_bytes[i] = None
            else:
                data_bytes[i] += wire
            if items is not None:
                expect(readers[i], s + "_decoded_bytes_received", items * size)
            if capacity and None not in current and None not in before:
                n, f, w = (v - u for u, v in zip(before, current))
                if not valid_payload(case, s, capacity, f, n, w - FRAME_OVERHEAD * f):
                    failures.append(s + " frame accounting")
            before = current

        items, frames, wire = observations[-1]
        if items is not None:
            expect(final, s + "_logical_bytes_transmitted", items * size)
        if wire is not None:
            expect(final, s + "_wire_bytes_transmitted", wire)
        if frames is not None and wire is not None:
            encoded = wire - FRAME_OVERHEAD * frames
            expect(final, s + "_encoded_bytes_transmitted", encoded)
            fallbacks = None
            if compressed:
                expect(final, s + "_codec_completed", frames)
                fallbacks = counter(final, s + "_codec_raw")
                if s == "adc" and fallbacks:
                    failures.append("ADC PACK12 fallback")
            if (
                capacity
                and items is not None
                and not valid_payload(
                    case, s, capacity, frames, items, encoded, fallbacks
                )
            ):
                failures.append(s + " final payload")

        previous_index = 0
        indexed = rate(case, s) > v3.TIMESTAMP_HZ
        # Some workers also record foreground consumption on tick pages.
        foreground = case.get("foreground", False)
        for i, point in enumerate(points):
            items, frames, _ = observations[i]
            data = stream_snapshot(point, s)
            index = counter(data, "index")
            if index is not None:
                if index <= previous_index and not (
                    zero_start and i == 0 and index == 0
                ):
                    failures.append(s + " index")
                previous_index = index
                if foreground or indexed or "consumed" in data:
                    expect(data, "consumed", index)
                if indexed:
                    if data.get("tick") is not None:
                        failures.append(s + " indexed timestamp")
                else:
                    expect(data, "tick", index * (v3.TIMESTAMP_HZ // rate(case, s)))
            if items is None:
                decoded[i] = None
            else:
                expect(data, "items", items)
                if decoded[i] is not None:
                    decoded[i] += items * size
            # Cursors advance only on whole consumed blocks. The reader's
            # queue may contain blocks from either stream at each boundary.
            if None in (capacity, items, frames, index, queued[i]):
                queued[i] = None
            elif index > items or (index < items and index % capacity):
                failures.append(s + " consumer position")
            else:
                queued[i] += frames - (index + capacity - 1) // capacity

    for i, point in enumerate(points):
        if decoded[i] is not None:
            expect(point, "decoded_bytes", decoded[i])
        if queued[i] is not None:
            expect(readers[i], "queued_blocks", queued[i])
    if not browser:
        check_control_bytes(case, raw, readers, data_bytes, failures, missing)


def delivery_totals(final, reader, consumed, stream, unit):
    key = f"{stream}_{unit}"
    return {
        "produced": final.get(key + "_produced"),
        "received": reader.get(key + "_received"),
        "decoded": consumed.get(unit),
        "dropped": final.get(key + "_dropped"),
    }


def grade_transition_leg(cell, leg, simulated, controls):
    """Grade a single epoch without assuming a fresh reader or USB-only geometry."""
    errors = leg["errors"]
    case = {
        "cell": cell,
        "duration": 1,
        "experiment": "transition",
        "settings_hex": leg["settings_hex"],
        "read_size": controls["native"]["read_size"],
        **controls["vendor"],
    }
    if not valid_stop(leg):
        errors.append("incomplete STOP")
    if (
        leg["applied_settings_hex"] != leg["settings_hex"]
        or leg["settings_hex"] != settings_for(cell).to_bytes().hex()
    ):
        errors.append("wrong applied layout")
    if leg["start_attempts"] != 1:
        errors.append("expected exactly one START")
    if leg.get("trace_truncated") or any(
        r.get("error_code") != 0 or "error" in r for r in leg["responses"]
    ):
        errors.append("failed or incomplete request trace")
    ids = [r.get("request_id") for r in leg["responses"]]
    if len(set(ids)) != len(ids) or not all(map(valid_run_id, ids)):
        errors.append("invalid or repeated request ID")
    for command in ("CONFIGURE", "START", "STOP"):
        replies = [r for r in leg["responses"] if r["command"] == command]
        if len(replies) != 1 or replies[0].get("error_code") != 0:
            errors.append(command + " response")
        elif command != "CONFIGURE" and replies[0]["run_id"] != leg["run_id"]:
            errors.append(command + " run ID")
    begin, end = leg["begin"], leg["end"]
    if not simulated and end["time_ns"] - begin["time_ns"] < 10**9:
        errors.append("short window")

    def expect(record, key, value):
        if record.get(key) != value:
            errors.append(key)

    reader = leg["final_reader"]
    check_reader(case, leg, expect, errors, errors, zero_start=True)
    if set(leg.get("first_data", {})) != set(streams(case)):
        errors.append("first data streams")
    for first in leg.get("first_data", {}).values():
        if (
            first["run_id"] != leg["run_id"]
            or first["sequence"]
            or first["index"]
            or first["ticks"]
            or not first["items"]
            or not first["flags"] & v3.FrameFlag.EPOCH_START
        ):
            errors.append("invalid initial epoch")
    for record, keys in ((reader, READER_ZERO), (leg["final_parser"], PARSER_ZERO)):
        errors.extend(k for k in keys if record.get(k) != 0)
    final = leg["final_status"]
    for status in (begin["status"], end["status"], final):
        errors.extend(k for k in STATUS_ZERO if status.get(k))
    check_stop_counts(case, leg, expect, errors, simulated=simulated)
    for stream in streams(case):
        if not simulated:
            elapsed = (end["time_ns"] - begin["time_ns"]) / 1e9
            count = end["streams"][stream]["items"] - begin["streams"][stream]["items"]
            if elapsed <= 0 or abs(count / elapsed / rate(case, stream) - 1) > 0.01:
                errors.append(stream + " rate")
        if end["streams"][stream]["items"] <= begin["streams"][stream]["items"]:
            errors.append(stream + " empty window")
        errors.extend(k for k in stream_faults(stream) if final.get(k))
        for unit in ("frames", "items"):
            totals = delivery_totals(
                final, reader, leg["final_decoded"][stream], stream, unit
            )
            n = totals["produced"]
            if (
                not valid_counter(n)
                or not n
                or totals["dropped"] != 0
                or n != totals["received"]
                or n != totals["decoded"]
            ):
                errors.append(stream + " " + unit + " delivery")


def valid_run_id(value):
    return valid_counter(value) and 0 < value < 1 << 32


def valid_stop(raw):
    """Recheck the run and drain even for a retained foreign grade."""
    run_id = raw.get("run_id")
    final = raw.get("final_status") or {}
    reader = raw.get("final_reader") or {}
    depths = (
        final.get("pending_frames"),
        (raw.get("stop_counters") or {}).get("packet_owned_depth"),
        *(reader.get(k) for k in DRAIN),
    )
    return (
        valid_run_id(run_id)
        and valid_run_id(final.get("run_id"))
        and final["run_id"] == run_id
        and valid_counter(final.get("state"))
        and final["state"] == DeviceState.STOPPED
        and all(valid_counter(depth) and depth == 0 for depth in depths)
    )


def grade(case, summary, reference=None):
    failures = []
    missing = []
    metrics = {}
    totals = {}
    rows = summary.get("evidence") or []
    row = rows[0] if rows else {}
    raw = row.get("raw", {})
    board = raw.get("board", {})
    kind = row.get("evidence_kind")
    simulated = (
        kind != "physical"
        or board.get("simulated") is not False
        or raw.get("request", {}).get("simulate") is True
    )
    fixture_run = "fixture_reason" in summary
    browser = case["experiment"] == "webusb" and not fixture_run
    if settings_for(case["cell"]).to_bytes().hex() != case["settings_hex"]:
        failures.append("case settings")

    def expect(record, key, value):
        actual = record.get(key)
        if actual is None:
            missing.append(key)
        elif (
            actual != value
            or (type(value) is bool and actual is not value)
            or (
                isinstance(value, int)
                and type(value) is not bool
                and not valid_counter(actual)
            )
        ):
            failures.append(key)

    def zero(record, keys):
        for key in keys:
            expect(record, key, 0)

    def change(a, b, key):
        if any(
            p.get(key) is not None and (not valid_counter(p[key]) or p[key] >= 1 << 64)
            for p in (a, b)
        ):
            failures.append(key)
            return None
        try:
            value = delta(a, b, key)
        except (TypeError, ValueError):
            failures.append(key)
            return None
        if value is None:
            missing.append(key)
        return value

    if (
        len(rows) > 1
        or raw.get("errors")
        or row.get("result") == "FAIL"
        or summary.get("outcome") in ("FAIL", "TEST_FAIL", "INFRASTRUCTURE_FAIL")
    ):
        failures.append("worker failure")
    if raw.get("unavailable") or "errors" not in raw:
        missing.append("worker capture")
    expect(row, "case", case["cell"])
    expect(board, "build_id", case["build"]["build_id"])
    expect(raw.get("usb", {}), "negotiated_mbps", 480)
    for key in ("advertised_settings_hex", "applied_settings_hex"):
        expect(raw, key, case["settings_hex"])
    if not browser:
        expect(raw, "gaps", {})
        expect(raw, "sequence_errors", 0)
    a, b = raw.get("begin") or {}, raw.get("end") or {}
    final = raw.get("final_status") or {}
    reader = raw.get("final_reader") or {}
    run_id = raw.get("run_id")
    if fixture_run:
        expect(summary, "case_id", case["case_id"])
    if run_id is None:
        missing.append("run_id")
    elif not valid_run_id(run_id):
        failures.append("run_id")
    geometry = [a.get("transfers"), b.get("transfers")]
    controls = raw.get("request", {}).get("controls", {})
    if browser or "vendor" in controls:
        geometry.append(controls.get("vendor"))
    for transfers in geometry if case["transport"] != "serial" else []:
        if transfers is not None and not isinstance(transfers, dict):
            failures.append("transfers")
        else:
            for key in ("in_transfers", "transfer_bytes"):
                expect(transfers or {}, key, case.get(key))
    for point in (a, b):
        zero(point, ("parser_errors", "sequence_errors", "checksum_errors"))
        diagnostics = point.get("diagnostics")
        if diagnostics is not None:
            if isinstance(diagnostics, dict):
                expect(diagnostics, "run_valid", 1)
                if run_id:
                    expect(diagnostics, "run_id", run_id)
                zero(
                    diagnostics,
                    ("pressure_evictions", "pool_exhaustions", "short_writes"),
                )
            else:
                failures.append("diagnostics")
        status = point.get("status") or {}
        expect(status, "state", DeviceState.RUNNING)
        if run_id:
            expect(status, "run_id", run_id)
        for name, value in status.items():
            if value and name.endswith(
                ("_errors", "_dropped", "_overruns", "_error_events", "_drops")
            ):
                failures.append(name)
    if run_id:
        expect(final, "run_id", run_id)
    expect(final, "state", DeviceState.STOPPED)
    zero(final, (*STATUS_ZERO, "pending_frames"))
    stop = raw.get("stop_counters") or {}
    if not browser:
        zero(reader, (*READER_ZERO, *DRAIN))
        for snapshot in (a.get("reader") or {}, b.get("reader") or {}, reader):
            for key in snapshot:
                if key in READER_ZERO or key.endswith(
                    ("_queue_drops", "_blocks_discarded")
                ):
                    expect(snapshot, key, 0)
        zero(raw.get("final_parser") or {}, PARSER_ZERO)
        expect(stop, "packet_owned_depth", 0)
        check_stop_counts(case, raw, expect, failures, simulated=simulated)
    if raw.get("started_ns") is None or a.get("time_ns") is None:
        missing.append("warmup")
    elif not valid_counter(raw["started_ns"]) or not valid_counter(a["time_ns"]):
        failures.append("warmup")
    elif a["time_ns"] - raw["started_ns"] < case["warmup"] * 1e9:
        failures.append("short warmup")
    elapsed = change(a, b, "time_ns")
    if elapsed is not None and elapsed < case["duration"] * 1e9:
        failures.append("short window")
    seconds = elapsed / 1e9 if elapsed else None
    metrics["seconds"] = seconds
    for key, label, factor in (
        ("cpu_ns", "cpu_percent", 1e-7),
        ("decoded_bytes", "logical_MB_s", 1e-6),
        ("wire_bytes", "wire_MB_s", 1e-6),
    ):
        if browser and key == "cpu_ns":
            continue  # Browser process CPU statistics are not a throughput gate.
        diff = change(a, b, key)
        if diff is not None and seconds:
            metrics[label] = diff * factor / seconds
            if not diff and key != "cpu_ns":
                failures.append(key)
    throttle = change(a, b, "throttled_periods")
    metrics["throttled_periods"] = throttle
    logical = 0
    for s in streams(case):
        zero(final, stream_faults(s))
        if not browser:
            zero(reader, (s + "_block_queue_drops", s + "_item_queue_drops"))
        start, end = (stream_snapshot(point, s) for point in (a, b))
        count = change(start, end, "items")
        if count is not None and seconds:
            logical += count * width(case, s)
            hz = count / seconds
            metrics[s + "_items_s"] = hz
            metrics[s + "_items"] = count
            if abs(hz - rate(case, s)) > rate(case, s) * 0.01:
                failures.append(s + " rate")
        totals[s] = {}
        consumed = (raw.get("final_decoded") or {}).get(s) or {}
        for unit in ("items", "frames"):
            key = f"{s}_{unit}"
            values = delivery_totals(final, reader, consumed, s, unit)
            totals[s][unit] = values
            known = [
                values[k]
                for k in ("produced", "received", "decoded")
                if values[k] is not None
            ]
            if len(known) < 3:
                missing.append(key)
            if any(type(n) is not int or n <= 0 for n in known) or len(set(known)) > 1:
                failures.append(key)
            elif unit == "items" and known:
                expect(reader, s + "_decoded_bytes_received", known[0] * width(case, s))
                if valid_counter(end.get("items")) and end["items"] > known[0]:
                    failures.append(s + " count regression")
    if (
        valid_counter(a.get("decoded_bytes"))
        and valid_counter(b.get("decoded_bytes"))
        and all(s + "_items" in metrics for s in streams(case))
        and b["decoded_bytes"] - a["decoded_bytes"] != logical
    ):
        failures.append("window logical bytes")
    recovered = False
    cadence = pins = "UNVERIFIED"
    # Legacy simulations have no reader snapshots. Their fixture check
    # never confers a hardware delivery verdict.
    if not fixture_run:
        request_id = row.get("request_sha256")
        if not request_id:
            missing.append("request identity")
        elif not isinstance(request_id, str) or not SHA256_PATTERN.fullmatch(
            request_id
        ):
            failures.append("request identity")
        if not summary.get("test_id"):
            missing.append("job identity")
        check_reader(case, raw, expect, failures, missing)
        if simulated or case["board"] == "unassigned":
            missing.append("physical board")
        elif not board.get("hardware_serial"):
            missing.append("hardware serial")
        elif digest(board["hardware_serial"].encode()) != case["board"]:
            failures.append("wrong board")
        expect(summary, "resources_match", True)
        periods = (summary.get("resources") or {}).get("cpu_throttled_periods")
        if periods is None:
            missing.append("job throttling")
        elif not valid_counter(periods):
            failures.append("job throttling")
        expect(summary.get("resources") or {}, "cpus", case["cpus"])
        expect(row, "result", "PASS")
        request = raw.get("request", {})
        expect(request, "transport", case["transport"])
        expect(request, "warmup_seconds", case["warmup"])
        expect(request, "duration", case["duration"])
        if case["duration"] == 600:
            expect(request, "qualification_role", "endurance")
            check_temperatures(raw, failures, missing)
        if not browser:
            expect(controls.get("native", {}), "read_size", case["read_size"])
        expect(request.get("case", {}), "v3_settings_hex", case["settings_hex"])
        expect(summary, "outcome", "PASS")
        if not summary.get("rollback") or not case.get("recovery"):
            missing.append("Serial restoration")
        elif not restored(case, summary):
            failures.append("Serial restoration")
        else:
            recovered = (
                not simulated
                and board.get("hardware_serial") is not None
                and digest(board["hardware_serial"].encode()) == case["board"]
                and (not failures and not missing if browser else valid_stop(raw))
            )
        if not simulated:
            cadence, pins = physical_checks(
                case, raw, reference, row.get("request_sha256"), missing
            )
    if case["experiment"] == "static":
        from firmware.tools.release140_static import CELL, check_bank, measurements

        mode = case["cell"].get("bank")
        if case["cell"] != dict(CELL, bank=mode):
            failures.append("unmatched static cell")
        check_bank(mode, raw, failures, missing)
        if simulated and not failures and not missing:
            from firmware.tools.release140_static import check

            try:
                metrics["bank"] = check(mode, raw["bank"], True, case["duration"])
            except (KeyError, TypeError, ValueError, IndexError):
                failures.append("static simulation evidence")
        metrics["outputs"] = measurements(
            mode, None if simulated else reference, row.get("request_sha256"), run_id
        )
    verdict = "FAIL" if failures else "UNVERIFIED" if missing else "PASS"
    delivery = "UNVERIFIED" if fixture_run or (simulated and not failures) else verdict
    return {
        "delivery": delivery,
        "cadence": cadence,
        "pin_values": pins,
        "recovered": recovered,
        "fixture_check": verdict if fixture_run else None,
        "rankable": delivery == "PASS"
        and case["experiment"] != "webusb"
        and throttle == 0
        and summary.get("unthrottled") is True
        and (summary.get("resources") or {}).get("cpu_throttled_periods") == 0
        and case["stimulus"] != "synthetic"
        and (case["stimulus"] == "unstimulated" or cadence == pins == "PASS")
        and case["cell"]["source"] == "hardware",
        "metrics": metrics,
        "totals": totals,
        "failures": sorted(set(failures)),
        "missing": sorted(set(missing)),
    }


def save_grade(attempt, case, summary):
    result = grade(case, summary, summary.get("reference"))
    path = attempt / "grade.json"
    source = attempt / (
        "fixture.json" if "fixture_reason" in summary else "job/summary.json"
    )
    if load_json_object(source) != summary:
        raise ValueError("summary differs from retained evidence")
    record = dict(
        case_id=case["case_id"], evidence_sha256=sha256_file(source), **result
    )
    if path.exists():
        if load_json_object(path) != record:
            raise ValueError("retained grade or evidence changed")
    else:
        write_once(path, record)
    print(case["case_id"], result["delivery"], attempt.name)
    return result
