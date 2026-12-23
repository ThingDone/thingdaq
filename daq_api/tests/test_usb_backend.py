"""Offline checks for optional native loading and the packaged experiment contract."""

import json
import struct
from pathlib import Path
from unittest.mock import MagicMock, Mock, call, patch

import pytest
from test_discovery import FakePortMetadata
from thingdone_daq import MultipleDevicesFoundError, enumerate_candidates
from thingdone_daq import _usb_contract as contract
from thingdone_daq.usb_transport import (
    UsbAccessError,
    UsbBindingUnavailable,
    UsbBusyError,
    UsbDescriptorError,
    UsbLibraryUnavailable,
    UsbSessionError,
    discover_vendor_devices,
    open_vendor_session,
    usb_context,
)


def test_packaged_contract_matches_experiment():
    source = Path(__file__).resolve().parents[2] / "experiments/composite-usb.json"
    experiment = json.loads(source.read_text())
    usb = experiment["usb_descriptors"]
    assert (contract.VID, contract.PID, contract.CONFIGURATION) == (
        usb["vid"],
        usb["pid"],
        usb["configuration_value"],
    )
    assert contract.V131_COMPOSITE == (contract.VID, contract.PID) == (0x16C0, 0x04F2)
    assert contract.REVISION == usb["revision"]
    assert contract.LANDING_URL == usb["webusb"]["landing_url"]
    vendor = usb["interfaces"]["vendor_bulk"]
    assert (contract.INTERFACE, contract.ALTERNATE) == (
        vendor["number"],
        vendor["alternate"],
    )
    assert contract.CLASS_CODES == (
        vendor["class"],
        vendor["subclass"],
        vendor["protocol"],
    )
    assert {(item["address"], item["transfer"]) for item in vendor["endpoints"]} == {
        (contract.BULK_IN, "bulk"),
        (contract.BULK_OUT, "bulk"),
    }
    assert usb["max_packet_bytes"]["bulk"] == {
        "full_speed": contract.FULL_SPEED_PACKET,
        "high_speed": contract.HIGH_SPEED_PACKET,
    }
    assert experiment["vendor_session"] == {
        "version": contract.SESSION_VERSION,
        "host_keepalive_ms": contract.KEEPALIVE_MS,
        "lease_ms": contract.LEASE_MS,
    }


def test_missing_python_binding():
    with (
        patch(
            "thingdone_daq.usb_transport.import_module", side_effect=ModuleNotFoundError
        ),
        pytest.raises(UsbBindingUnavailable, match=r"thingdone-daq\[usb\]"),
        usb_context(),
    ):
        pytest.fail("unexpected context")


def test_missing_native_library():
    backend = MagicMock()
    backend.loadLibrary.side_effect = OSError("shared library missing")
    with (
        pytest.raises(UsbLibraryUnavailable, match="native libusb"),
        usb_context(backend),
    ):
        pytest.fail("unexpected context")
    backend.USBContext.assert_not_called()


def make_backend():
    module = MagicMock()
    module.USBError = type("USBError", (Exception,), {})
    for name in (
        "Access",
        "Busy",
        "NoDevice",
        "Pipe",
        "Timeout",
        "NotSupported",
        "Interrupted",
        "NotFound",
    ):
        setattr(module, "USBError" + name, type(name, (module.USBError,), {}))
    return module


@pytest.fixture
def backend():
    return make_backend()


@pytest.mark.parametrize(
    "native,mapped", [("Access", UsbAccessError), ("Busy", UsbBusyError)]
)
def test_context_maps_native_errors_and_releases_resources(backend, native, mapped):
    with pytest.raises(mapped), usb_context(backend):
        raise getattr(backend, "USBError" + native)()
    backend.USBContext.return_value.__exit__.assert_called_once()


def _endpoint(address, packet):
    ep = Mock()
    ep.getAddress.return_value = address
    ep.getAttributes.return_value = 2
    ep.getMaxPacketSize.return_value = packet
    return ep


