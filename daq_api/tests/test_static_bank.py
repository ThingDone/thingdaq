"""Static ownership over the public reader and simulator."""

import pytest
from thingdone_daq import ThingDAQ
from thingdone_daq._generated import protocol_v3_constants as c
from thingdone_daq.client import CommandTimeoutError, DeviceCommandError, ThingDAQError
from thingdone_daq.models_v3 import V3Carrier
from thingdone_daq.reader import RequestTimeoutError
from thingdone_daq.simulator_v3 import SimulatedV3Device
from thingdone_daq.transport import InMemoryTransport


@pytest.mark.parametrize("bad", [-1, 256, True, None, 0.5, "1"])
def test_byte_validation(bad):
    with ThingDAQ.simulated(protocol_version=3, static_bank=True) as daq:
        for call in (
            lambda: daq.outputs.enable(bad),
            lambda: daq.outputs.write(bad),
            lambda: daq.outputs.write(1, bad),
            lambda: daq.outputs.write(1, 0),
        ):
            with pytest.raises(ValueError):
                call()
        assert not daq.transport.device.latch_trace


@pytest.mark.parametrize("adc", [False, True])
def test_live_writes_and_cleanup(adc):
    with ThingDAQ.simulated(protocol_version=3, static_bank=True) as daq:
        device = daq.transport.device
        daq.configure(adc=adc, gpio=True)
        bank = daq.outputs
        bank.enable(0xA0)
        with pytest.raises(DeviceCommandError):
            daq.configure(aux_bank_mode=c.AuxBankMode.INPUT)
        daq.start()
        assert bank.write(0x55, 15).latch == 0xA5
        assert bank.status().hold_on_stop
        daq.stop()
        assert bank.status().direction == 255
        assert bank.release().direction == bank.release().direction == 0
        daq.configure(aux_bank_mode=c.AuxBankMode.INPUT)
        with pytest.raises(DeviceCommandError):
            bank.enable()
        daq.start()
        with pytest.raises(ThingDAQError):
            bank.enable()
        daq.stop()
        daq.configure(adc=adc, gpio=True)
        bank.enable()
    assert device.latch_trace[-1][2] == 0


def test_denied():
    for peer in (
        SimulatedV3Device(),
        SimulatedV3Device(
            static_bank=True,
            carrier=V3Carrier(
                c.CarrierMode.AUTO,
                c.CarrierPath.DIRECT,
                c.CarrierProbe.NO_MATCH,
                c.CarrierFault.NONE,
            ),
        ),
        SimulatedV3Device(
            static_bank=True,
            carrier=V3Carrier(
                c.CarrierMode.AUTO,
                c.CarrierPath.BUFFERED,
                c.CarrierProbe.MATCH,
                c.CarrierFault.DIR,
            ),
        ),
    ):
        with ThingDAQ.open(InMemoryTransport(device=peer)) as daq:
            with pytest.raises(ThingDAQError):
                daq.outputs.enable()
            assert not peer.latch_trace


def test_lost_ack_closes_without_retry(monkeypatch):
    with ThingDAQ.simulated(protocol_version=3, static_bank=True) as daq:
        device = daq.transport.device
        daq.outputs.enable()
        request = daq.reader.request

        def lose(*args, **kwargs):
            reply = request(*args, **kwargs)
            raise RequestTimeoutError(
                c.FrameKind.STATIC_BANK_REQUEST, reply.request_id, 0.1
            )

        monkeypatch.setattr(daq.reader, "request", lose)
        with pytest.raises(CommandTimeoutError):
            daq.outputs.write(8)
        assert not daq.transport.is_open
        assert [entry[1:] for entry in device.latch_trace] == [
            (0, 255),
            (8, 255),
            (8, 0),
        ]


def test_repeated_owned_runs():
    with ThingDAQ.simulated(protocol_version=3, static_bank=True) as daq:
        daq.configure(adc=True, gpio=True)
        daq.outputs.enable()
        for i in range(3):
            daq.start()
            daq.outputs.write(1 << i)
            count = sum(daq.read_block().item_count for _ in range(4))
            daq.stop()
            status = daq.status()
            assert status.adc_items_produced + status.gpio_items_produced == count
            assert status.adc_items_dropped == status.gpio_items_dropped == 0
            assert daq.outputs.status().latch == 1 << i
        assert daq.outputs.release().direction == 0


def test_reset_clears_owned_direction_and_latch():
    with ThingDAQ.simulated(protocol_version=3, static_bank=True) as daq:
        daq.outputs.enable(0xA5)
        daq.transport.device.reboot()
        with pytest.raises(ThingDAQError):
            daq.outputs.status()
        assert not daq.transport.is_open
        with ThingDAQ.open(InMemoryTransport(device=daq.transport.device)) as fresh:
            status = fresh.outputs.status()
            assert status.direction == status.latch == 0
