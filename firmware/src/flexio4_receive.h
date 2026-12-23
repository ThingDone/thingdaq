#pragma once

#include "flexio4_plan.h"

namespace thingdaq::flexio4 {

// Expand from the end of the CPU-owned block to avoid overwriting input.
// A partial shift register has its valid lanes at the MSB. SHIFTBUF always
// holds eight snapshots. Leave D12/D11 in PSR order for packGpio4Batch,
// which does the wire permutation exactly once.
inline void expand(std::uint32_t *words, unsigned samples) {
  while (samples) {
    const unsigned base = (samples - 1U) / Plan::shifts * Plan::shifts;
    const unsigned valid = samples - base;
    auto word = words[base / Plan::shifts] >> ((Plan::shifts - valid) * Plan::bits);
    for (unsigned i = base; i < samples; ++i, word >>= Plan::bits)
      words[i] = word & 15U;
    samples = base;
  }
}

// One decrement per functional clock, starting low. A read at the
// compare boundary is too late to guarantee service of the previous SSF.
struct Receiver {
  unsigned low, high;
  bool rising = true;
  std::uint32_t shift = 0, shiftbuf = 0, shiftstat = 0, shifterr = 0;
  unsigned samples = 0, valid = 0;
  bool gate = true, stopped = false;

  void requestStop() { gate = false; }

  explicit Receiver(const Plan &p) : low(p.timcmp & 255U), high(p.timcmp >> 8) {}

  void tick(const Plan &p, unsigned pins) {
    if (stopped) return;
    if (low) {
      --low;
      return;
    }
    low = p.timcmp & 255U;
    if (rising) {
      shift = (shift >> p.bits) | ((pins & 15U) << (32U - p.bits));
      ++samples;
      ++valid;
    }
    rising = !rising;
    if (high) {
      --high;
      return;
    }
    high = p.timcmp >> 8;
    if (shiftstat & p.shiftsden) shifterr |= p.shiftsden;
    shiftbuf = shift;
    valid = 0;
    stopped = !gate;
    shiftstat |= p.shiftsden;
  }

  std::uint32_t read() {
    shiftstat &= ~Plan::shiftsden;
    return shiftbuf;
  }
};

}  // namespace thingdaq::flexio4
