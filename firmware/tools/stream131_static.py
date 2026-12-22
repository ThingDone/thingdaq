"""Static bank interlock, bounded walking sequence and register evidence."""

import itertools
import math
import time
from dataclasses import asdict

from thingdone_daq import ADCBlock, GPIOBlock, ThingDAQ, soak
from thingdone_daq._generated.protocol_v3_constants import BankOp

from firmware.tests.rig_native_usb_benchmark import case_settings

CELL = {
    "source": "hardware",
    "width": 8,
    "streams": "combined",
    "codecs": "raw",
    "gpio_rate_hz": 4000000,
    "rate_profile": 0,
}
# Independent expected bytes, including the final masked low nibble.
EXPECTED = [1, 2, 4, 8, 16, 32, 64, 128, 133]


def validate_fixture(declaration, serial, binding, recovery, *, now=None):
    """Require an explicit, current declaration for the exact uploaded image."""
    now = time.time() if now is None else now
    d = declaration
    if (
        not isinstance(d, dict)
        or set(d)
        != {
            "serial",
            "id",
            "carrier",
            "pins",
            "modes",
            "loads",
            "other_drivers",
            "observer",
            "recovery_sha256",
            "expires_at",
        }
        or d["serial"] != serial
        or not serial.isdecimal()
        or int(serial) <= 0
        or type(d["id"]) is not int
        or not 0 < d["id"] <= 0xFFFFFFFF
        or binding != [int(serial), d["id"]]
        or any(type(n) is not int for n in binding)
        or d["carrier"] != "bare"
        or d["pins"] != list(range(16, 24))
        or any(type(n) is not int for n in d["pins"])
        or d["modes"] != ["static"]
        or d["loads"] not in ("isolated", "protected")
        or d["other_drivers"] is not False
        or d["observer"] not in ("logic-analyzer", "scope", "protected-loopback")
        or not recovery
        or d["recovery_sha256"] != recovery
        or type(d["expires_at"]) not in (int, float)
        or not math.isfinite(d["expires_at"])
        or d["expires_at"] <= now + 900
    ):
        raise ValueError("missing, expired or conflicting D16-D23 assignment")
    return d["id"]


def authorization(owner, manifest):
    d = owner.get("static_bank")
    validate_fixture(
        d,
        owner["hardware_serial"],
        manifest["usb_profile"].get("static_bank"),
        owner["original_serial"]["hex_sha256"],
    )
    if d["expires_at"] > owner["expires_at"] or manifest["target"]["carrier"] != "bare":
        raise ValueError("fixture exceeds assignment or incompatible carrier")
    return d


class Walk:
    """Run the same operations inside a simulated or owned vendor window."""

    def __init__(self, daq, mode, record):
        if mode not in ("control", "walk"):
            raise ValueError("unknown bank operation")
        self.bank = daq.outputs
        self.record = record
        self.drive = mode == "walk"
        self.index = 0
        record.update(drive_requests=0, commands=[])

    def command(self, name, *args):
        if name in ("enable", "write"):
            self.record["drive_requests"] += 1
        start = time.monotonic_ns()
        status = getattr(self.bank, name)(*args)
        self.record["commands"].append(
            dict(name=name, ns=time.monotonic_ns() - start, **asdict(status))
        )
        return status

    def prepare(self, daq, request=None):
        if self.drive and request is not None:
            serial = daq.device_info.hardware_serial
            fixture = validate_fixture(
                request.get("declaration"),
                serial,
                request["binding"],
                request["recovery"],
            )
            self.bank._bind_fixture(serial, fixture)
        status = self.command("status")
        if status.direction or status.fault or (self.drive and not status.advertised):
            raise ValueError("bank is not ready")
        if self.drive:
            self.command("enable", 0)

    def step(self):
        if self.drive and self.index < len(EXPECTED):
            if self.index < 8:
                self.command("write", 1 << self.index)
            else:
                self.command("write", 5, 15)
            self.index += 1

    def finish(self):
        self.command("status")
        if self.drive:
            self.command("release")
        self.command("status")


