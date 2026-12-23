"""Bind release cases to generated settings and native job identities."""

import json
import math
import re

from thingdone_daq.models_v3 import V3Rate

from firmware.tests.rig_native_usb_benchmark import case_settings
from firmware.tools.experiment_evidence import canonical_json_text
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


def write_once(path, obj):
    with path.open("x", encoding="utf-8") as handle:
        handle.write(canonical_json_text(obj))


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
