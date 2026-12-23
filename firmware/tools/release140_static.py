"""Static bank interlock, bounded walking sequence and register evidence."""

import itertools
import time
from dataclasses import asdict

from thingdone_daq import ADCBlock, GPIOBlock, ThingDAQ, soak
from thingdone_daq.outputs import validate_fixture

from firmware.tools.protocol_v3_qualification import valid_counter
from firmware.tools.release140_cases import settings_for as case_settings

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
        end = time.monotonic_ns()
        reply = asdict(status)
        reply["op"] = int(status.op)
        self.record["commands"].append(
            dict(
                name=name,
                issue_ns=start,
                ack_ns=end,
                ns=end - start,
                value=args[0] if args else 0,
                mask=(args[1] if len(args) > 1 else 255) if args else 0,
                **reply,
            )
        )
        return status

    def prepare(self, daq, request=None):
        if self.drive and request is not None:
            serial = daq.device_info.hardware_serial
            self.bank._bind_fixture(serial, request)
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
    if cell != dict(CELL, bank=cell["bank"]):
        raise ValueError("unmatched static cell")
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


def check_bank(mode, raw, failures, missing):
    """Check command replies separately from electrical observations."""
    request = (raw.get("request") or {}).get("bank")
    bank = raw.get("bank")
    if not isinstance(request, dict) or request.get("mode") is None:
        missing.append("bank request")
    elif request["mode"] != mode or mode not in ("control", "walk"):
        failures.append("bank mode")
    if (
        mode == "control"
        and isinstance(request, dict)
        and (
            request.get("binding") is not None or request.get("declaration") is not None
        )
    ):
        failures.append("unexpected output authorization")
    if not isinstance(bank, dict):
        missing.append("bank evidence")
        return
    drive = mode == "walk"
    count = bank.get("drive_requests")
    if count is None:
        missing.append("drive_requests")
    elif not valid_counter(count) or count != (10 if drive else 0):
        failures.append("drive_requests")
    commands = bank.get("commands")
    if not isinstance(commands, list):
        missing.append("bank commands")
        return
    names = (
        ["status", "enable", *(["write"] * 9), "status", "release", "status"]
        if drive
        else ["status"] * 3
    )
    if len(commands) < len(names):
        missing.append("bank commands")
    elif len(commands) > len(names):
        failures.append("bank sequence or release")
    # BankOp values. Only mutations advance the lease ticket.
    opcodes = {"status": 0, "enable": 1, "write": 2, "release": 3}
    ticket = None
    previous = 0
    for i, (cmd, name) in enumerate(zip(commands, names)):
        if not isinstance(cmd, dict):
            missing.append("bank readback")
            continue
        start, end = cmd.get("issue_ns"), cmd.get("ack_ns")
        if start is None or end is None:
            missing.append("bank timestamps")
        elif not (
            valid_counter(start)
            and valid_counter(end)
            and previous <= start < end
            and end - start == cmd.get("ns")
        ):
            failures.append("bank timestamps")
        else:
            previous = end
        current = cmd.get("ticket")
        if current is None:
            missing.append("bank ticket")
        elif (
            not valid_counter(current)
            or not 0 < current <= 0xFFFFFFFF
            or ticket is not None
            and current != ticket + (name != "status")
        ):
            failures.append("bank ticket")
        else:
            ticket = current
        expected = {
            "name": name,
            "value": (5 if i == 10 else 1 << (i - 2)) if name == "write" else 0,
            "mask": (15 if i == 10 else 255) if name in ("enable", "write") else 0,
            "op": opcodes[name],
            "direction": 255 if drive and 1 <= i <= 11 else 0,
            "fault": 0,
            "hold_on_stop": True,
        }
        if drive:
            expected["advertised"] = True
            if i:
                value = (0, 1, 2, 4, 8, 16, 32, 64, 128, 133)[min(i - 1, 9)]
                expected.update(requested=value, latch=value)
        if any(cmd.get(k) is None for k in (*expected, "ns", "requested", "latch")):
            missing.append("bank readback")
        elif (
            not valid_counter(cmd["ns"])
            or not cmd["ns"]
            or not valid_counter(cmd["requested"])
            or not valid_counter(cmd["latch"])
            or max(cmd["requested"], cmd["latch"]) > 255
            or type(cmd.get("advertised")) is not bool
            or any(
                type(cmd[k]) is not type(v) or cmd[k] != v for k, v in expected.items()
            )
        ):
            failures.append("bank sequence or release")


def check(mode, record, simulated, duration=0):
    drive = mode == "walk"
    commands = record["commands"]
    failures, missing = [], []
    check_bank(
        mode, {"request": {"bank": {"mode": mode}}, "bank": record}, failures, missing
    )
    if failures or missing:
        raise ValueError((failures, missing))
    latency = soak.BoundedLatency()
    trace = [[0, 255], *[[v, 255] for v in EXPECTED], [133, 0]] if drive else []
    for cmd in commands:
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


def measurements(mode, reference, request_id, run_id):
    """Only a separately supplied physical observation can qualify the pins."""
    result = {"levels": "UNVERIFIED", "high_impedance": "UNVERIFIED"}
    obs = reference.get("outputs") if isinstance(reference, dict) else None
    if (
        not isinstance(obs, dict)
        or not request_id
        or not run_id
        or obs.get("request_sha256") != request_id
        or type(obs.get("run_id")) is not int
        or obs["run_id"] != run_id
        or obs.get("observer") not in ("logic-analyzer", "scope", "protected-loopback")
        or obs.get("pins") != list(range(16, 24))
    ):
        return result
    levels = obs.get("levels")
    if mode == "walk" and levels is not None:
        # Initial, nine writes and a separate post-STOP measurement.
        result["levels"] = (
            "PASS"
            if levels == [0, *EXPECTED, 133] and all(type(x) is int for x in levels)
            else "FAIL"
        )
    high_z = obs.get("released_high_z")
    if high_z is not None:
        result["high_impedance"] = (
            "PASS"
            if isinstance(high_z, list)
            and len(high_z) == 8
            and all(x is True for x in high_z)
            else "FAIL"
        )
    return result


def simulate_case(case):
    """Keep Phase 02 synthetic counters separate from observed SDK totals."""
    from firmware.tools.release140_grade import fixture

    if case["experiment"] != "static":
        raise ValueError("expected a static case")
    summary = fixture(
        case, "synthetic rate counters and separate static SDK simulation"
    )
    raw = summary["evidence"][0]["raw"]
    raw["request"]["bank"] = {"mode": case["cell"]["bank"]}
    raw["bank"] = simulate(case["cell"], case["duration"], case["warmup"])
    return summary
