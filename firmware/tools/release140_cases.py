"""Bind release cases to generated settings and native job identities."""

import json
import math
import os
import re
import tempfile
from itertools import accumulate, cycle, groupby, islice, pairwise

from thingdone_daq.models_v3 import V3Rate

from firmware.tests.rig_native_usb_benchmark import case_settings
from firmware.tools.composite_usb_rate_sweep import reference_patterns
from firmware.tools.experiment_evidence import canonical_json_text
from firmware.tools.release140_gpio8 import signals
from firmware.tools.release140_replay import FULL, PATTERNS
from firmware.tools.run_input_isolation import digest

DEFAULT_CELL = {
    "source": "hardware",
    "width": 8,
    "streams": "gpio",
    "codecs": "raw",
    "gpio_rate_hz": 8000000,
    "rate_profile": 6,
}


def measured_paths(worker):
    """Git pathspecs for the production inputs and native worker bundle."""
    return [
        "firmware/src",
        "firmware/firmware.ino",
        "firmware/tools",
        "daq_api",
        "webusb",
        "protocol",
        "experiments",
        # Deleted workers outside the trees above disappear from bundle_files.
        ":(glob)firmware/tests/rig_*.py",
        ":(glob)firmware/soak/*.py",
        *worker,
    ]


def fingerprint(obj):
    return digest(canonical_json_text(obj).encode())


def fsync_directory(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_once(path, obj):
    """Publish complete JSON without replacing a previously sealed record."""
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}."
    ) as handle:
        handle.write(canonical_json_text(obj))
        handle.flush()
        os.fsync(handle.fileno())
        os.link(handle.name, path)
    fsync_directory(path.parent)


def restored(case, summary):
    rollback = summary.get("rollback") or []
    if len(rollback) != 1:
        return False
    row = rollback[0]
    board = row.get("board", {})
    return (
        row.get("result") == "PASS"
        and board.get("present") is True
        and not board.get("flashing")
        and bool(row.get("cdc_port"))
        and digest(board.get("usb_serial", "").encode()) == case["board"]
        and row.get("build_id") == case["recovery"]["build_id"]
        and row.get("hex_sha256") == case["recovery"]["hex_sha256"]
    )


def settings_for(cell):
    if (
        set(cell) - {"adc_policy", "bank"} != set(DEFAULT_CELL)
        or cell["source"] not in ("hardware", "synthetic")
        or cell["streams"] not in ("combined", "gpio", "adc")
        or (
            cell["streams"] == "adc"
            and (
                cell["width"] != 8
                or cell["codecs"] != "raw"
                or cell["rate_profile"] != 4
            )
        )
        or cell["width"] not in (4, 8, 16)
        or (
            cell["width"] == 4
            and (cell["streams"] != "gpio" or cell["codecs"] != "raw" or "bank" in cell)
        )
        or cell["codecs"] not in ("raw", "compressed")
        or type(cell["rate_profile"]) is not int
        or isinstance(cell.get("adc_policy"), bool)
    ):
        raise ValueError("unknown native case")
    settings = case_settings(cell)
    if (
        V3Rate.for_profile(settings.rate_profile).gpio_sample_rate_hz
        != cell["gpio_rate_hz"]
    ):
        raise ValueError("rate/page mismatch")
    if cell["streams"] == "gpio" and settings.adc_policy:
        raise ValueError("inactive ADC policy must be RAW")
    return settings


def compressed_policy(case, stream):
    cell = case["cell"]
    if stream == "adc" and "adc_policy" in cell:
        return bool(cell["adc_policy"])
    return cell["codecs"] == "compressed"


def _run_lengths(words, limit=None):
    return [sum(1 for _ in run) for _, run in islice(groupby(words), limit)]


# Repeat complete runs from the sample-zero replay oracles. The sparse
# generator ends in a partial run, so take only its first pulse and gap.
STIMULUS_RUNS = {
    "long": _run_lengths(PATTERNS["long"], 1),
    "tie": _run_lengths(PATTERNS["triples"], 1),
    "sparse": _run_lengths(
        next(data for name, data in signals() if name == "sparse"), 2
    ),
}


