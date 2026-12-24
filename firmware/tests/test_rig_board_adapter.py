"""Owned device selection survives tty/PID changes and never uses stale nodes."""

import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import rig_board_adapter as adapter


@pytest.fixture
def state(monkeypatch):
    state = {
        "seq": 1,
        "present": True,
        "flashing": False,
        "serial_port": "/dev/ttyACM0",
        "usb_device": "/dev/bus/usb/001/056",
        "usb_id": "16c0:04f2",
        "usb_serial": "20428100",
        "location": "1-15",
    }
    monkeypatch.setattr(adapter, "board", lambda: dict(state))
    monkeypatch.setenv("SERIAL_PORT", "/dev/ttyACM0")
    return state


def test_serial_paths_follow_personality_and_state(state):
    assert not adapter.candidates()
    assert adapter.candidates(composite_cdc=True)[0].port == "/dev/ttyACM0"
    state.update(seq=2, usb_id="16c0:0483", serial_port="/dev/board/ttyACM3")
    assert not adapter.candidates(composite_cdc=True)
    assert adapter.candidates()[0].port == "/dev/board/ttyACM3"
    state.update(seq=3, serial_port=None)
    assert adapter.candidates() == ()
    state.update(seq=4, flashing=True, usb_id="16c0:0478")
    assert adapter.candidates() == ()


@pytest.fixture
def transport(monkeypatch):
    import thingdone_daq

    transport = SimpleNamespace(
        usb=SimpleNamespace(CONFIGURATION=1, VID=0x16C0, PID=0x04F2),
        UsbDescriptorError=ValueError,
        _packet_size=lambda d: ("high", 512),
        VendorDevice=lambda *a: a,
    )
    monkeypatch.setattr(thingdone_daq, "usb_transport", transport, raising=False)
    return transport


@pytest.fixture
def devices():
    calls = []

    def device(address, serial="20428100"):
        handle = SimpleNamespace(
            getSerialNumber=lambda: serial,
            getConfiguration=lambda: 1,
            resetDevice=lambda: calls.append(("reset", address)),
            close=lambda: calls.append("close"),
        )

        def open_device():
            calls.append(address)
            return handle

        return SimpleNamespace(
            getVendorID=lambda: 0x16C0,
            getProductID=lambda: 0x04F2,
            getBusNumber=lambda: 1,
            getDeviceAddress=lambda: address,
            open=open_device,
        )

    return device, calls


def test_usb_selection_rejects_unowned_nodes_and_changed_serial(
    state, transport, devices
):
    device, calls = devices
    wrong = device(56)
    wrong.getProductID = lambda: 0x0483
    context = SimpleNamespace(
        getDeviceIterator=lambda: iter([device(55, "other"), wrong, device(56)])
    )
    found = list(adapter.matches(context, None, "20428100", None, None))
    assert len(found) == 1 and calls == [56, "close"]
    assert found[0][0][4][0].port == "/dev/ttyACM0"
    state.update(
        seq=2, usb_device="/dev/bus/usb/001/057", serial_port="/dev/board/ttyACM4"
    )
    assert list(adapter.matches(context, None, "20428100", None, None)) == []
    context.getDeviceIterator = lambda: iter([device(57)])
    assert (
        next(iter(adapter.matches(context, None, "20428100", None, None)))[0][4][0].port
        == "/dev/board/ttyACM4"
    )
    context.getDeviceIterator = lambda: iter([device(57, "wrong")])
    with pytest.raises(ValueError, match="serial changed"):
        list(adapter.matches(context, None, "20428100", None, None))
    assert calls[-1] == "close"


@pytest.fixture
def reset(state, monkeypatch):
    from thingdone_daq import usb_transport

    from firmware.tools import composite_usb_recovery as recovery

    nodes = []
    context = SimpleNamespace(getDeviceIterator=lambda: iter(nodes))
    monkeypatch.setitem(sys.modules, "usb1", SimpleNamespace())
    monkeypatch.setattr(recovery, "usb_context", lambda: nullcontext(context))
    monkeypatch.setattr(usb_transport, "_packet_size", lambda d: ("high", 512))
    with adapter.discovery_scope(state["usb_serial"]):
        (candidate,) = adapter.candidates(composite_cdc=True)
        yield nodes, lambda: recovery.reset_board(candidate)


