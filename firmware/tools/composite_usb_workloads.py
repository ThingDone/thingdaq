"""Phase 06 workload selection, source verification and physical prerequisites."""

import struct
from dataclasses import replace
from functools import lru_cache

from thingdone_daq._generated import protocol_v3_constants as v3
from thingdone_daq.models_v3 import V3Settings
from thingdone_daq.simulator_v3 import SimulatedV3Device
from thingdone_daq.usb_transport import discover_vendor_devices

from firmware.tools import experiment_evidence as evidence

CAPACITY = "unpaced-xorshift32-v1"
RECOVERY = ("read-pause", "lease-expiry", "reset-reconnect")
PIN_WORKLOADS = ("disconnected", "static", "high-transition")


def workload_cells(cells):
    result = {}
    for cell, case in cells.items():
        settings = V3Settings.from_bytes(bytes.fromhex(case["v3_settings_hex"]))
        names = list(PIN_WORKLOADS)
        if (
            settings.gpio_width_bits == 16
            and case["streams"] == "digital-only"
            and case["gpio_policy"] == "RAW"
            and case["condition"].startswith("native")
        ):
            names.extend(("capacity", "read-pause"))
            if case["condition"] == "native-vendor":
                names.extend(RECOVERY[1:])
        for name in names:
            for speed in (12, 480):
                ident = f"{cell}@{name}@{speed}"
                result[ident] = {
                    **case,
                    "base_cell": cell,
                    "workload": name,
                    "required_mbps": speed,
                    "v3_settings_hex": (
                        settings
                        if name in PIN_WORKLOADS
                        else replace(settings, source=v3.Source.SYNTHETIC)
                    )
                    .to_bytes()
                    .hex(),
                    "physical_coverage": "UNVERIFIED",
                    "coverage_reason": f"requires a {name} observation at negotiated {speed} Mb/s",
                }
    return result


def vendor_speed(serial):
    devices = [d for d in discover_vendor_devices() if d.hardware_serial == serial]
    if len(devices) > 1:
        raise ValueError("ambiguous vendor serial")
    return {"full": 12, "high": 480}.get(devices[0].speed) if devices else None


def window_build(path, profile, *, capacity, simulate=False, buffer_profile=None):
    manifest = evidence.load_json_object(path)
    usb = manifest["usb_profile"]
    if usb["name"] != profile or usb.get("capacity_source") != (
        CAPACITY if capacity else None
    ):
        raise ValueError(
            "workload requires the matching acquisition or capacity diagnostic build"
        )
    if usb.get("buffer_profile") != buffer_profile:
        raise ValueError("buffer profile differs from the identified build")
    if not simulate and not manifest["source"]["firmware_inputs_clean"]:
        raise ValueError("physical runs require committed firmware inputs")
    image = next(a for a in manifest["artifacts"] if a["path"] == "firmware.ino.hex")
    return {
        "manifest_sha256": evidence.sha256_file(path),
        "firmware_sha256": image["sha256"],
        "source_revision": manifest["source"]["git_commit"],
        "build_id": manifest["source"]["build_id"],
        **({"capacity_source": CAPACITY} if capacity else {}),
    }


def capacity_build(path, profile, *, simulate=False):
    return window_build(path, profile, capacity=True, simulate=simulate)


def pin_precondition(req):
    if req.get("manifest_lacks_rate"):
        return "requested rate absent from identified build manifest"
    if req["simulate"]:
        if req["case"].get("workload") in PIN_WORKLOADS and "sweep" not in req["case"]:
            return "pin stimulus requires a rig-declared physical input"
        return None
    context = req["context"]
    name = req["case"].get("workload")
    if name in ("capacity", *RECOVERY):
        return None
    if not name:
        name = context.get("input_condition")
    pins = [f"D{i}" for i in range(6, 14)]
    if req["case"]["gpio_width_bits"] == 16:
        pins.extend(f"D{i}" for i in range(16, 24))
    if req["case"]["streams"] == "combined":
        pins.extend(("A0", "A1"))
    mapping = context.get("input_map")
    if (
        name not in PIN_WORKLOADS
        or context.get("input_condition") != name
        or context.get("hardware_serial") != req["hardware_serial"]
        or not context.get("stimulus_id")
        or not context.get("stimulus_configuration")
        or not isinstance(mapping, dict)
        or any(not mapping.get(pin) for pin in pins)
    ):
        return "matching rig-declared input condition, board and safe pin mapping unavailable"
    if name == "high-transition":
        ref = req.get("reference") or {}
        if not ref.get("gpio_measured_hz") or not ref.get("gpio_transition_hz"):
            if "sweep" in req["case"]:
                return None
            return "independent GPIO sample and transition reference unavailable"
        rate = ref["gpio_transition_hz"]
        if type(rate) not in (float, int) or not 0 < rate <= ref["gpio_measured_hz"]:
            raise ValueError("invalid independent GPIO transition rate")
    return None


@lru_cache(maxsize=1)
def prbs_words():
    # Same 32-bit recurrence as synthetic_source.cpp. Cache one bounded stream.
    state = 0x6D2B79F5
    words = bytearray()
    for _ in range(256 + v3.MAX_LOGICAL_PAYLOAD_BYTES // 4):
        state ^= (state << 13) & 0xFFFFFFFF
        state ^= state >> 17
        state ^= (state << 5) & 0xFFFFFFFF
        words.extend(struct.pack("<I", state))
    return bytes(words)


def capacity_body(sequence, length):
    offset = 4 * (sequence & 255)
    return prbs_words()[offset : offset + length - 8]


class CapacityDevice(SimulatedV3Device):
    def _gpio_payload(self, first, count, sequence):
        length = count * ((self.settings.gpio_width_bits + 7) // 8)
        return struct.pack("<II", sequence, 0) + capacity_body(sequence, length)


def check_capacity_block(block, simulated):
    sequence, cycles = struct.unpack_from("<II", block.payload)
    if (
        block.source != v3.Source.SYNTHETIC
        or sequence != block.sequence
        or block.payload[8:] != capacity_body(sequence, len(block.payload))
        or (not simulated and cycles == 0)
    ):
        raise ValueError(
            "capacity frame source, sequence tag, generator cycles or PRBS mismatch"
        )
    return cycles
