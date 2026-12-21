"""Run with PYTHONPATH=daq_api/src python daq_api/examples/packed_gpio4.py."""

from time import perf_counter

from thingdone_daq import InMemoryTransport, ThingDAQ
from thingdone_daq._generated import protocol_v3_constants as c
from thingdone_daq.simulator_v3 import SimulatedV3Device


class CounterDevice(SimulatedV3Device):
    """Drive four different square waves on the upper half of the primary bank."""

    def _gpio_payload(self, first, count, sequence):
        return bytes(((first + i) & 15) << 4 for i in range(count))


def main():
    print("example=packed_gpio4 simulated=true hardware_throughput=not_measured")
    device = CounterDevice(experimental_rates=True, gpio8_index=True, gpio4_packed=True)
    with ThingDAQ.open(InMemoryTransport(device)) as daq:
        rate = c.RateProfile.GPIO8_INDEX_12MHZ
        page = daq.get_capabilities(rate)
        pins = page.gpio4_profile["pins"]
        daq.configure(rate_profile=rate, gpio_width_bits=4, source=c.Source.SYNTHETIC)
        daq.start()
        count = encoded = 0
        start = perf_counter()
        for block in daq.blocks(16):
            if not count:
                for pin in pins:
                    print(
                        f"D{pin} "
                        + "".join(str(int(v)) for v in block.channel(pin)[:16])
                    )
            count += block.item_count
            encoded += block.encoded_sample_bytes
        elapsed = perf_counter() - start
        daq.stop()
        print(
            f"Simulated host {count / elapsed:.0f} decoded snapshots/s, "
            f"{encoded / elapsed / 1e6:.3f} encoded MB/s"
        )


if __name__ == "__main__":
    main()
