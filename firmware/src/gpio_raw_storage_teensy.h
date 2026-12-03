#pragma once

#include <cstdint>

#include "gpio_dual_bank_capture.h"
#include "gpio_raw_capture.h"

namespace thingdaq::gpio_capture {

// INPUT mode overlays the existing 64,768-byte legacy GPIO ring with two
// equal generation rings. Exactly one facade may own the active union member.
union alignas(board::kCacheLineBytes) SharedRawBufferStorage {
  RawBufferStorage legacy;
  gpio_join::PairedRawStorage paired;

  constexpr SharedRawBufferStorage() : legacy{} {}
  ~SharedRawBufferStorage() {}
};

enum class RawStorageOwner : std::uint8_t {
  kNone,
  kLegacy,
  kPaired,
};

extern SharedRawBufferStorage g_gpio_raw_dma_buffers;

// A scatter/gather handoff must point inside the scheduled block. DADDR
// never advances in a pressure sink, so its neighboring scratch word is distinct.
constexpr bool containsDmaDestination(std::uintptr_t first, std::uintptr_t current,
                                      std::size_t samples, bool sink) {
  return sink ? current == first
              : current >= first && current - first < samples * sizeof(std::uint32_t);
}

bool rawStorageAvailable(RawStorageOwner owner);
bool rawStorageActive(RawStorageOwner owner);
bool rawStorageOwned(RawStorageOwner owner);
bool claimRawStorage(RawStorageOwner owner);
void releaseRawStorage(RawStorageOwner owner);
RawBufferStorage &legacyRawStorage();
gpio_join::PairedRawStorage &pairedRawStorage();
void *primaryRawDescriptorStorage();
#if THINGDAQ_EXPERIMENTAL_COMPOSITE_RATES
// Both GPIO paths share the raw workspace exclusively. If an ISR misses the
// next ESG update, this terminal TCD writes once to a distinct scratch word.
std::int32_t prepareDeadlineStopDescriptor();
#endif

static_assert(sizeof(SharedRawBufferStorage) ==
              board::kGpioRawDmaRingBytes);
static_assert(alignof(SharedRawBufferStorage) ==
              board::kCacheLineBytes);

}  // namespace thingdaq::gpio_capture
