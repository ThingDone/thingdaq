#pragma once
#include "gpio_raw_capture.h"

namespace thingdaq::test {
namespace capture = gpio_capture;
namespace constants = protocol_v1;

constexpr std::uint32_t rawWord(std::uint8_t packed,
                                std::uint32_t unrelated = 0U) {
  std::uint32_t word = unrelated & ~thingdaq::board::kGpio2PsrCaptureMask;
  for (std::size_t bit = 0U; bit < 8U; ++bit) {
    if ((packed & (std::uint8_t{1U} << bit)) != 0U) {
      word |= std::uint32_t{1U}
              << thingdaq::board::kGpioMappingsByPackedBit[bit].gpio2_bit;
    }
  }
  return word;
}

class FakeRawSource final : public capture::RawWordSource {
 public:
  struct Batch {
    std::array<std::uint32_t, constants::kGpioSamplesPerFrame> words{};
    std::uint64_t first_sample = 0U;
    std::uint32_t sample_count = 0U;
  };

  bool add(std::uint64_t first_sample, std::uint32_t sample_count,
           const std::uint8_t *samples = nullptr, const std::uint32_t *raw = nullptr) {
    if (batch_count_ >= batches_.size() || sample_count == 0U ||
        sample_count > constants::kGpioSamplesPerFrame) {
      return false;
    }
    Batch &batch = batches_[batch_count_++];
    batch.first_sample = first_sample;
    batch.sample_count = sample_count;
    for (std::size_t index = 0U; index < sample_count; ++index) {
      const std::uint64_t sample = first_sample + index;
      batch.words[index] = raw ? raw[index] : rawWord(
          samples ? samples[index] : static_cast<std::uint8_t>(sample & 0xFFU),
          static_cast<std::uint32_t>(0xA5A00000U ^ sample));
    }
    return true;
  }

  capture::AcquireResult acquireReady() override {
    capture::AcquireResult result{};
    if (outstanding_ || next_batch_ >= batch_count_) {
      result.status = capture::OperationStatus::kNoReadyBuffer;
      return result;
    }
    Batch &batch = batches_[next_batch_];
    outstanding_ = true;
    result.handle.words = batch.words.data();
    result.handle.first_sample = batch.first_sample;
    result.handle.sample_count = batch.sample_count;
    result.handle.lease = static_cast<std::uint32_t>(next_batch_ + 1U);
    result.handle.buffer_index =
        static_cast<std::uint8_t>(next_batch_ %
                                  thingdaq::board::kGpioRawDmaRingDepth);
    result.status = capture::OperationStatus::kOk;
    return result;
  }

  capture::OperationStatus release(
      const capture::BufferHandle &handle) override {
    if (!outstanding_ || next_batch_ >= batch_count_) {
      return capture::OperationStatus::kInvalidHandle;
    }
    const Batch &batch = batches_[next_batch_];
    if (handle.words != batch.words.data() ||
        handle.lease != static_cast<std::uint32_t>(next_batch_ + 1U)) {
      return capture::OperationStatus::kInvalidHandle;
    }
    outstanding_ = false;
    ++next_batch_;
    return capture::OperationStatus::kOk;
  }

  std::size_t remaining() const { return batch_count_ - next_batch_; }

 private:
  std::array<Batch, 12U> batches_{};
  std::size_t batch_count_ = 0U;
  std::size_t next_batch_ = 0U;
  bool outstanding_ = false;
};

}  // namespace thingdaq::test