def _device(serial="1234", path=(2, 6), speed=3, packet=512):
    """Model the usb1 descriptor iteration and distinct per-open handles."""
    device = MagicMock()
    device.getVendorID.return_value = contract.VID
    device.getProductID.return_value = contract.PID
    device.getPortNumberList.return_value = path
    device.getBusNumber.return_value = 1
    device.getDeviceSpeed.return_value = speed
    setting = MagicMock()
    setting.getNumber.return_value = 2
    setting.getAlternateSetting.return_value = 0
    setting.getClass.return_value = 0xFF
    setting.getSubClass.return_value = 0
    setting.getProtocol.return_value = 0
    setting.__iter__.return_value = [_endpoint(0x85, packet), _endpoint(5, packet)]
    config = MagicMock()
    config.getConfigurationValue.return_value = 1
    config.__iter__.return_value = [[setting]]
    device.iterConfigurations.return_value = [config]

    probe, handle = MagicMock(), MagicMock()
    for instance in (probe, handle):
        instance.getSerialNumber.return_value = serial
        instance.getConfiguration.return_value = 1
    device.open.side_effect = [probe, handle]
    handle.controlRead.side_effect = [_reply(0, 7), _reply(1, 8), _reply(2, 8)]
    return device, probe, handle, setting


def _reply(state, generation, version=1):
    previous = generation - 1 if state else generation
    return struct.pack("<BBHHH", version, state, generation, previous, 0)


def _scan(backend, *devices):
    context = backend.USBContext.return_value.__enter__.return_value
    context.getDeviceIterator.return_value = devices
    return {"backend": backend, "port_enumerator": list}


@pytest.mark.parametrize(
    "speed,packet,label", [(2, 64, "full"), (3, 512, "high"), (0, 64, None)]
)
def test_claim_and_open_only_vendor_interface(backend, speed, packet, label):
    device, probe, handle, _ = _device(speed=speed, packet=packet)
    foreign = Mock()
    settings = _scan(backend, foreign, device)
    with open_vendor_session(hardware_serial=1234, **settings) as session:
        assert session.generation == 8
        assert (session.device.packet_bytes, session.device.speed) == (packet, label)
        assert session.device.locator == "1-2.6"
        assert handle.controlRead.call_count == 2
    assert handle.controlRead.call_args_list == [
        call(0xC1, code, token, 2, 8, timeout=500)
        for code, token in [(0x30, 0), (0x31, 8), (0x33, 8)]
    ]
    foreign.open.assert_not_called()
    probe.claimInterface.assert_not_called()
    handle.claimInterface.assert_called_once_with(2)
    handle.claimInterface.return_value.__exit__.assert_called_once()
    for instance in (probe, handle):
        instance.setConfiguration.assert_not_called()
        instance.resetDevice.assert_not_called()
        instance.detachKernelDriver.assert_not_called()
        instance.setAutoDetachKernelDriver.assert_not_called()
        instance.close.assert_called_once()


def test_cdc_ports_paired_by_serial_without_claim(backend):
    device, probe, _, _ = _device()
    settings = _scan(backend, device)
    ports = [
        FakePortMetadata("COM4", contract.VID, contract.PID, "5678"),
        FakePortMetadata("COM8", contract.VID, contract.PID, "1234"),
        FakePortMetadata("COM9", contract.VID, 0x0483, "1234"),
    ]
    settings["port_enumerator"] = lambda: ports
    (info,) = discover_vendor_devices(**settings)
    assert [port.port for port in info.cdc_ports] == ["COM8"]
    assert [
        port.port for port in enumerate_candidates(port_enumerator=lambda: ports)
    ] == ["COM9"]
    probe.claimInterface.assert_not_called()
    probe.controlRead.assert_not_called()
    probe.close.assert_called_once()


def test_ambiguous_selection_never_claims(backend):
    a, a_probe, a_handle, _ = _device()
    b, b_probe, b_handle, _ = _device(path=(4,))
    with (
        pytest.raises(MultipleDevicesFoundError, match="Multiple USB matches"),
        open_vendor_session(hardware_serial="1234", **_scan(backend, a, b)),
    ):
        pytest.fail("ambiguous selection")
    for probe, handle in ((a_probe, a_handle), (b_probe, b_handle)):
        probe.close.assert_called_once()
        handle.claimInterface.assert_not_called()


