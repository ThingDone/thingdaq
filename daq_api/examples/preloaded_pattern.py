"""Simulated combined acquisition. Each pattern state lasts one or more us."""

from thingdone_daq import ThingDAQ, V3RateProfile


def main(repeat: int = 2) -> None:
    name = "preloaded_pattern" if repeat else "pattern_until_stop"
    print(f"example={name} simulated=true physical_required=false")
    with ThingDAQ.simulated(
        protocol_version=3, pattern=True, experimental_rates=True
    ) as daq:
        daq.get_capabilities(rate_profile=V3RateProfile.ADC_1MHZ_GPIO_4MHZ)
        daq.configure(adc=True, gpio=True, gpio_sample_rate_hz=4_000_000)
        bank = daq.outputs
        program = bank.program(repeat=repeat).add(10, 1).add(5, 5).add(20, 0)
        bank.upload(program)
        bank.arm()
        daq.start()
        for _ in range(4):
            print(type(daq.read_block()).__name__)
        daq.stop()
        result = bank.progress()
        assert result.direction == 255 and result.emitted > 0
        if repeat:
            assert (
                result.emitted == 70 and result.completion == 560 and result.latch == 0
            )
        else:
            assert not result.completion
        print("simulated", result)
        assert bank.clear().direction == 0


if __name__ == "__main__":
    main()
