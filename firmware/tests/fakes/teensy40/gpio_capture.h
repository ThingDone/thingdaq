#pragma once

#include "gpio_registers.h"
#include "gpio_raw_capture_teensy.cpp"
#include "gpio_dual_bank_capture_teensy.cpp"

namespace thingdaq::benchmark {
Buffer &teensyOcramBuffer() {
  static Buffer workspace{};
  return workspace;
}
}  // namespace thingdaq::benchmark