@pytest.mark.parametrize("addresses", [(55, 56), (56, 55), (55,), (), (56, 56)])
def test_reset_selects_exactly_one_owned_node(reset, devices, addresses):
    device, calls = devices
    nodes, issue_reset = reset
    nodes.extend(map(device, addresses))
    if addresses.count(56) == 1:
        issue_reset()
        assert calls == [56, "close", 56, ("reset", 56), "close"]
    else:
        with pytest.raises(ValueError, match="reset target"):
            issue_reset()
        assert calls == [56, "close"] * addresses.count(56)


@pytest.mark.parametrize("fault", ["port", "pair", "serial", "configuration"])
def test_reset_rejects_change_since_info(state, reset, devices, fault):
    device, calls = devices
    nodes, issue_reset = reset
    node = device(56)
    nodes.append(node)
    if fault == "port":
        state.update(seq=2, serial_port="/dev/ttyACM1")
    elif fault == "pair":
        state.update(seq=2, usb_id="16c0:0483")
    elif fault == "serial":
        node.open().getSerialNumber = iter([state["usb_serial"], "123"]).__next__
    else:
        node.open().getConfiguration = iter([1, 0]).__next__
    with pytest.raises(ValueError, match="reset target"):
        issue_reset()
    assert ("reset", 56) not in calls


def test_scope_restores_sdk_hooks_even_after_failure(state, transport):
    from thingdone_daq import discovery

    old = discovery.enumerate_candidates
    transport._matches = object()
    old_matches = transport._matches
    with pytest.raises(RuntimeError), adapter.discovery_scope("20428100"):
        assert discovery.enumerate_candidates is adapter.candidates
        assert transport._matches is adapter.matches
        raise RuntimeError("worker failed")
    assert discovery.enumerate_candidates is old
    assert transport._matches is old_matches
    with (
        pytest.raises(ValueError, match="not this job"),
        adapter.discovery_scope("wrong"),
    ):
        pytest.fail("wrong board allowed")


def test_flash_validates_ownership_path_and_returns_new_board(state, monkeypatch):
    calls = []
    new = dict(state, seq=3, serial_port="/dev/board/ttyACM1", usb_id="16c0:0483")
    helper = SimpleNamespace(
        board=lambda: state,
        flash=lambda image, **kw: calls.append((image, kw)) or {"board": new},
    )
    monkeypatch.setitem(sys.modules, "rig_job", helper)
    assert adapter.flash_serial("20428100", Path("serial/firmware.ino.hex")) == new
    assert calls == [("serial/firmware.ino.hex", {"timeout": 150})]
    for image in ("/storage/serial.hex", "../serial.hex", "serial.bin"):
        with pytest.raises(ValueError):
            adapter.flash_serial("20428100", image)
    with pytest.raises(ValueError):
        adapter.flash_serial("other", "serial.hex")
    assert len(calls) == 1

    new.update(usb_id="16c0:04f2")
    with pytest.raises(ValueError, match="returned board"):
        adapter.flash_serial("20428100", "serial.hex")
    new.update(usb_id="16c0:0483")

    def timeout(*a, **k):
        calls.append("timeout")
        raise TimeoutError("unknown outcome")

    helper.flash = timeout
    with pytest.raises(TimeoutError):
        adapter.flash_serial("20428100", "serial.hex")
    assert calls.count("timeout") == 1


def test_transient_null_raw_node_is_not_a_candidate(state, transport):
    state.update(usb_device=None)
    context = SimpleNamespace(
        getDeviceIterator=lambda: pytest.fail("enumerated during node transition")
    )
    assert list(adapter.matches(context, None, "20428100", None, None)) == []


def test_seq_change_during_descriptor_read_discards_stale_device(state, transport):
    handle = SimpleNamespace(
        getSerialNumber=lambda: "20428100",
        getConfiguration=lambda: 1,
        close=lambda: None,
    )
    device = SimpleNamespace(
        getVendorID=lambda: 0x16C0,
        getProductID=lambda: 0x04F2,
        getBusNumber=lambda: 1,
        getDeviceAddress=lambda: 56,
        open=lambda: handle,
    )
    context = SimpleNamespace(getDeviceIterator=lambda: iter([device]))

    def changed(_):
        state.update(seq=2, serial_port="/dev/board/ttyACM1")
        return "high", 512

    transport._packet_size = changed
    assert list(adapter.matches(context, None, "20428100", None, None)) == []
