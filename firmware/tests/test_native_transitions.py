"""Offline native transitions with the SDK parser, reader and both transports."""

import json

import pytest
from thingdone_daq._generated import protocol_v3_constants as v3

from firmware.tests.rig_native_usb_benchmark import measure_transition
from firmware.tools.native_transitions import transition_cases, transition_cell
from firmware.tools.release140_cases import settings_for
from firmware.tools.release140_grade import grade_transition_leg
from firmware.tools.transition_peer import TransitionPeer


def request(transport):
    return {
        "transport": transport,
        "hardware_serial": "test",
        "build_id": "test",
        "in_transfers": 4,
        "transfer_bytes": 16384,
        "duration": 1,
        "warmup": 0,
    }


@pytest.mark.parametrize("transport", ["serial", "usb"])
def test_transitions(transport):
    peer = TransitionPeer()
    for i, case in enumerate(transition_cases()):
        raw = measure_transition(request(transport), case, peer=peer)
        assert not raw["errors"], raw.get("traceback", raw["legs"][-1]["errors"])
        print(transport, json.dumps(case), json.dumps(raw))
        assert [leg["run_id"] for leg in raw["legs"]] == [2 * i + 1, 2 * i + 2]
    assert peer.run_id == 80


@pytest.mark.parametrize("transport", ["serial", "usb"])
@pytest.mark.parametrize("accepted", [0, 1])
def test_arm_refusal_latches_without_committing_or_retrying(transport, accepted):
    class Refuse(TransitionPeer):
        inject = True

        def _handle_request(self, wire, *, busy):
            if (
                wire[v3.HEADER_KIND_OFFSET] == v3.CommandKind.START
                and self.inject
                and self.run_id == accepted
            ):
                self.set_arm_failure(True)
            return super()._handle_request(wire, busy=busy)

    peer = Refuse()
    case = {"transition": ["adc", "adc+gpio16"], "pass": 1}
    raw = measure_transition(request(transport), case, peer=peer)
    assert raw["errors"] and len(raw["legs"]) == accepted + 1
    leg = raw["legs"][-1]
    assert peer.run_id == accepted and leg["start_attempts"] == 1
    (start,) = [r for r in leg["responses"] if r["command"] == "START"]
    assert start["request_id"] and start["run_id"] == accepted
    assert start["error_code"] == v3.ErrorCode.INTERNAL_ERROR
    assert "status_error" in leg and leg["get_carrier"]["fault"] == 0
    peer.set_arm_failure(False)
    peer.inject = False
    recovered = measure_transition(request(transport), case, peer=peer)
    assert not recovered["errors"] and peer.run_id == accepted + 2


def test_source_configure_refusal():
    class Busy(TransitionPeer):
        def _handle_request(self, wire, *, busy):
            return super()._handle_request(
                wire,
                busy=busy or wire[v3.HEADER_KIND_OFFSET] == v3.CommandKind.CONFIGURE,
            )

    raw = measure_transition(request("serial"), transition_cases()[0], peer=Busy())
    (leg,) = raw["legs"]
    assert raw["errors"] and leg["role"] == "source" and not leg["start_attempts"]
    assert leg["responses"][0]["error_code"] == v3.ErrorCode.BUSY


@pytest.mark.parametrize(
    "fault,reason",
    [
        ("retry", "expected exactly one START"),
        ("stale", "invalid initial epoch"),
        ("repeat_id", "invalid or repeated request ID"),
    ],
)
def test_grade_rejects_contradictory_evidence(fault, reason):
    raw = measure_transition(
        request("serial"), transition_cases()[0], peer=TransitionPeer()
    )
    assert not raw["errors"]
    leg = raw["legs"][-1]
    if fault == "retry":
        leg["start_attempts"] += 1
    elif fault == "stale":
        leg["first_data"]["gpio"]["run_id"] -= 1
    else:
        leg["responses"][1]["request_id"] = leg["responses"][0]["request_id"]
    grade_transition_leg(
        leg["cell"],
        leg,
        True,
        {"native": {"read_size": 65536}, "vendor": request("serial")},
    )
    assert reason in leg["errors"]


@pytest.mark.parametrize(
    "change", [{"width": 16}, {"rate_profile": 6}, {"codecs": "compressed"}]
)
def test_reject_unsupported_adc_only(change):
    with pytest.raises(ValueError):
        settings_for(transition_cell("adc") | change)
