#pragma once

#include "gpio_dual_bank_capture.h"
#include "variable_rate_scheduler.h"

namespace thingdaq::test {
namespace rate = variable_rate;
namespace join = gpio_join;

class FakeSchedulePlatform final : public rate::Platform {
 public:
  bool beginTransaction() override {
    ++begin_calls;
    active = begin_ok;
    return begin_ok;
  }

  bool applyStopped(const rate::Schedule &schedule) override {
    ++apply_calls;
    applied = schedule;
    return apply_ok;
  }

  bool readback(rate::Schedule &observed) override {
    ++readback_calls;
    observed = applied;
    if (corrupt_readback) {
      ++observed.gpio_master_pit_load;
    }
    return readback_ok;
  }

  bool commitTransaction() override {
    ++commit_calls;
    if (commit_ok) {
      active = false;
    }
    return commit_ok;
  }

  bool rollbackTransaction() override {
    ++rollback_calls;
    if (rollback_ok) {
      active = false;
    }
    return rollback_ok;
  }

  rate::Schedule applied{};
  std::uint32_t begin_calls = 0U;
  std::uint32_t apply_calls = 0U;
  std::uint32_t readback_calls = 0U;
  std::uint32_t commit_calls = 0U;
  std::uint32_t rollback_calls = 0U;
  bool begin_ok = true;
  bool apply_ok = true;
  bool readback_ok = true;
  bool commit_ok = true;
  bool rollback_ok = true;
  bool corrupt_readback = false;
  bool active = false;
};

class FakeCache final : public thingdaq::dma::CacheMaintenance {
 public:
  void discardBeforeDmaWrite(void *, std::size_t) override {
    ++discards;
  }
  void invalidateBeforeCpuRead(void *, std::size_t) override {
    ++invalidations;
  }

  std::uint32_t discards = 0U;
  std::uint32_t invalidations = 0U;
};

class FakeCritical final : public thingdaq::dma::CriticalSection {
 public:
  std::uint32_t enter() override {
    const std::uint32_t token = depth;
    ++depth;
    ++enters;
    return token;
  }

  void exit(std::uint32_t token) override {
    if (depth == 0U || token + 1U != depth) {
      balanced = false;
      return;
    }
    --depth;
    ++exits;
  }

  std::uint32_t depth = 0U;
  std::uint32_t enters = 0U;
  std::uint32_t exits = 0U;
  bool balanced = true;
};

struct JoinFixture {
  join::PairedRawStorage storage{};
  join::PairedOverflowSink overflow{};
  FakeCache cache{};
  FakeCritical critical{};
  join::DualBankCaptureRing ring{storage, overflow, cache, critical};
};

}  // namespace thingdaq::test
