#pragma once

#include <cstdint>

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
// Foreground callers mask USB1 while accessing the EP0-owned state.
bool recoveryPending();
void finishRecovery(const SessionRunSummary &summary);
}  // namespace vendor
}  // namespace thingdaq::usb
