#pragma once
#include "static_bank.h"

namespace thingdaq::pattern {
using namespace outputs;
using Action = protocol_v3::PatternOp;
using Phase = protocol_v3::PatternPhase;
using Count = std::uint64_t;
using Index = std::uint16_t;
constexpr Index capacity = 1024;

struct Command {
  Action op;
  Byte state;
  Index index;
  Word ticket, generation, arg, repeat;
};
static_assert(sizeof(Command) == protocol_v3::kPatternRequestPayloadSize);

// Two independent slots. Only a successful COMMIT flips the published index.
// Incremental Adler over canonical little-endian bytes keeps each edit O(1).
struct Program {
  Word end[capacity];
  Byte state[capacity];
  Word generation, total, repeat;
  Index size;
  Byte idle;
};

struct Store {
  Program slots[2];
  bool active = false;
  Word sum = 0, checksum = 0, staging = 0;
  Index received = 0;
  Phase phase = Phase::kEmpty;

  const Program& program() const { return slots[active]; }
  Word generation() const { return phase == Phase::kEmpty ? 0 : program().generation; }
  void clear() {
    phase = Phase::kEmpty;
    staging = received = 0;
  }

  __attribute__((section(".flashmem.pattern.adler"), noinline,noipa)) void add(Word n, unsigned bytes) {
    Word a = checksum & 65535, b = checksum >> 16;
    while (bytes--) {
      a = (a + (n & 255)) % 65521;
      b = (b + a) % 65521;
      n >>= 8;
    }
    checksum = (b << 16) | a;
  }

  __attribute__((section(".flashmem.pattern.edit"), noinline,noipa)) Error edit(Command c) {
    auto& p = slots[!active];
    if (phase != Phase::kEmpty && phase != Phase::kCommitted) return Error::kBusy;
    if (c.op == Action::kBegin) {
      if (!c.generation || c.generation != c.ticket || !c.index || c.index > capacity ||
          !c.arg || Count(c.arg) * c.repeat > UINT64_MAX / 8)
        return Error::kInvalidPayload;
      p.size = c.index;
      p.idle = c.state;
      staging = p.generation = c.generation;
      p.total = c.arg;
      p.repeat = c.repeat;
      sum = received = 0;
      checksum = 1;
      add(staging, 4);
      add(p.idle, 1);
      add(p.size, 2);
      add(p.total, 4);
      add(p.repeat, 4);
      return Error::kOk;
    }
    if (!staging || c.generation != staging || c.repeat) return Error::kInvalidPayload;
    if (c.op == Action::kAppend) {
      if (c.index != received || received >= p.size || !c.arg || c.arg > p.total - sum)
        return Error::kInvalidPayload;
      p.end[received] = sum + c.arg;
      p.state[received++] = c.state;
      sum += c.arg;
      add(c.arg, 4);
      add(c.state, 1);
      return Error::kOk;
    }
    if (c.op != Action::kCommit || c.index || c.state || received != p.size ||
        sum != p.total) return Error::kInvalidPayload;
    if (checksum != c.arg) return Error::kChecksumMismatch;
    active = !active;
    phase = Phase::kCommitted;
    received = staging = 0;
    return Error::kOk;
  }
};
}  // namespace thingdaq::pattern
