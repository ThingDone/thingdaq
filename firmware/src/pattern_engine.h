#pragma once
#include "pattern.h"

namespace thingdaq::pattern {
constexpr Index words = 1024;
constexpr Byte depth = 3;
enum class Ownership : Byte { Free, Filling, Ready, Active };
struct alignas(32) Samples { Word data[words]; };
struct Block {
  Count first;
  Word generation;
  Index size;
  Ownership owner;
};

struct Cursor {
  Word position = 0;
  Index segment = 0;
  Byte previous = 0;

  __attribute__((section(".flashmem.pattern.expand"), noinline,noipa)) void expandInto(const Program& p, Samples& dst, Index size) {
    for (Index i = 0; i < size;) {
      const Byte value = p.state[segment];
      dst.data[i++] = expand(previous ^ value);
      previous = value;
      ++position;
      const Word left = p.end[segment] - position;
      const Index zeros = left > Word(size-i) ? size-i : left;
      for (Index j = 0; j < zeros; ++j) dst.data[i++] = 0;
      position += zeros;
      if (position == p.end[segment] && ++segment == p.size) {
        segment = 0;
        position = 0;
      }
    }
  }
};

struct Engine {
  Block blocks[depth]{};
  Cursor cursor{};
  Count limit = 0, scheduled = 0, emitted = 0, completion = 0;
  Word generation = 0;
  Byte head = 0, tail = 0, ready = 0, fault = 0, held = 0;

  void prepare(const Program& p) {
    *this = Engine{};
    generation = p.generation;
    limit = p.repeat ? Count(p.repeat) * p.total : UINT64_MAX;
    held = cursor.previous = p.idle;
  }

  // Foreground reserves a free slot under the ISR guard, expands and flushes
  // with IRQs enabled, then publishes under the guard. Never link a filling slot.
  Index reserve() {
    auto& b = blocks[tail];
    if (!generation || fault || b.owner != Ownership::Free || scheduled == limit) return 0;
    const auto left = limit - scheduled;
    b = {scheduled, generation, Index(left < words ? left : words), Ownership::Filling};
    return b.size;
  }
  bool publish(Word tag) {
    auto& b = blocks[tail];
    if (!tag || tag != generation || fault || b.owner != Ownership::Filling ||
        b.generation != tag || b.first != scheduled) return false;
    b.owner = Ownership::Ready;
    scheduled += b.size;
    ++ready;
    tail = (tail + 1) % depth;
    return true;
  }
  // Track the descriptor already loaded by DMA even after a latched error.
  bool activate(bool loaded = false) {
    auto& b = blocks[head];
    if (!ready || b.owner != Ownership::Ready || b.generation != generation ||
        b.first != emitted || (fault && !loaded)) return false;
    --ready;
    b.owner = Ownership::Active;
    return true;
  }
  __attribute__((section(".flashmem.pattern.advance"), noinline,noipa)) bool advance(Word tag, Count first, bool terminal = false) {
    auto& b = blocks[head];
    if (!tag || b.owner != Ownership::Active || tag != generation ||
        b.generation != tag || first != b.first || first != emitted) return false;
    emitted += b.size;
    b.owner = Ownership::Free;
    head = (head + 1) % depth;
    if (emitted == limit) {
      if (!fault) completion = emitted * 8;
    } else if (terminal || !activate(true)) {
      // A terminal DONE belongs to the retired block, never the next ready one.
      if (!fault) fault = 1;
    }
    return true;
  }
  void stop(Index partial, Byte latch, Byte reason) {
    if (blocks[head].owner == Ownership::Active && partial <= blocks[head].size)
      emitted += partial;
    if (!fault) fault = reason;
    if (!fault && emitted == limit && limit) completion = emitted * 8;
    held = latch;
    ready = 0;
    generation = 0;
    for (auto& b : blocks) b.owner = Ownership::Free;
  }

  static Index segmentAt(const Program& p, Count n) {
    if (!n) return 0;
    Word offset = (n - 1) % p.total;
    Index lo = 0, hi = p.size;
    while (lo < hi) {
      Index mid = (lo + hi) / 2;
      if (p.end[mid] <= offset) lo = mid + 1;
      else hi = mid;
    }
    return lo;
  }
};
}  // namespace thingdaq::pattern

#if THINGDAQ_PATTERN
#include <imxrt.h>
namespace thingdaq::pattern {
struct alignas(32) Cpu {
  Store programs;
  Engine engine;
  Count linkedFirst;
  Word linkedGeneration;
  Index savedSelection;
  bool routed;
};
struct alignas(32) Dma {
  Samples samples[depth];
  alignas(32) IMXRT_DMA_TCD_t descriptors[depth];
};
static_assert(sizeof(IMXRT_DMA_TCD_t) == 32);
Cpu& cpu();
Dma& dmaStorage();
bool prepare();
bool service();
bool stop(Byte reason);

}
#endif
