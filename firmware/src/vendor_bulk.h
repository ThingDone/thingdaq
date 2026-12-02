#pragma once

#include <cstddef>
#include <cstdint>

// Called from USB1 or with USB1 masked. Acquisition DMA IRQs remain enabled.
namespace thingdaq::usb::vendor {
enum class EndReason : std::uint8_t {
  kNone = 0, kClose = 1, kExpired = 2, kBusReset = 3,
  kConfiguration = 4, kDisconnect = 5, kHalt = 6, kTransferError = 7
};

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
std::size_t write(const std::uint8_t *source, std::size_t size);
}  // namespace thingdaq::usb::vendor
