"""Walk D16–D23 using the v3 simulator. Physical runs require the owned worker."""

from thingdone_daq import ADCBlock, GPIOBlock, ThingDAQ, V3RateProfile


def main() -> None:
    print("example=static_bank simulated=true physical_required=false")
    with ThingDAQ.simulated(
        protocol_version=3, static_bank=True, experimental_rates=True
    ) as daq:
        daq.get_capabilities(rate_profile=V3RateProfile.ADC_1MHZ_GPIO_4MHZ)
        daq.configure(adc=True, gpio=True, gpio_sample_rate_hz=4_000_000)
        print("simulated", daq.outputs.enable())
        try:
            counts = {"adc": 0, "gpio": 0}
            daq.start()
            for bit in range(8):
                block = daq.read_block()
                if not isinstance(block, (ADCBlock, GPIOBlock)):
                    raise TypeError("input gap")
                counts["adc" if isinstance(block, ADCBlock) else "gpio"] += (
                    block.item_count
                )
                print(f"D{16 + bit}", daq.outputs.write(1 << bit))
            daq.outputs.write(5, mask=15)
            print("masked", daq.outputs.status())
            daq.stop()
            held = daq.outputs.status()
            print("held", held)
            status = daq.status()
            for stream, count in counts.items():
                if (
                    not count
                    or count != getattr(status, stream + "_items_produced")
                    or count != getattr(daq.reader_counters, stream + "_items_received")
                    or getattr(status, stream + "_items_dropped")
                ):
                    raise RuntimeError("unreconciled inputs")
            print("inputs", counts, "lost=0")
            if held.latch != 0x85 or held.direction != 255:
                raise RuntimeError("unexpected STOP readback")
        finally:
            released = daq.outputs.release()
            print("released", released)
            if released.direction:
                raise RuntimeError("release failed")


if __name__ == "__main__":
    main()