def _dense_gpio8(words):
    """RLE_AUTO must select RAW at every reachable full-frame boundary."""
    # Count changes once, including across the period wrap. Frame starts
    # modulo the period visit exactly the multiples of gcd(period, FULL).
    samples = islice(cycle(words), len(words) + FULL)
    changes = list(accumulate((a != b for a, b in pairwise(samples)), initial=0))
    # A frame starts a new run. RLE wins only on strict savings.
    return all(
        3 * (1 + changes[start + FULL - 1] - changes[start]) >= FULL
        for start in range(0, len(words), math.gcd(len(words), FULL))
    )


def stimulus_patterns(stimulus, reference, cell, request_id):
    """Bind the independent period to the release slot's physical workload."""
    if stimulus.startswith("burst-"):
        raise ValueError(f"{stimulus} missing streaming reference")
    patterns = reference_patterns(reference, cell, request_id)
    words = patterns.get("gpio")
    if not words:
        raise ValueError(f"missing {stimulus} stimulus words")
    width = cell["gpio_width_bits"]
    if stimulus == "constant":
        valid = len(words) == 1
    elif stimulus == "walking":
        walk = words[:width]
        valid = set(walk) == {1 << bit for bit in range(width)} and (
            words == walk * (len(words) // width)
        )
    elif stimulus in STIMULUS_RUNS:
        runs = _run_lengths(words)
        shape = STIMULUS_RUNS[stimulus]
        valid = words[0] != words[-1] and runs == shape * (len(runs) // len(shape))
    elif stimulus == "counter":
        modulus = 1 << width
        # Join a hold split at sample zero by rotating only the validation copy.
        if words[0] == words[-1]:
            boundary = _run_lengths(words, 1)[0]
            if boundary < len(words):
                words = words[boundary:] + words[:boundary]
        lengths = _run_lengths(words)
        hold = lengths[0]
        # Whole cycles guarantee the modulo increment across the aligned wrap.
        valid = (
            len(set(lengths)) == 1
            and len(lengths) % modulus == 0
            and all(
                value == (words[0] + i) % modulus
                for i, value in enumerate(words[::hold])
            )
        )
    elif stimulus in ("alternating", "dense"):
        toggled = 0
        for word in words:
            toggled |= word ^ words[0]
        valid = toggled == (1 << width) - 1
        if stimulus == "alternating":
            valid = valid and words == words[:2] * (len(words) // 2)
        if stimulus == "dense":
            valid = valid and width == 8 and _dense_gpio8(words)
    else:
        raise ValueError(f"unknown stimulus {stimulus}")
    if not valid:
        raise ValueError(f"invalid {stimulus} stimulus for GPIO{width}")
    return patterns


def check_request(case, row, summary):
    """Check a retained native request and journal receipt without admitting a job."""
    request = summary.get("native_request")
    saved = summary.get("submission")
    if not all(isinstance(record, dict) for record in (request, saved)):
        raise ValueError("incomplete submission")
    encoded = (json.dumps(request, sort_keys=True) + "\n").encode()
    bound = request.get("submission") or {}
    if not isinstance(bound, dict):
        raise TypeError("invalid submission identity")
    tag = bound.get("agent_name")
    stamp = bound.get("created_at")
    if (
        digest(encoded) != row["request_sha256"]
        or not isinstance(tag, str)
        or not re.fullmatch(r"teensy_daq-[0-9a-f]{32}", tag)
        or row.get("submission_tag") != tag
        or saved.get("agent_name") != tag
        or type(stamp) not in (int, float)
        or not 0 < stamp < math.inf
        or saved.get("created_at") != stamp
        or type(saved.get("created_at")) is not type(stamp)
    ):
        raise ValueError("unbound submission")
    expected = {
        key: case[key]
        for key in (
            "duration",
            "warmup",
            "repetition",
            "cpus",
            "transport",
            "in_transfers",
            "transfer_bytes",
        )
    }
    expected.update(
        cases=case.get("job_cells", [case["cell"]]),
        build_id=case["build"]["build_id"],
        firmware_sha256=case["build"]["hex_sha256"],
        manifest_sha256=case["build"]["manifest_sha256"],
        serial_build_id=case["recovery"]["build_id"],
        serial_hex_sha256=case["recovery"]["hex_sha256"],
    )
    if "job_cells" in case and case["job_cells"][case["window"]] != case["cell"]:
        raise ValueError("wrong window")
    actual = {k: request.get(k) for k in expected}
    if (
        canonical_json_text(actual) != canonical_json_text(expected)
        or digest(request.get("hardware_serial", "").encode()) != case["board"]
    ):
        raise ValueError("unrelated native request")
