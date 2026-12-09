#pragma once

#include <cstddef>
#include <cstdint>

// Called from USB1 or with USB1 masked. Acquisition DMA IRQs remain enabled.
namespace thingdaq::usb::vendor {
enum class EndReason : std::uint8_t {
  kNone = 0, kClose = 1, kExpired = 2, kBusReset = 3,
  kConfiguration = 4, kDisconnect = 5, kHalt = 6, kTransferError = 7
};

// Wire layout within the experiment v1 diagnostic. Totals span this boot.
struct BulkProgress {
  std::uint64_t accepted_bytes, completed_bytes, unconfirmed_bytes;
  std::uint64_t accepted_transfers, completed_transfers;
  std::uint64_t short_writes, busy_observations;
  std::uint16_t pending_bytes, peak_pending_bytes;
  std::uint8_t pending_transfers, peak_pending_transfers, peak_ready_rx, reserved;
};
static_assert(sizeof(BulkProgress) == 64);
const BulkProgress &bulkProgress();
std::uint64_t bulkIoCycles();

bool startBulk();
bool bulkActive();
void cancelBulk(EndReason reason);
// Release descriptors only after the controller confirms both directions idle.
bool finishCancel();
EndReason endReason();
std::uint32_t unconfirmedTxBytes();
std::size_t available();
std::size_t read(std::uint8_t *destination, std::size_t capacity);
std::size_t capacity();
std::size_t write(const std::uint8_t *source, std::size_t size, bool end_of_frame = true);
}  // namespace thingdaq::usb::vendor
