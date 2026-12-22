"""Walk D16–D23 using the v3 simulator. Physical runs require the owned worker."""

from thingdone_daq import ThingDAQ, V3RateProfile


def main() -> None:
    print("example=static_bank simulated=true physical_required=false")
    with ThingDAQ.simulated(
        protocol_version=3, static_bank=True, experimental_rates=True
    ) as daq:
        daq.get_capabilities(rate_profile=V3RateProfile.ADC_1MHZ_GPIO_4MHZ)
        daq.configure(adc=True, gpio=True, gpio_sample_rate_hz=4_000_000)
        print("simulated", daq.outputs.enable())
        try:
            daq.start()
            for bit in range(8):
                print(f"D{16 + bit}", daq.outputs.write(1 << bit))
            daq.outputs.write(5, mask=15)
            print("masked", daq.outputs.status())
            daq.stop()
            print("held", daq.outputs.status())
        finally:
            print("released", daq.outputs.release())


if __name__ == "__main__":
    main()
