#pragma once

#include <cassert>

#include "adc_dma_capture.h"
#include "capture_fixtures.h"
#include "gpio_raw_capture.h"
#include "stream_layout.h"

namespace thingdaq::test {

// Stand in for the target register adapters. All ownership, lookahead,
// overflow destinations and STOP accounting use the production rings.
struct RuntimeAdc final : adc_capture::HardwareCapture {
  using Status = adc_capture::StartStatus;
  FakeCache cache;
  FakeCritical critical;
  adc_capture::PairBufferStorage storage{};
  adc_capture::PairOverflowSink sink{};
  adc_capture::PairCaptureRing ring{storage, sink, cache, critical};
  std::uint32_t epoch = 0U;
  std::uint32_t generation = 0U;
  std::uint32_t partial = 0U;
  bool triggers_live = false;
  bool refuse_stop = false;
  unsigned stop_calls = 0U;
  unsigned live_stop_calls = 0U;

  Status inspectStart(std::uint32_t, std::uint32_t count) override {
    return count == stream_layout::kV3AdcPairs && ring.quiescent()
               ? Status::kOk : Status::kHardwareError;
  }
  Status inspectStart(std::uint32_t) override { return Status::kHardwareError; }
  Status prepare(std::uint32_t) override { return Status::kHardwareError; }
  Status prepare(std::uint32_t id, std::uint32_t count) override {
    epoch = id;
    generation = 0U;
    return ring.prime(id, 0U, 0U, count).ok() ? Status::kOk : Status::kHardwareError;
  }
  void complete() {
    const auto slot = ring.reserveGeneration(epoch, generation);
    assert(slot.ok());
    for (std::uint8_t bank = 0; bank < 2U; ++bank)
      assert(ring.onMajorLoopComplete(bank, epoch, generation, slot.destination).ok());
    ++generation;
  }
  bool stopAtBoundaryBeforeTriggers() override { return true; }
  adc_capture::StopReport stopAfterTriggers() override {
    ++stop_calls;
    if (triggers_live) ++live_stop_calls;
    if (triggers_live || refuse_stop)
      return {adc_capture::OperationStatus::kInvalidStopProgress};
    const auto slot = ring.reserveGeneration(epoch, generation);
    assert(slot.ok());
    const adc_capture::ChannelStopState state{generation, partial, slot.destination};
    return ring.stop({state, state});
  }
  std::size_t serviceOwnership() override { return ring.serviceDiscarded(); }
  adc_capture::Snapshot rawSnapshot() override { return ring.snapshot(); }
  adc_capture::AcquireResult acquireReady() override { return ring.acquireReady(); }
  adc_capture::OperationStatus release(const adc_capture::BufferHandle &h) override {
    return ring.release(h);
  }
};

struct RuntimeGpio8 final : gpio_capture::HardwareCapture {
  using Status = gpio_capture::StartStatus;
  FakeCache cache;
  FakeCritical critical;
  gpio_capture::RawBufferStorage storage{};
  gpio_capture::RawOverflowSink sink{};
  gpio_capture::RawCaptureRing ring{storage, sink, cache, critical};
  std::uint32_t partial = 0U;
  unsigned stop_calls = 0U;