def test_locator_selects_device_without_serial(backend):
    a, _, _, _ = _device(path=(5,))
    b, _, _, _ = _device(serial=None)
    with open_vendor_session(locator="1-2.6", **_scan(backend, a, b)) as session:
        assert session.device.hardware_serial is None
    a.open.assert_not_called()


@pytest.mark.parametrize(
    "invalid",
    [
        "class",
        "alternate",
        "extra_alt",
        "interface",
        "direction",
        "type",
        "packet",
        "speed",
        "configuration",
    ],
)
def test_reject_incompatible_descriptor_before_claim(backend, invalid):
    device, probe, handle, alt = _device()
    (config,) = device.iterConfigurations.return_value
    endpoints = alt.__iter__.return_value
    if invalid == "class":
        alt.getClass.return_value = 10
    elif invalid == "alternate":
        alt.getAlternateSetting.return_value = 1
    elif invalid == "extra_alt":
        config.__iter__.return_value = [[alt, alt]]
    elif invalid == "interface":
        alt.getNumber.return_value = 0
    elif invalid == "direction":
        endpoints[0].getAddress.return_value = 5
    elif invalid == "type":
        endpoints[1].getAttributes.return_value = 3
    elif invalid == "packet":
        endpoints[0].getMaxPacketSize.return_value = 64
    elif invalid == "speed":
        device.getDeviceSpeed.return_value = 2
    else:
        config.getConfigurationValue.return_value = 2
    with (
        pytest.raises(UsbDescriptorError),
        open_vendor_session(**_scan(backend, device)),
    ):
        pytest.fail("incompatible descriptors")
    probe.close.assert_called_once()
    handle.claimInterface.assert_not_called()


def test_only_unconfigured_device_is_configured(backend):
    device, probe, handle, _ = _device()
    probe.getConfiguration.return_value = 0
    handle.getConfiguration.side_effect = [0, 1]
    with open_vendor_session(**_scan(backend, device)):
        handle.setConfiguration.assert_called_once_with(1)
    probe.setConfiguration.assert_not_called()


def test_configuration_race_releases_claim_before_query(backend):
    device, _, handle, _ = _device()
    handle.getConfiguration.side_effect = [1, 2]
    with (
        pytest.raises(UsbDescriptorError, match="changed"),
        open_vendor_session(**_scan(backend, device)),
    ):
        pytest.fail("configuration race")
    handle.claimInterface.return_value.__exit__.assert_called_once()
    handle.controlRead.assert_not_called()


@pytest.mark.parametrize(
    "native,mapped", [("Access", UsbAccessError), ("Busy", UsbBusyError)]
)
def test_failed_claim_only_closes_acquired_handles(backend, native, mapped):
    device, probe, handle, _ = _device()
    handle.claimInterface.side_effect = getattr(backend, "USBError" + native)()
    with pytest.raises(mapped), open_vendor_session(**_scan(backend, device)):
        pytest.fail("claim failed")
    handle.claimInterface.return_value.__exit__.assert_not_called()
    handle.releaseInterface.assert_not_called()
    handle.controlRead.assert_not_called()
    probe.close.assert_called_once()
    handle.close.assert_called_once()


@pytest.mark.parametrize(
    "replies,error,match",
    [
        ([_reply(1, 7)], UsbBusyError, "open or closing"),
        ([_reply(2, 7)], UsbBusyError, "open or closing"),
        ([_reply(0, 0, 2)], UsbSessionError, "version"),
        ([b""], UsbSessionError, "Short QUERY"),
        ([_reply(0, 65535)], UsbSessionError, "exhausted"),
        ([_reply(0, 7), _reply(1, 9)], UsbSessionError, "requested generation"),
    ],
)
def test_handshake_failure_never_yields_or_closes_unowned_session(
    backend, replies, error, match
):
    device, _, handle, _ = _device()
    handle.controlRead.side_effect = replies
    with (
        pytest.raises(error, match=match),
        open_vendor_session(**_scan(backend, device)),
    ):
        pytest.fail("invalid session")
    assert handle.controlRead.call_count == len(replies)
    handle.close.assert_called_once()
    handle.claimInterface.return_value.__exit__.assert_called_once()


