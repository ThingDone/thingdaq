#pragma once

#include <cstdint>

namespace thingdaq::stats { struct Snapshot; }

namespace thingdaq::usb {
// Fixed little-endian layout in the experiment's previous-session reply.
struct SessionRunSummary {
  std::uint32_t run_id = 0;
  std::uint32_t reserved = 0;
  std::uint64_t adc_pairs_accepted = 0;
  std::uint64_t gpio_samples_accepted = 0;
  std::uint64_t adc_pairs_dropped = 0;
  std::uint64_t gpio_samples_dropped = 0;
  std::uint64_t adc_stop_tail = 0;
  std::uint64_t gpio_stop_tail = 0;
};

namespace vendor {
// Latch the same run projection used by GET_STATUS and final session accounting.
void publishRunProgress(std::uint32_t run_id, const stats::Snapshot &snapshot);
// Foreground callers mask USB1 while accessing the EP0-owned state.
void storeRunProgress(std::uint32_t run_id, const stats::Snapshot &snapshot);
bool recoveryPending();
void finishRecovery(const SessionRunSummary &summary);
}  // namespace vendor
}  // namespace thingdaq::usb
