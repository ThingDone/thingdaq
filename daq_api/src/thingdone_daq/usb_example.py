"""Run a bounded v3 capture using the installed SDK and a selected USB device."""

import argparse

from . import ThingDAQ, V3DeviceState, V3Info, V3Status
from .usb_bulk import UsbBulkTransport
from .usb_simulator import SimulatedUsbBackend


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument(
        "--fake-libusb", action="store_true", help="use the offline v3 simulator"
    )
    target.add_argument(
        "--hardware-serial", help="select a physical device by decimal USB serial"
    )
    args = parser.parse_args()

    if args.fake_libusb:
        link = UsbBulkTransport(
            backend=SimulatedUsbBackend(), locator="1-1", port_enumerator=tuple
        )
        daq = ThingDAQ.open(link, strict=True)
    else:
        daq = ThingDAQ.open(
            transport="usb", hardware_serial=args.hardware_serial, strict=True
        )
    with daq:
        info = daq.device_info  # INFO validated during open
        if not isinstance(info, V3Info) or info.simulated != args.fake_libusb:
            raise RuntimeError("unexpected device identity")
        print(
            f"evidence_kind={'simulation' if info.simulated else 'physical'} build_id={info.build_id}"
        )
        daq.configure()  # use this board's advertised defaults
        run_id = daq.start()
        try:
            for _ in range(4):
                daq.read_block(timeout=1.0)
            daq.validate_stream_health()
        finally:
            daq.stop()  # polls DRAINING to STOPPED under the SDK deadline
        status = daq.status()
        if (
            not isinstance(status, V3Status)
            or status.state != V3DeviceState.STOPPED
            or status.pending_frames
            or status.run_id != run_id
        ):
            raise RuntimeError("STOP did not drain the selected run")
        daq.validate_stream_health(status)
        print(
            f"run_id={run_id} blocks=4 state={status.state.name} pending_frames={status.pending_frames}"
        )


if __name__ == "__main__":
    main()