  Status inspectStart() override { return Status::kHardwareError; }
  Status prepare() override { return Status::kHardwareError; }
  Status start() override { return Status::kHardwareError; }
  Status inspectStart(protocol_v2::RateProfile profile) override {
    return (board_profile::indexed(static_cast<std::uint8_t>(profile)) ||
            static_cast<protocol_v3::RateProfile>(profile) ==
                   protocol_v3::RateProfile::kAdc1mhzGpio8mhz ||
            profile == protocol_v2::RateProfile::kAdc1mhzGpio1mhz) && ring.quiescent()
               ? Status::kOk : Status::kHardwareError;
  }
  Status prepare(protocol_v2::RateProfile profile) override {
    return inspectStart(profile) == Status::kOk && ring.prime().ok()
               ? Status::kOk : Status::kHardwareError;
  }
#if THINGDAQ_GPIO4_PACKED
#if THINGDAQ_FLEXIO4
  Status inspectGpio4(protocol_v2::RateProfile profile) override { return inspectStart(profile); }
#endif
  unsigned page = 0;
  Status startGpio4(protocol_v2::RateProfile profile) override {
    page = static_cast<unsigned>(profile);
    return start(profile);
  }
#endif
  Status start(protocol_v2::RateProfile profile) override {
    return inspectStart(profile) == Status::kOk &&
                   ring.prime(profile == protocol_v2::RateProfile::kAdc1mhzGpio1mhz
                                  ? protocol_v1::kGpioSamplesPerFrame
                                  : stream_layout::kV3Gpio8Samples).ok()
               ? Status::kOk : Status::kHardwareError;
  }
  void complete() { assert(ring.onMajorLoopComplete().ok()); }
  gpio_capture::StopReport stopAfterTriggers() override {
    ++stop_calls;
    return stop();
  }
  gpio_capture::StopReport stop() override { return ring.stop(partial); }
  gpio_capture::Snapshot rawSnapshot() override {
    auto result = ring.snapshot();
#if THINGDAQ_GPIO4_PACKED
    if (page) {
      result.progress.capture_root_hz = THINGDAQ_FLEXIO4 ? 96000000U : 24000000U;
      result.progress.capture_compare = THINGDAQ_FLEXIO4 ? 0xf01U : 1U;
      result.progress.shifter_overflows = 11U;
      result.progress.descriptor_errors = 13U;
    }
#endif
    return result;
  }
  gpio_capture::AcquireResult acquireReady() override { return ring.acquireReady(); }
  gpio_capture::OperationStatus release(const gpio_capture::BufferHandle &h) override {
    return ring.release(h);
  }
};

struct RuntimeGpio16 final : gpio_join::HardwareCapture, JoinFixture {
  using Status = gpio_join::StartStatus;
  using Rate = protocol_v2::RateProfile;
  std::uint32_t epoch = 0U;
  std::uint32_t generation = 0U;
  std::uint32_t partial = 0U;
  unsigned stop_calls = 0U;

  Status inspectStart(std::uint32_t, Rate) override { return Status::kUnsupportedProfile; }
  Status prepare(std::uint32_t, Rate) override { return Status::kUnsupportedProfile; }
  Status start(std::uint32_t, Rate) override { return Status::kUnsupportedProfile; }
  Status inspectStart(std::uint32_t, Rate profile, std::uint32_t count) override {
    return profile == Rate::kAdc1mhzGpio1mhz &&
                   count == stream_layout::kV3Gpio16Samples && ring.quiescent()
               ? Status::kOk : Status::kUnsupportedProfile;
  }
  Status prepare(std::uint32_t id, Rate profile, std::uint32_t count) override {
    return start(id, profile, count);
  }
  Status start(std::uint32_t id, Rate, std::uint32_t count) override {
    epoch = id;
    generation = 0U;
    return ring.prime(id, 8U, 0U, 0U, count).ok() ? Status::kOk : Status::kHardwareError;
  }
  void complete() {
    const auto slot = ring.reserveGeneration(epoch, generation);
    assert(slot.ok());
    for (auto bank : {join::Bank::kAuxiliary, join::Bank::kPrimary})
      assert(ring.onMajorLoopComplete(bank, epoch, generation, slot.destination,
                 slot.first_sample_ticks, stream_layout::kV3Gpio16Samples).ok());
    ++generation;
  }
  join::StopReport stopAfterTriggers(join::StopReason reason) override {
    ++stop_calls;
    return stop(reason);
  }
  join::StopReport stop(join::StopReason reason) override {
    const auto slot = ring.reserveGeneration(epoch, generation);
    assert(slot.ok());
    const join::BankStopState state{
        generation, slot.destination, slot.first_sample_ticks, partial};
    return ring.stop({state, state}, reason);
  }
  std::size_t serviceOwnership() override { return ring.serviceDiscarded(); }
  join::Snapshot rawSnapshot() override { return ring.snapshot(); }
  join::AcquireResult acquireReady() override { return ring.acquireReady(); }
  join::OperationStatus release(const join::BufferHandle &h) override {
    return ring.release(h);
  }
};

}  // namespace thingdaq::test
