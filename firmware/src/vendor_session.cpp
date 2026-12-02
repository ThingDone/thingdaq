#if defined(ARDUINO_TEENSY40) && defined(__IMXRT1062__) && defined(USB_THINGDAQ_COMPOSITE)

#include "vendor_session.h"
#include "vendor_bulk.h"
#include "statistics.h"
#include <Arduino.h>
#include <cstring>
#include <limits>

extern "C" {
extern volatile std::uint32_t systick_millis_count;
extern volatile std::uint8_t usb_configuration;
extern std::uint64_t thingdaq_usb_irq_cycles;
}

namespace thingdaq::usb::vendor {
namespace {
constexpr std::uint32_t kLeaseMs = THINGDAQ_VENDOR_LEASE_MS;
static_assert(kLeaseMs > 0 && kLeaseMs < 0x80000000U);
enum Request { kQuery = 0x30, kOpen, kKeepalive, kClose, kPrevious, kDiagnostics };
enum State : std::uint8_t { kClosed, kOpenState, kClosing };

struct Status {
  std::uint8_t version, state;
  std::uint16_t generation, previous_generation, reserved;
};
struct Previous {
  std::uint8_t version;
  EndReason reason;
  std::uint16_t generation;
  std::uint32_t unconfirmed_tx_bytes;
  SessionRunSummary run;
};
static_assert(sizeof(Status) == 8 && sizeof(Previous) == 64);

struct RunProgress {
  std::uint32_t run_id, statistics_generation;
  std::uint64_t adc_captured, gpio_captured, adc_queued, gpio_queued;
  std::uint64_t adc_accepted, gpio_accepted, pressure_evictions;
  std::uint32_t adc_dma_peak, gpio_dma_peak, packet_owned_peak, pool_exhaustions;
};
struct DiagnosticHeader {
  std::uint8_t version, state;
  std::uint16_t generation, previous_generation;
  EndReason previous_reason;
  std::uint8_t run_valid;
  std::uint64_t usb_irq_cycles;
};
static_assert(sizeof(RunProgress) == 80 && sizeof(DiagnosticHeader) == 16);
constexpr unsigned kDiagnosticSize = sizeof(DiagnosticHeader) + sizeof(BulkProgress) +
                                     sizeof(RunProgress) + sizeof(std::uint64_t);

// CPU-only NOLOAD OCRAM. Publish a complete foreground snapshot before exposing it.
DMAMEM RunProgress run_progress;
bool run_valid;
Previous previous{};
std::uint16_t generation;
std::uint32_t last_keepalive, last_run_id;
bool runtime_ready;

void expire(std::uint32_t now) {
  if (bulkActive() && now - last_keepalive >= kLeaseMs)
    cancelBulk(EndReason::kExpired);
}

State state() {
  if (bulkActive()) return kOpenState;
  return previous.generation == generation ? kClosed : kClosing;
}
}  // namespace

FLASHMEM void storeRunProgress(std::uint32_t run_id, const stats::Snapshot &s) {
  run_progress = {run_id, s.generation, s.adc_capture.pairs_captured,
      s.gpio_raw_capture.samples_captured, s.data_path.adc.items_emitted,
      s.data_path.gpio.items_emitted, s.data_path.adc.items_transmitted,
      s.data_path.gpio.items_transmitted, s.packet_queue.pressure_evictions,
      static_cast<std::uint32_t>(s.adc_capture.ready_high_water),
      static_cast<std::uint32_t>(s.gpio_raw_capture.ready_high_water),
      static_cast<std::uint32_t>(s.packet_queue.owned_high_water), s.packet_queue.pool_exhaustions};
  run_valid = true;
}

FLASHMEM bool recoveryPending() {
  runtime_ready = true;
  expire(systick_millis_count);
  return state() == kClosing;
}

FLASHMEM void finishRecovery(const SessionRunSummary &summary) {
  if (state() != kClosing || !finishCancel()) return;
  previous.version = 1;
  previous.generation = generation;
  previous.reason = endReason();
  previous.unconfirmed_tx_bytes = unconfirmedTxBytes();
  previous.run = summary.run_id != last_run_id ? summary : SessionRunSummary{};
  last_run_id = summary.run_id;
}

// The core accepts only vendor IN requests addressed to interface 2 and
// supplies its aligned EP0 buffer. Validate the whole request before mutation.
extern "C" FLASHMEM unsigned thingdaq_vendor_request(unsigned code, unsigned token,
                                                     unsigned length, void *buffer) {
  const auto now = systick_millis_count;
  expire(now);
  if (usb_configuration != 1 || !runtime_ready) return 0;
  if (code == kDiagnostics) {
    if (token != 1 || length != kDiagnosticSize) return 0;
    const DiagnosticHeader header{1, state(), generation, previous.generation, previous.reason,
                                  static_cast<std::uint8_t>(run_valid), thingdaq_usb_irq_cycles};
    auto *out = static_cast<std::uint8_t *>(buffer);
    std::memcpy(out, &header, sizeof(header));
    std::memcpy(out + sizeof(header), &bulkProgress(), sizeof(BulkProgress));
    out += sizeof(header) + sizeof(BulkProgress);
    if (run_valid) std::memcpy(out, &run_progress, sizeof(run_progress));
    else std::memset(out, 0, sizeof(run_progress));
    const auto io_cycles = bulkIoCycles();
    std::memcpy(out + sizeof(run_progress), &io_cycles, sizeof(io_cycles));
    return kDiagnosticSize;
  }
  if (code == kPrevious) {
    if (!token || token != previous.generation || length != sizeof(previous)) return 0;
    std::memcpy(buffer, &previous, sizeof(previous));
    return sizeof(previous);
  }
  if (length != sizeof(Status)) return 0;
  switch (code) {
    case kQuery:
      if (token) return 0;
      break;
    case kOpen:
      // Compare-and-open, without reissuing a token during this boot.
      if (state() != kClosed || generation == std::numeric_limits<std::uint16_t>::max() ||
          token != generation + 1U || !startBulk()) return 0;
      ++generation;
      last_keepalive = now;
      break;
    case kKeepalive:
    case kClose:
      if (!bulkActive() || token != generation) return 0;
      if (code == kClose) cancelBulk(EndReason::kClose);
      else last_keepalive = now;
      break;
    default:
      return 0;
  }
  const Status reply{1, state(), generation, previous.generation, 0};
  std::memcpy(buffer, &reply, sizeof(reply));
  return sizeof(reply);
}
}  // namespace thingdaq::usb::vendor
#endif
