"""Bounded, board-selected faults before a fresh native qualification window."""

import multiprocessing
import os
import time
from contextlib import closing
from dataclasses import asdict
from threading import Event

from thingdone_daq import GPIOBlock, ThingDAQ, usb_transport
from thingdone_daq import _usb_contract as usb
from thingdone_daq.identity import ExpectedDeviceIdentity
from thingdone_daq.models import HostQueueLoss, StreamGap
from thingdone_daq.models_v3 import V3Settings
from thingdone_daq.simulator_v3 import SimulatedV3Device
from thingdone_daq.synthetic import validate_synthetic_block
from thingdone_daq.transport import SerialTransport
from thingdone_daq.usb_bulk import UsbBulkTransport
from thingdone_daq.usb_transport import usb_context

from firmware.tests.rig_composite_preflight import wait_for_board
from firmware.tools.composite_usb_transport import (
    BATCHED,
    SimulatedBulkTransport,
    host_transport,
)


class ReadPause:
    """Gate the SDK reader. USB completion buffers can fill while reads are held."""

    def __init__(self, link):
        self.link = link
        self.hold = False
        self.entered = Event()
        self.release = Event()

    @property
    def is_open(self):
        return self.link.is_open

    def write(self, data):
        return self.link.write(data)

    def read(self, size):
        if self.hold:
            self.entered.set()
            if not self.release.wait(3):
                raise TimeoutError("host-read pause exceeded deadline")
        return self.link.read(size)

    def flush(self):
        self.link.flush()

    def close(self):
        self.release.set()
        self.link.close()


def pressure(req, settings, record):
    simulated = req["simulate"]
    vendor = req["transport"] == "usb"
    serial = req["hardware_serial"]
    expected = None
    if simulated:
        link = SimulatedBulkTransport(
            SimulatedV3Device(), policy=BATCHED, queue_capacity=65536
        )
        host = host_transport(link, fake_libusb=vendor)
    else:
        expected = ExpectedDeviceIdentity(
            hardware_serial=int(serial), build_id=req["build"]["build_id"]
        )
        board = wait_for_board(serial, expected.build_id, vendor, time.monotonic() + 5)
        host = (
            UsbBulkTransport(hardware_serial=serial)
            if vendor
            else SerialTransport(board.port)
        )
    gate = ReadPause(host)
    with ThingDAQ.open(gate, expected_identity=expected, max_buffered_blocks=1) as daq:
        if (
            daq.device_info.hardware_serial != serial
            or daq.device_info.simulated != simulated
        ):
            raise ValueError("pressure target identity mismatch")
        daq.configure(settings)
        run = daq.start()
        gate.hold = True
        try:
            if not gate.entered.wait(1):
                raise TimeoutError("reader did not reach the pause")
            start = time.monotonic()
            if simulated:
                link.grant_burst(8)
            time.sleep(0.05 if simulated else 0.65)
            record["read_pause_seconds"] = time.monotonic() - start
        finally:
            gate.hold = False
            gate.release.set()
        # Continue to hold the application until its one-block queue has evicted.
        deadline = time.monotonic() + 2
        while not daq.reader_counters.gpio_block_queue_drops:
            if time.monotonic() >= deadline:
                raise TimeoutError("queue pressure was not observed")
            time.sleep(0.001)
        seen_loss = delivered = 0
        while not delivered:
            if time.monotonic() >= deadline:
                raise TimeoutError("no clean GPIO data after pressure")
            item = daq.read_block(timeout=0.5)
            if item.run_id != run:
                raise ValueError("stale data after read pause")
            if isinstance(item, GPIOBlock):
                validate_synthetic_block(item)
                delivered += item.item_count
            elif isinstance(item, HostQueueLoss):
                seen_loss += item.dropped_items
            elif not isinstance(item, StreamGap):
                raise TypeError("unexpected event after read pause")
        daq.stop()
        status = daq.status()
        reader = daq.reader_counters
        record.update(
            run_id=run,
            status=asdict(status),
            reader=asdict(reader),
            delivered_items=delivered,
            consumed_loss_report_items=seen_loss,
        )
        # RAW synthetic GPIO uses complete equal-sized frames, including at STOP.
        frame_items = item.item_count
        boundary = (
            reader.gpio_boundary_blocks_discarded + reader.gpio_stale_blocks_discarded
        ) * frame_items
        if (
            status.state.name != "STOPPED"
            or status.run_id != run
            or status.pending_frames
            or daq.parser_counters.corruption_events
            or reader.loss_report_queue_drops
            or not 0 < seen_loss <= reader.gpio_item_queue_drops
            or status.gpio_items_produced
            != reader.gpio_items_received + status.gpio_items_dropped
            or status.gpio_frames_produced
            != reader.gpio_frames_received + status.gpio_frames_dropped
            or reader.gpio_items_received
            != delivered + reader.gpio_item_queue_drops + boundary
        ):
            raise ValueError("read-pause drain or sample-loss conservation failed")
        daq.configure(settings)
        restart = daq.start()
        if simulated:
            link.grant_burst(1)
        item = daq.read_block()
        if (
            not isinstance(item, GPIOBlock)
            or item.run_id != restart
            or restart != run + 1
        ):
            raise ValueError("fresh START did not recover GPIO on the next run")
        validate_synthetic_block(item)
        daq.stop()
        record["restart_status"] = asdict(daq.status())
        if record["restart_status"]["pending_frames"]:
            raise ValueError("restarted run did not drain")