def test_conflicting_open_stall_and_ambiguous_open_timeout(backend):
    for exc, error, requests in [
        (backend.USBErrorPipe(), UsbBusyError, [0x30, 0x31]),
        (backend.USBErrorTimeout(), UsbSessionError, [0x30, 0x31, 0x30]),
    ]:
        device, _, handle, _ = _device()
        handle.controlRead.side_effect = [_reply(0, 0), exc, _reply(1, 1)]
        with pytest.raises(error), open_vendor_session(**_scan(backend, device)):
            pytest.fail("unconfirmed session")
        assert [args[0][1] for args in handle.controlRead.call_args_list] == requests
        handle.claimInterface.return_value.__exit__.assert_called_once()


def test_paired_cdc_discovery_and_status_during_vendor_session(backend):
    from test_version_negotiation import PhysicalV3Device, RecordingTransport
    from thingdone_daq import ThingDAQ, discover
    from thingdone_daq._generated.protocol_v3_constants import CommandKind, DeviceState

    device, _, handle, _ = _device(serial="123456")
    settings = _scan(backend, device)
    ports = [FakePortMetadata("COM8", contract.VID, contract.PID, "123456")]
    settings["port_enumerator"] = lambda: ports
    cdc_device = PhysicalV3Device()
    with open_vendor_session(**settings) as session:
        (found,) = discover(
            composite_cdc=True,
            port_enumerator=lambda: ports,
            transport_factory=lambda _: RecordingTransport(cdc_device),
        )
        assert (found.candidate,) == session.device.cdc_ports
        assert str(found.hardware_serial) == session.device.hardware_serial
        cdc = RecordingTransport(cdc_device)
        client = ThingDAQ.open(found, serial_transport_factory=lambda _: cdc)
        try:
            assert client.status().state == DeviceState.STOPPED
        finally:
            # The one-shot status API leaves the vendor run alone.
            client.close(stop=False)
        assert {r.header.kind for r in cdc.requests} <= {
            CommandKind.INFO,
            CommandKind.GET_CAPABILITIES,
            CommandKind.GET_SETTINGS,
            CommandKind.GET_STATUS,
        }
        assert handle.controlRead.call_count == 2


def test_missing_serial_and_topology_is_unselectable(backend):
    device, probe, _, _ = _device(serial=None, path=())
    with (
        pytest.raises(UsbDescriptorError, match="physical port"),
        open_vendor_session(**_scan(backend, device)),
    ):
        pytest.fail("no stable identity")
    probe.claimInterface.assert_not_called()


@pytest.mark.parametrize("serial", ["COM7", "4294967296"])
def test_non_chip_serial_rejected_before_claim(backend, serial):
    device, _, handle, _ = _device(serial=serial)
    with (
        pytest.raises(UsbDescriptorError, match="chip ID"),
        open_vendor_session(**_scan(backend, device)),
    ):
        pytest.fail("invalid chip serial")
    handle.claimInterface.assert_not_called()


def test_failed_close_still_releases_owned_claim(backend):
    device, _, handle, _ = _device()
    handle.controlRead.side_effect = [
        _reply(0, 3),
        _reply(1, 4),
        backend.USBErrorPipe(),
    ]
    with (
        pytest.raises(UsbSessionError, match="generation 4"),
        open_vendor_session(**_scan(backend, device)),
    ):
        pass
    handle.claimInterface.return_value.__exit__.assert_called_once()
    handle.close.assert_called_once()


def test_composite_cdc_rejects_acquisition_and_context_close_preserves_running_owner():
    from test_version_negotiation import PhysicalV3Device, RecordingTransport
    from thingdone_daq import DeviceCapabilityError, SerialPortCandidate, ThingDAQ

    device = PhysicalV3Device()
    peer = RecordingTransport(device)
    port = SerialPortCandidate("COM8", contract.VID, contract.PID, "123456")
    with ThingDAQ.open(RecordingTransport(device)) as owner:
        owner.configure()
        run_id = owner.start()
        with ThingDAQ.open(
            port, serial_transport_factory=lambda _: peer, session_policy="stop"
        ) as daq:
            assert daq.status().run_id == run_id
            before = len(peer.requests)
            for mutator in (
                daq.configure,
                daq.start,
                daq.stop,
                daq.reset_stats,
                daq.read_block,
            ):
                with pytest.raises(DeviceCapabilityError, match="read-only"):
                    mutator()
        assert len(peer.requests) == before
        assert owner.status().state.name == "RUNNING"


