"""Bounded host-side bulk transfer simulation for the composite USB probe."""

from __future__ import annotations

from dataclasses import dataclass
from itertools import cycle
from threading import Lock

from thingdone_daq.simulator_v3 import SimulatedV3Device
from thingdone_daq.transport import (
    BytesLike,
    ByteTransport,
    InMemoryTransport,
    TransportBufferError,
)
from thingdone_daq.usb_bulk import (
    DEFAULT_IN_TRANSFERS,
    DEFAULT_TRANSFER_BYTES,
    UsbBulkTransport,
)
from thingdone_daq.usb_simulator import SimulatedUsbBackend


@dataclass(frozen=True)
class ChunkPolicy:
    """Cyclic byte limits per host call. A zero models a no-progress call."""

    reads: tuple[int, ...]
    writes: tuple[int, ...]

    def __post_init__(self) -> None:
        for limits in (self.reads, self.writes):
            if not limits or any(limit < 0 for limit in limits):
                raise ValueError("chunk limits must be nonempty and nonnegative")


PACKET_FRAGMENTED = ChunkPolicy((1, 0, 63, 64, 65, 511, 512, 513), (3, 0, 17, 64))
BATCHED = ChunkPolicy((16 * 1024,), (512,))


class SimulatedBulkTransport:
    """Shape the existing device byte stream before the SDK parser sees it.

    The device wire queue and parser retain their own SDK bounds. The extra
    FIFO models completed inbound transfers waiting for a host consumer.
    """

    def __init__(
        self,
        device: SimulatedV3Device,
        *,
        policy: ChunkPolicy,
        queue_capacity: int,
    ) -> None:
        if queue_capacity <= 0:
            raise ValueError("queue_capacity must be positive")
        self._wire = InMemoryTransport(device)
        self._reads = cycle(policy.reads)
        self._writes = cycle(policy.writes)
        self._capacity = queue_capacity
        self._queue = bytearray()
        self._lock = Lock()
        self.read_calls = 0
        self.scheduled_read_calls = 0
        self.write_calls = 0
        self.high_water_bytes = 0
        self.overflow_transfers = 0
        self.overflow_bytes = 0

    @property
    def is_open(self) -> bool:
        return self._wire.is_open

    @property
    def queued_bytes(self) -> int:
        with self._lock:
            return len(self._queue)

    def request_stream_frame(self) -> None:
        self._wire.request_stream_frame()

    def grant_burst(self, frames: int) -> None:
        """Release all producer credits before the reader can drain this burst."""
        with self._lock:
            for _ in range(frames):
                self.request_stream_frame()

    def write(self, data: BytesLike) -> int:
        """Return partial progress immediately. The SDK owns the request deadline."""
        with self._lock:
            self.write_calls += 1
            return self._wire.write(memoryview(data).cast("B")[: next(self._writes)])

    def _receive(self, size: int) -> int:
        chunk = self._wire.read(size)
        if len(chunk) > self._capacity - len(self._queue):
            self.overflow_transfers += 1
            self.overflow_bytes += len(chunk)
            raise TransportBufferError(
                f"simulated host queue overflow: discarded {len(chunk)} incoming bytes"
            )
        self._queue.extend(chunk)
        self.high_water_bytes = max(self.high_water_bytes, len(self._queue))
        return len(chunk)

    def prefetch(self, size: int) -> int:
        """Deliver one wire chunk before the consumer reads, dropping it whole on overflow."""
        with self._lock:
            return self._receive(size)

    def read(self, size: int) -> bytes:
        with self._lock:
            if size <= 0:
                raise ValueError("read size must be positive")
            self.read_calls += 1
            # Idle SDK polling must not advance the deterministic chunk schedule.
            if not self._queue and not self._receive(1):
                return b""
            self.scheduled_read_calls += 1
            limit = min(size, next(self._reads), self._capacity)
            while len(self._queue) < limit:
                if not self._receive(limit - len(self._queue)):
                    break
            result = bytes(self._queue[:limit])
            del self._queue[:limit]
            return result

    def flush(self) -> None:
        self._wire.flush()

    def close(self) -> None:
        with self._lock:
            self._wire.close()
            self._queue.clear()


def host_transport(
    link: SimulatedBulkTransport,
    *,
    fake_libusb: bool,
    in_transfers: int = DEFAULT_IN_TRANSFERS,
    transfer_bytes: int = DEFAULT_TRANSFER_BYTES,
) -> ByteTransport:
    """Use the same seeded wire and credit schedule on either host path."""
    if fake_libusb:
        return UsbBulkTransport(
            backend=SimulatedUsbBackend(lambda: link),
            locator="1-1",
            in_transfers=in_transfers,
            transfer_bytes=transfer_bytes,
            port_enumerator=tuple,
        )
    return link
