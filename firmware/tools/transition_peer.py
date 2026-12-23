"""Offline native transitions with the SDK parser, reader and both transports."""

import struct
from dataclasses import replace

from thingdone_daq._generated import protocol_v2_constants as v2
from thingdone_daq._generated import protocol_v3_constants as v3
from thingdone_daq.protocol_v2 import decode_v2_frame
from thingdone_daq.protocol_v3 import decode_v3_frame, encode_v3_frame
from thingdone_daq.simulator import SimulatedDevice

from firmware.tools.composite_usb_capture import SeededDevice
from firmware.tools.release140_grade import FRAME_OVERHEAD
from firmware.tools.release140_replay import FULL


class TransitionPeer(SeededDevice):
    def __init__(self, *, static_bank=False):
        super().__init__(140, static_bank=static_bank, experimental_rates=static_bank)
        self.legacy = SimulatedDevice(protocol_version=2)

    def next_data_frame(self):
        # The target packs 4032 logical bytes vs the simulator maximum of 4048.
        wire = super().next_data_frame()
        if not wire:
            return wire
        frame = decode_v3_frame(wire)
        h = frame.header
        width = v3.MAX_LOGICAL_PAYLOAD_BYTES // h.item_count
        count = FULL // width
        self._items[self._last_stream_index] -= h.item_count - count
        self._last_item_count = count
        payload = v3.DATA_PREFIX_STRUCT_FORMAT
        prefix = struct.pack(payload, v3.Encoding.RAW, width, 0, FULL, 0)
        return encode_v3_frame(
            h.kind,
            prefix + frame.payload[len(prefix) : len(prefix) + FULL],
            flags=h.flags,
            run_id=h.run_id,
            sequence=h.sequence,
            first_sample_ticks=h.first_sample_ticks,
            item_count=count,
        )

    def status(self):
        status = super().status()
        values = {}
        for name, width in (("adc", 4), ("gpio", self.settings.gpio_width_bits // 8)):
            logical = getattr(status, name + "_items_produced") * width
            frames = getattr(status, name + "_frames_produced")
            values[name + "_items_per_frame"] = FULL // width
            values[name + "_max_frame_bytes"] = FULL + FRAME_OVERHEAD
            values[name + "_logical_bytes_transmitted"] = logical
            values[name + "_encoded_bytes_transmitted"] = logical
            values[name + "_wire_bytes_transmitted"] = logical + FRAME_OVERHEAD * frames
        return replace(status, **values)

    def receive(self, data):
        if data[v2.HEADER_VERSION_OFFSET] == 2:
            self.legacy._last_run_id = self.run_id
            if self._direction:
                frame = decode_v2_frame(data)
                if frame.header.kind not in (
                    v2.FrameKind.GET_RUNTIME_HEALTH_REQUEST,
                    v2.FrameKind.GET_TEMPERATURE_REQUEST,
                ):
                    return (self.legacy._typed_error(frame, v2.ErrorCode.BUSY),)
            return self.legacy.receive(data)
        return super().receive(data)