def test_usb_sdk_and_cli_select_vendor_without_serial_fallback(
    backend, capsys, monkeypatch
):
    from thingdone_daq import DeviceNotFoundError, ThingDAQ, discover
    from thingdone_daq.cli import CliExitCode, main

    device, _, _, _ = _device()
    _scan(backend, device)
    monkeypatch.setattr("thingdone_daq.discovery._default_port_enumerator", tuple)
    (found,) = discover(transport="usb", usb_backend=backend)
    assert (found.hardware_serial, found.locator) == ("1234", "1-2.6")
    _scan(backend)
    with (
        patch("thingdone_daq.client.discover_devices", side_effect=AssertionError),
        pytest.raises(DeviceNotFoundError),
    ):
        ThingDAQ.open(found, usb_backend=backend)
    with patch("thingdone_daq.usb_transport.import_module", return_value=backend):
        assert main(["list", "--transport", "usb", "--json"]) == CliExitCode.OK
        assert json.loads(capsys.readouterr().out)["candidate_count"] == 0
        assert main(["monitor", "--transport", "usb"]) == CliExitCode.NO_DEVICE
        assert main(["status", "--simulate", "--transport", "usb"]) != CliExitCode.OK


def test_composite_cdc_requires_v3_on_the_wire():
    from test_version_negotiation import RecordingTransport
    from thingdone_daq import SerialPortCandidate, ThingDAQ
    from thingdone_daq.reader import ProtocolVersionRejected

    peer = RecordingTransport()
    port = SerialPortCandidate("COM8", contract.VID, contract.PID)
    with pytest.raises(ProtocolVersionRejected):
        ThingDAQ.open(port, serial_transport_factory=lambda _: peer)
    assert [request.header.version for request in peer.requests] == [3]
    assert not peer.is_open


def test_fake_usb_diagnose_uses_only_ep0(monkeypatch, capsys):
    from thingdone_daq.cli import main
    from thingdone_daq.usb_simulator import SimulatedUsbBackend

    def forbidden(*args, **kwargs):
        pytest.fail("diagnostic accessed bulk endpoints or host hardware")

    backend = SimulatedUsbBackend()
    monkeypatch.setattr(
        "thingdone_daq.usb_simulator.SimulatedUsbBackend", lambda: backend
    )
    monkeypatch.setattr("thingdone_daq.usb_simulator._Handle.getTransfer", forbidden)
    monkeypatch.setattr("thingdone_daq.discovery._default_port_enumerator", forbidden)
    monkeypatch.setattr("thingdone_daq.usb_transport.import_module", forbidden)
    for generation in (1, 2):
        assert (
            main(["usb-diagnose", "--fake-libusb", "--usb-locator", "1-1", "--json"])
            == 0
        )
        report = json.loads(capsys.readouterr().out)
        assert report == {
            "command": "usb-diagnose",
            "evidence_kind": "simulation",
            "backend": "fake-libusb",
            "backend_available": True,
            "descriptor_compatible": True,
            "claimed_interface": 2,
            "hardware_serial": None,
            "speed": "high",
            "packet_bytes": 512,
            "locator": "1-1",
            "session_state_at_inspection": "open",
            "generation": generation,
            "interface_released": True,
        }
        assert not backend.claim.locked()


def test_usb_diagnose_reports_missing_binding(monkeypatch, capsys):
    from thingdone_daq.cli import main

    def missing(_):
        raise ModuleNotFoundError("usb1")

    monkeypatch.setattr("thingdone_daq.usb_transport.import_module", missing)
    assert main(["usb-diagnose", "--json"]) != 0
    error = json.loads(capsys.readouterr().err)
    assert error["backend"] == "libusb1"
    assert not error["backend_available"] and error["descriptor_compatible"] is None
    assert error["error"]["type"] == "UsbBindingUnavailable"