def simulate(cell, duration=0, warmup=0):
    record = {}
    with ThingDAQ.simulated(
        protocol_version=3,
        static_bank=True,
        experimental_rates=True,
        stream_interval=0.01,
    ) as daq:
        daq.get_capabilities(case_settings(cell).rate_profile)
        daq.configure(case_settings(cell))
        walk = Walk(daq, cell["bank"], record)
        walk.prepare(daq)
        daq.start()
        decoded = {"adc": 0, "gpio": 0}

        def consume():
            block = daq.read_block()
            if not isinstance(block, (ADCBlock, GPIOBlock)):
                raise TypeError("simulator gap or host loss")
            decoded["adc" if isinstance(block, ADCBlock) else "gpio"] += (
                block.item_count
            )

        deadline = time.monotonic() + warmup
        while time.monotonic() < deadline:
            consume()
        start = time.monotonic_ns()
        for i in range(10):
            consume()
            if i < len(EXPECTED):
                walk.step()
            while time.monotonic_ns() - start < duration * (i + 1) * 100_000_000:
                consume()
        record["elapsed_ns"] = time.monotonic_ns() - start
        daq.stop()
        walk.finish()
        status = daq.status()
        reader = daq.reader_counters
        record["streams"] = {
            s: {
                "produced": getattr(status, s + "_items_produced"),
                "received": getattr(reader, s + "_items_received"),
                "decoded": count,
                "dropped": getattr(status, s + "_items_dropped")
                + getattr(reader, s + "_item_queue_drops"),
            }
            for s, count in decoded.items()
        }
        record["drained"] = status.state.name == "STOPPED" and not (
            status.pending_frames
            or reader.queued_blocks
            or reader.queued_events
            or reader.pending_requests
            or daq.parser_counters.corruption_events
        )
        record["trace"] = [list(t) for t in daq.transport.device.latch_trace]
    return record


def check(mode, record, simulated, duration=0):
    drive = mode == "walk"
    commands = record["commands"]
    names = (
        ["status", "enable", *(["write"] * 9), "status", "release", "status"]
        if drive
        else ["status"] * 3
    )
    if (
        mode not in ("control", "walk")
        or type(record["drive_requests"]) is not int
        or record["drive_requests"] != (10 if drive else 0)
        or [x["name"] for x in commands] != names
    ):
        raise ValueError("incorrect drive request count or command order")
    latency = soak.BoundedLatency()
    expected = [0, *EXPECTED, 133] if drive else []
    trace = []
    ticket = commands[0]["ticket"]
    for i, cmd in enumerate(commands):
        # Loss of the vendor lease invalidates the ticket even when a new
        # session reads the same held latch. Only mutations advance it.
        if cmd["name"] != "status":
            ticket += 1
        active = drive and 1 <= i <= 11
        if (
            isinstance(cmd["op"], bool)
            or cmd["op"] != BankOp[cmd["name"].upper()]
            or type(cmd["ticket"]) is not int
            or not 0 < ticket <= 0xFFFFFFFF
            or cmd["ticket"] != ticket
            or any(
                type(cmd[k]) is not int
                for k in ("direction", "fault", "requested", "latch")
            )
            or cmd["direction"] != (255 if active else 0)
            or cmd["fault"]
            or cmd["hold_on_stop"] is not True
            or (drive and cmd["advertised"] is not True)
            or type(cmd["ns"]) is not int
            or cmd["ns"] <= 0
        ):
            raise ValueError("bank readback, policy or latency")
        if drive and i:
            value = expected[min(i - 1, 10)]
            if cmd["requested"] != value or cmd["latch"] != value:
                raise ValueError("bank latch mismatch")
            if cmd["name"] != "status":
                trace.append([value, cmd["direction"]])
        if cmd["name"] == "write":
            latency.add(cmd["ns"] / 1e9)
    if simulated:
        if (
            record["elapsed_ns"] < duration * 10**9
            or record["drained"] is not True
            or set(record["streams"]) != {"adc", "gpio"}
            or any(
                not (
                    all(
                        type(v[k]) is int
                        for k in ("produced", "received", "decoded", "dropped")
                    )
                    and v["produced"] == v["received"] == v["decoded"] > 0
                    and v["dropped"] == 0
                )
                for v in record["streams"].values()
            )
        ):
            raise ValueError("simulator window, drain or loss")
        observed = record["trace"]
        if [entry[1:] for entry in observed] != trace or any(
            a[0] >= b[0] for a, b in itertools.pairwise(observed)
        ):
            raise ValueError("latch trace mismatch")
    return {
        "mode": mode,
        "drive_requests": record["drive_requests"],
        "write_latency": latency.summary(),
        "final_latch": commands[-1]["latch"],
        "direction": commands[-1]["direction"],
        "electrical": "UNVERIFIED",
        **(
            {k: record[k] for k in ("elapsed_ns", "streams", "drained")}
            if simulated
            else {}
        ),
    }
