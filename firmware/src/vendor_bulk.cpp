#if defined(ARDUINO_TEENSY40) && defined(__IMXRT1062__) && defined(USB_THINGDAQ_COMPOSITE)

#include "vendor_bulk.h"
#include <Arduino.h>
#include <usb_desc.h>
#include <usb_dev.h>
#include <algorithm>
#include <cstring>

extern "C" {
extern volatile std::uint8_t usb_configuration, usb_high_speed;
}

namespace thingdaq::usb::vendor {
namespace {
constexpr unsigned kEndpoint = THINGDAQ_BULK_ENDPOINT;
constexpr unsigned kDirections = (1U << kEndpoint) | (1U << (16U + kEndpoint));
#if defined(THINGDAQ_EP5_SLOTS)
constexpr unsigned kSlots = THINGDAQ_EP5_SLOTS;
constexpr unsigned kTxSize = THINGDAQ_EP5_COPY_BYTES;
constexpr bool kShortTail = THINGDAQ_EP5_SHORT_TAIL;
static_assert(kSlots == 1 || kSlots == 2);
static_assert(kTxSize == 512 || kTxSize == 1024 || (kTxSize == 2048 && kSlots == 1));
#else
constexpr unsigned kSlots = 2;
constexpr unsigned kTxSize = 1024;
constexpr bool kShortTail = false;
#endif
#if defined(THINGDAQ_EP5_FRAME_TAIL)
constexpr bool kFrameTail = true;
#else
constexpr bool kFrameTail = false;
#endif
constexpr bool kAutomaticZlp = !kShortTail && !kFrameTail;
constexpr unsigned kRxSize = 512;
constexpr unsigned kDtdErrors = 0x68;
constexpr unsigned kDtdActive = 0x80;
// The pinned core places dTDs in uncached, USB-addressable DTCM.
// Each OCRAM payload owns whole cache lines, including its final short packet.
alignas(32) transfer_t rx_td[kSlots], tx_td[kSlots];
DMAMEM alignas(32) std::uint8_t rx_data[kSlots][kRxSize], tx_data[kSlots][kTxSize];
static_assert(sizeof(transfer_t) % 32 == 0);
unsigned packet_size, rx_head, rx_offset, tx_head;
unsigned rx_length[kSlots], tx_length[kSlots];
bool rx_ready[kSlots], active, flushing;
EndReason reason;
std::uint32_t unconfirmed;
BulkProgress progress{};

void retireTx(unsigned slot, bool completed) {
  const auto count = tx_length[slot];
  if (completed) {
    progress.completed_bytes += count;
    ++progress.completed_transfers;
  } else {
    progress.unconfirmed_bytes += count;
    unconfirmed += count;
  }
  progress.pending_bytes = static_cast<std::uint16_t>(progress.pending_bytes - count);
  --progress.pending_transfers;
  tx_length[slot] = 0;
}

FLASHMEM void postRx(unsigned slot) {
  rx_ready[slot] = false;
  arm_dcache_delete(rx_data[slot], packet_size);
  usb_prepare_transfer(&rx_td[slot], rx_data[slot], packet_size, slot);
  usb_receive(kEndpoint, &rx_td[slot]);
}

FLASHMEM void received(transfer_t *td) {
  if (!active) return;
  const unsigned slot = td->callback_param;
  const unsigned left = (td->status >> 16) & 0x7FFF;
  if (slot >= kSlots || td != &rx_td[slot] || rx_ready[slot] ||
      (td->status & (kDtdErrors | kDtdActive)) || left > packet_size) {
    cancelBulk(EndReason::kTransferError);
    return;
  }
  arm_dcache_delete(rx_data[slot], packet_size);
  rx_length[slot] = packet_size - left;
  rx_ready[slot] = true;
  const std::uint8_t ready = kSlots == 2 && rx_ready[1U - slot] ? 2 : 1;
  progress.peak_ready_rx = std::max(progress.peak_ready_rx, ready);
}

FLASHMEM void transmitted(transfer_t *td) {
  if (!active) return;
  const unsigned slot = td->callback_param;
  if (slot >= kSlots || td != &tx_td[slot] || !tx_length[slot] ||
      (td->status & (0x7FFF0000U | kDtdErrors | kDtdActive))) {
    cancelBulk(EndReason::kTransferError);
    return;
  }
  retireTx(slot, true);
}

void advanceRx() {
  postRx(rx_head);
  rx_head = (rx_head + 1) % kSlots;
  rx_offset = 0;
}
}  // namespace

FLASHMEM const BulkProgress &bulkProgress() { return progress; }
FLASHMEM bool bulkActive() { return active; }
FLASHMEM EndReason endReason() { return reason; }
FLASHMEM std::uint32_t unconfirmedTxBytes() { return unconfirmed; }

FLASHMEM void cancelBulk(EndReason why) {
  if (!active) return;
  active = false;
  reason = why;
  flushing = true;
  USB1_ENDPTFLUSH = kDirections;
}

FLASHMEM bool finishCancel() {
  if (!flushing) return !active;
  if (USB1_ENDPTFLUSH & kDirections) return false;
  if ((USB1_ENDPTPRIME | USB1_ENDPTSTATUS) & kDirections) {
    USB1_ENDPTFLUSH = kDirections;
    return false;
  }
  USB1_ENDPTCOMPLETE = kDirections;  // W1C before reusing any dTD
  for (unsigned i = 0; i < kSlots; ++i) {
    // A retired dTD can beat its IRQ. A flushed active dTD cannot prove
    // how many bytes reached the host, so count the entire unconfirmed write.
    if (tx_length[i])
      retireTx(i, !(tx_td[i].status & (kDtdActive | kDtdErrors | 0x7FFF0000U)));
  }
  // Detach both stale software lists before a delayed interrupt can visit them.
  usb_config_rx(kEndpoint, packet_size, 0, nullptr);
  usb_config_tx(kEndpoint, packet_size, kAutomaticZlp, nullptr);
  flushing = false;
  return true;
}

FLASHMEM bool startBulk() {
  if (active || !finishCancel() || usb_configuration != 1 ||
      ((USB1_ENDPTFLUSH | USB1_ENDPTPRIME | USB1_ENDPTSTATUS) & kDirections) ||
      (USB1_ENDPTCTRL5 & (USB_ENDPTCTRL_RXS | USB_ENDPTCTRL_TXS))) return false;
  packet_size = usb_high_speed ? kRxSize : 64;
  rx_head = rx_offset = tx_head = unconfirmed = 0;
  reason = EndReason::kNone;
  usb_config_rx(kEndpoint, packet_size, 0, received);
  usb_config_tx(kEndpoint, packet_size, kAutomaticZlp, transmitted);
  active = true;
  for (unsigned i = 0; i < kSlots; ++i) postRx(i);
  return true;
}

FLASHMEM std::size_t available() {
  // Recycle empty OUT completions (including host ZLPs) without treating
  // them as bytes or delimiters. Each call examines at most the fixed ring.
  for (unsigned i = 0; active && rx_ready[rx_head] && i < kSlots; ++i) {
    if (rx_length[rx_head] > rx_offset) return rx_length[rx_head] - rx_offset;
    advanceRx();
  }
  return 0;
}

FLASHMEM std::size_t read(std::uint8_t *destination, std::size_t size) {
  const auto count = std::min(size, available());
  if (!destination || !count) return 0;
  std::memcpy(destination, rx_data[rx_head] + rx_offset, count);
  rx_offset += static_cast<unsigned>(count);
  if (rx_offset == rx_length[rx_head]) advanceRx();
  return count;
}

FLASHMEM std::size_t capacity() {
  if (!active) return 0;
  if (!tx_length[tx_head]) return kTxSize;
  ++progress.busy_observations;
  return 0;
}

FLASHMEM std::size_t write(const std::uint8_t *source, std::size_t size, bool end_of_frame) {
  if (!source || !size) return 0;
  auto count = static_cast<unsigned>(std::min(size, capacity()));
  if (!count) return 0;
  // The transport retains the unaccepted byte and retries it in order.
  // Even an isolated exact-packet response wakes a large host read.
  // Full intermediate chunks can share a host read. An exact-multiple frame
  // tail is split so its final byte also reaches a waiting reader at idle.
  if ((kShortTail || (kFrameTail && end_of_frame && count == size)) &&
      count % packet_size == 0) --count;
  const unsigned slot = tx_head;
  std::memcpy(tx_data[slot], source, count);
  arm_dcache_flush_delete(tx_data[slot], count);
  usb_prepare_transfer(&tx_td[slot], tx_data[slot], count, slot);
  tx_length[slot] = count;
  progress.accepted_bytes += count;
  ++progress.accepted_transfers;
  if (count < size) ++progress.short_writes;
  progress.pending_bytes = static_cast<std::uint16_t>(progress.pending_bytes + count);
  ++progress.pending_transfers;
  progress.peak_pending_bytes = std::max(progress.peak_pending_bytes, progress.pending_bytes);
  progress.peak_pending_transfers = std::max(progress.peak_pending_transfers, progress.pending_transfers);
  usb_transmit(kEndpoint, &tx_td[slot]);
  tx_head = (slot + 1) % kSlots;
  return count;
}
}  // namespace thingdaq::usb::vendor

extern "C" FLASHMEM void thingdaq_vendor_bus_event(unsigned reason) {
  using namespace thingdaq::usb::vendor;
  cancelBulk(static_cast<EndReason>(reason));
}
#endif
