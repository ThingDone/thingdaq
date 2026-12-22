import pytest
from thingdone_daq import ThingDAQ
from thingdone_daq._generated import protocol_v3_constants as c
from thingdone_daq.client import DeviceCommandError, ThingDAQError
from thingdone_daq.outputs import Program
from thingdone_daq.simulator_v3 import SimulatedV3Device
from thingdone_daq.transport import InMemoryTransport


@pytest.mark.parametrize("bad", [0, -1, True, 1.2, 2**32])
def test_builder(bad):
    p = Program().add(1, 42).add(2, 42)
    assert p.segments == ((3, 42),)
    with pytest.raises(ValueError):
        p.add(bad, 0)
    with pytest.raises(ValueError):
        p.add(2**32 - 2, 42)
    with pytest.raises(ValueError):
        p.add(1, 256)
    with pytest.raises(ValueError):
        Program(repeat=2**32 - 1).add(2**32 - 1, 0)
    assert p.segments == ((3, 42),)


def test_default_off():
    with ThingDAQ.simulated(protocol_version=3) as daq:
        with pytest.raises(ThingDAQError):
            daq.outputs.progress()
        assert not daq.transport.device.latch_trace


def test_rearm_and_failure():
    peer = SimulatedV3Device(pattern=True, experimental_rates=True)
    with ThingDAQ.open(InMemoryTransport(device=peer)) as daq:
        daq.get_capabilities(c.RateProfile.ADC_1MHZ_GPIO_4MHZ)
        daq.configure(adc=True, gpio=True, gpio_sample_rate_hz=4000000)
        bank = daq.outputs
        program = Program(idle=32, repeat=0).add(1, 1).add(1, 0)
        bank.upload(program)
        bank.arm()
        with pytest.raises(ThingDAQError):
            bank.enable()
        peer.set_arm_failure(True)
        with pytest.raises(DeviceCommandError):
            daq.start()
        peer.set_arm_failure(False)
        assert bank.progress().fault == 3
        bank.clear()
        for _ in range(2):
            bank.upload(program)
            bank.arm()
            daq.start()
            daq.read_block()
            with pytest.raises(DeviceCommandError):
                bank.upload(program)
            daq.stop()
            held = bank.progress()
            assert held.direction == 255 and held.emitted and not held.fault
            with pytest.raises(DeviceCommandError):
                daq.start()
            assert bank.clear().direction == 0
        bank.upload(program)
        bank.arm()
    assert not peer.playback.generation and not peer._direction