def owner(pipe, serial, build_id, settings_hex):
    # Deliberately bypass destructor/CLOSE only inside this dedicated child.
    with ThingDAQ.open(
        transport="usb",
        hardware_serial=serial,
        expected_identity=ExpectedDeviceIdentity(
            hardware_serial=int(serial), build_id=build_id
        ),
    ) as daq:
        daq.configure(V3Settings.from_bytes(bytes.fromhex(settings_hex)))
        run = daq.start()
        item = daq.read_block()
        validate_synthetic_block(item)
        pipe.send((run, daq.transport.generation, item.item_count))
        if pipe.poll(10) and pipe.recv() == "exit":
            os._exit(42)


def reset_board(candidate):
    import usb1

    # Use the same selector as the vendor session, including the rig's owned
    # bus/address filter. Bind the handle to the CDC port checked by INFO.
    serial = candidate.serial_number
    if not serial or (candidate.vid, candidate.pid) != (usb.VID, usb.PID):
        raise ValueError("invalid Composite USB reset target")
    with usb_context() as context:
        matches = list(usb_transport._matches(context, usb1, serial, None, None))
        if len(matches) != 1:
            raise ValueError("missing, changed or ambiguous USB reset target")
        info, device = matches[0]
        if info.cdc_ports != (candidate,):
            raise ValueError("USB reset target differs from CDC INFO")
        with closing(device.open()) as handle:
            if (
                handle.getSerialNumber() != serial
                or handle.getConfiguration() != usb.CONFIGURATION
            ):
                raise ValueError("USB reset target changed after selection")
            try:
                handle.resetDevice()
            except usb1.USBErrorNotFound:
                # libusb requires rediscovery when reset restored a new handle.
                return
            except usb1.USBErrorNotSupported as error:
                raise NotImplementedError(
                    "selected worker cannot issue a USB reset"
                ) from error


def interrupt_owner(req, record):
    name = req["case"]["workload"]
    serial, build_id = req["hardware_serial"], req["build"]["build_id"]
    found = wait_for_board(serial, build_id, True, time.monotonic() + 5)
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    process = ctx.Process(
        target=owner, args=(child, serial, build_id, req["case"]["v3_settings_hex"])
    )
    process.start()
    child.close()
    try:
        if not parent.poll(8):
            raise TimeoutError("vendor owner did not start")
        run, generation, count = parent.recv()
        record.update(
            interrupted_run=run,
            interrupted_generation=generation,
            child_received_items=count,
        )
        expected = ExpectedDeviceIdentity(
            hardware_serial=int(serial), build_id=build_id
        )
        with ThingDAQ.open(
            found.candidate, transport="composite-cdc", expected_identity=expected
        ) as cdc:
            status = cdc.status()
            record["simultaneous_cdc_status"] = asdict(status)
            if status.state.name != "RUNNING" or status.run_id != run:
                raise ValueError("CDC did not observe the running vendor owner")
        if name == "reset-reconnect":
            reset_board(found.candidate)
        parent.send("exit")
        process.join(2)
        if process.exitcode != 42:
            raise ValueError("vendor owner did not exit at the requested boundary")
    finally:
        parent.close()
        if process.is_alive():
            process.terminate()
        process.join(2)
    if name == "lease-expiry":
        time.sleep(usb.LEASE_MS / 1000 + 0.25)
    found = wait_for_board(serial, build_id, True, time.monotonic() + 10)
    record["reconnected_port"] = found.port


def check_reopen(diag, record, workload):
    record["reopened_diagnostics"] = diag
    final = record["before_restart"]
    if diag["previous_generation"] != record["interrupted_generation"] or diag[
        "previous_reason"
    ] not in ((2,) if workload == "lease-expiry" else (3, 4)):
        raise ValueError(
            "firmware did not confirm the interrupted generation and cause"
        )
    if (
        not diag["run_valid"]
        or diag["run_id"] != record["interrupted_run"]
        or final["run_id"] != record["interrupted_run"]
        or not 0 < record["child_received_items"] <= diag["gpio_accepted"]
        or final["gpio_items_produced"]
        != diag["gpio_accepted"] + final["gpio_items_dropped"]
    ):
        raise ValueError(
            "interrupted run identity or GPIO sample-loss conservation failed"
        )
