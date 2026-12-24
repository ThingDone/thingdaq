#include <algorithm>
#include <array>
#include <cassert>
#include <cstddef>
#include <cstdint>
#include <functional>
#include <iostream>
#include <limits>
#include <string>
#include <utility>
#include <vector>

#include "firmware_identity.h"
#include "firmware_runtime.h"
#include "raw_run_settings.h"
#include "v3_ring_capture.h"

namespace {

namespace app = thingdaq::runtime;
namespace acquisition = thingdaq::acquisition;
namespace adc = thingdaq::adc;
namespace adc_capture = thingdaq::adc_capture;
namespace adc_packer = thingdaq::adc_packer;
namespace adc_trigger = thingdaq::adc_trigger;
namespace benchmark = thingdaq::benchmark;
namespace board = thingdaq::board;
namespace constants = thingdaq::protocol_v1;
namespace control = thingdaq::control;
namespace gpio_clock = thingdaq::gpio_clock;
namespace gpio_capture = thingdaq::gpio_capture;
namespace gpio_packer = thingdaq::gpio_packer;
namespace identity = thingdaq::identity;
namespace packet = thingdaq::packet;
namespace synthetic = thingdaq::synthetic;
namespace usb = thingdaq::usb;
namespace wire = thingdaq::protocol;

int failures = 0;

void expect(bool condition, const std::string &message) {
  if (!condition) {
    std::cerr << "FAIL: " << message << '\n';
    ++failures;
  }
}

template <std::size_t Capacity>
std::vector<std::uint8_t> bytes(const wire::FixedFrame<Capacity> &frame) {
  return {frame.data(), frame.data() + frame.size()};
}

void append(std::vector<std::uint8_t> &destination,
            const std::vector<std::uint8_t> &source) {
  destination.insert(destination.end(), source.begin(), source.end());
}

wire::CommandFrame emptyRequest(constants::FrameKind kind,
                                std::uint32_t request_id) {
  wire::FrameFields fields{};
  fields.kind = kind;
  fields.request_id = request_id;
  wire::CommandFrame frame{};
  expect(wire::encodeFrame(fields, {}, frame).ok(),
         "encode empty request");
  return frame;
}

wire::CommandFrame configureRequest(
    std::uint32_t request_id,
    constants::ChecksumAlgorithm checksum_algorithm =
        constants::ChecksumAlgorithm::kAdler32) {
  std::array<std::uint8_t, constants::kConfigureRequestPayloadSize> payload{};
  payload[constants::kConfigureRequestStreamMaskOffset] =
      static_cast<std::uint8_t>(constants::StreamMask::kAdc) |
      static_cast<std::uint8_t>(constants::StreamMask::kGpio);
  payload[constants::kConfigureRequestSourceOffset] =
      static_cast<std::uint8_t>(constants::Source::kSynthetic);
  payload[constants::kConfigureRequestDataChecksumAlgorithmOffset] =
      static_cast<std::uint8_t>(checksum_algorithm);
  expect(wire::storeU32(
             {payload.data(), payload.size()},
             constants::kConfigureRequestDataFrameBytesOffset,
             static_cast<std::uint32_t>(constants::kDataFrameBytes)),
         "encode dual-stream synthetic configuration");
  wire::FrameFields fields{};
  fields.kind = constants::FrameKind::kConfigureRequest;
  fields.request_id = request_id;
  wire::CommandFrame frame{};
  expect(wire::encodeFrame(fields, {payload.data(), payload.size()}, frame)
             .ok(),
         "encode CONFIGURE request");
  return frame;
}

wire::CommandFrame physicalAdcConfigureRequest(
    std::uint32_t request_id,
    constants::ChecksumAlgorithm checksum_algorithm =
        constants::ChecksumAlgorithm::kAdler32) {
  std::array<std::uint8_t, constants::kConfigureRequestPayloadSize> payload{};
  payload[constants::kConfigureRequestStreamMaskOffset] =
      static_cast<std::uint8_t>(constants::StreamMask::kAdc);
  payload[constants::kConfigureRequestSourceOffset] =
      static_cast<std::uint8_t>(constants::Source::kHardware);
  payload[constants::kConfigureRequestDataChecksumAlgorithmOffset] =
      static_cast<std::uint8_t>(checksum_algorithm);
  expect(wire::storeU32(
             {payload.data(), payload.size()},
             constants::kConfigureRequestDataFrameBytesOffset,
             static_cast<std::uint32_t>(constants::kDataFrameBytes)),
         "encode physical ADC configuration");
  wire::FrameFields fields{};
  fields.kind = constants::FrameKind::kConfigureRequest;
  fields.request_id = request_id;
  wire::CommandFrame frame{};
  expect(wire::encodeFrame(fields, {payload.data(), payload.size()}, frame)
             .ok(),
         "encode physical ADC CONFIGURE request");
  return frame;
}

wire::CommandFrame pingRequest(std::uint32_t request_id,
                               std::uint64_t nonce) {
  std::array<std::uint8_t, constants::kPingRequestPayloadSize> payload{};
  expect(wire::storeU64({payload.data(), payload.size()},
                        constants::kPingRequestNonceOffset, nonce),
         "encode PING nonce");
  wire::FrameFields fields{};
  fields.kind = constants::FrameKind::kPingRequest;
  fields.request_id = request_id;
  wire::CommandFrame frame{};
  expect(wire::encodeFrame(fields, {payload.data(), payload.size()}, frame)
             .ok(),
         "encode PING request");
  return frame;
}

wire::CommandFrame checksumBenchmarkRequest(std::uint32_t request_id) {
  std::array<std::uint8_t,
             constants::kChecksumBenchmarkRequestPayloadSize>
      payload{};
  payload[constants::kChecksumBenchmarkRequestChecksumAlgorithmOffset] =
      static_cast<std::uint8_t>(constants::ChecksumAlgorithm::kAdler32);
  payload[constants::kChecksumBenchmarkRequestVectorOffset] =
      static_cast<std::uint8_t>(constants::BenchmarkVector::kBuffer64);
  payload[constants::kChecksumBenchmarkRequestMemoryRegionOffset] =
      static_cast<std::uint8_t>(
          constants::BenchmarkMemoryRegion::kDtcmPacket);
  payload[constants::kChecksumBenchmarkRequestCacheStateOffset] =
      static_cast<std::uint8_t>(
          constants::BenchmarkCacheState::kHotOrNative);
  expect(wire::storeU16(
             {payload.data(), payload.size()},
             constants::kChecksumBenchmarkRequestBatchCountOffset, 1U) &&
             wire::storeU16(
                 {payload.data(), payload.size()},
                 constants::kChecksumBenchmarkRequestIterationsPerBatchOffset,
                 1U),
         "encode benchmark repetition counts");
  wire::FrameFields fields{};
  fields.kind = constants::FrameKind::kChecksumBenchmarkRequest;
  fields.request_id = request_id;
  wire::CommandFrame frame{};
  expect(wire::encodeFrame(fields, {payload.data(), payload.size()}, frame)
             .ok(),
         "encode CHECKSUM_BENCHMARK request");
  return frame;
}

wire::CommandFrame gpioClockDiagnosticRequest(std::uint32_t request_id,
                                              std::uint32_t rate_hz,
                                              std::uint16_t event_count) {
  std::array<std::uint8_t,
             constants::kGpioClockDiagnosticRequestPayloadSize>
      payload{};
  expect(wire::storeU32(
             {payload.data(), payload.size()},
             constants::kGpioClockDiagnosticRequestRateHzOffset, rate_hz) &&
             wire::storeU16(
                 {payload.data(), payload.size()},
                 constants::kGpioClockDiagnosticRequestEventCountOffset,
                 event_count),
         "encode GPIO clock diagnostic window");
  wire::FrameFields fields{};
  fields.kind = constants::FrameKind::kGpioClockDiagnosticRequest;
  fields.request_id = request_id;
  wire::CommandFrame frame{};
  expect(wire::encodeFrame(fields, {payload.data(), payload.size()}, frame)
             .ok(),
         "encode GPIO_CLOCK_DIAGNOSTIC request");
  return frame;
}

class FakeCdcStream final : public usb::CdcByteStream {
 public:
  bool session_open = true;
  bool closing = false;
  usb::SessionRunSummary final_run{};
  bool recoveryPending() override { return closing; }
  void finishRecovery(const usb::SessionRunSummary &summary) override {
    final_run = summary;
    closing = false;
  }
  bool sessionOpen() const override { return session_open; }
  usb::IoCount available() override {
    const std::size_t remaining = input_.size() - input_offset_;
    const std::size_t bounded =
        std::min(remaining,
                 static_cast<std::size_t>(
                     std::numeric_limits<usb::IoCount>::max()));
    return static_cast<usb::IoCount>(bounded);
  }

  usb::IoCount read(std::uint8_t *destination,
                    std::size_t capacity) override {
    const std::size_t remaining = input_.size() - input_offset_;
    ++read_calls;
    largest_read_request = std::max(largest_read_request, capacity);
    const std::size_t count = std::min({remaining, capacity, max_read_size});
    std::copy_n(input_.data() + input_offset_, count, destination);
    input_offset_ += count;
    return static_cast<usb::IoCount>(count);
  }

  usb::IoCount availableForWrite() override {
    return static_cast<usb::IoCount>(available_write_size);
  }

  usb::IoCount write(const std::uint8_t *source, std::size_t size) override {
    ++write_calls;
    largest_write_request = std::max(largest_write_request, size);
    const std::size_t count = std::min(size, max_write_size);
    output.insert(output.end(), source, source + count);
    return static_cast<usb::IoCount>(count);
  }

  void appendInput(const wire::CommandFrame &frame) {
    append(input_, bytes(frame));
  }

  bool inputEmpty() const { return input_offset_ == input_.size(); }

  std::size_t read_calls = 0, write_calls = 0;
  std::size_t largest_read_request = 0, largest_write_request = 0;
  std::size_t max_read_size = 13U;
  std::size_t available_write_size =
      static_cast<std::size_t>(std::numeric_limits<usb::IoCount>::max());
  std::size_t max_write_size = 11U;
  std::vector<std::uint8_t> output{};

 private:
  std::vector<std::uint8_t> input_{};
  std::size_t input_offset_ = 0U;
};

class FakeTickClock final : public synthetic::TickClock {
 public:
  std::uint64_t nowTicks() override { return ticks; }

  std::uint64_t ticks = 0U;
};

class FakeBenchmarkPlatform final : public benchmark::Platform {
 public:
  bool beginCycleCounter(std::uint32_t &frequency_hz) override {
    frequency_hz = constants::kChecksumBenchmarkCycleCounterHz;
    pair_count_ = 0U;
    pair_open_ = false;
    return true;
  }

  std::uint32_t readCycles() override {
    if (!pair_open_) {
      pair_open_ = true;
      return cycles_;
    }
    cycles_ += pair_count_ <
                       constants::kChecksumBenchmarkTimerCalibrationSamples
                   ? 4U
                   : 104U;
    ++pair_count_;
    pair_open_ = false;
    return cycles_;
  }

  std::uint32_t enterCritical() override {
    ++critical_entries;
    return 0U;
  }
  void exitCritical(std::uint32_t) override { ++critical_exits; }
  void flushDelete(void *, std::size_t) override {}
  void invalidate(void *, std::size_t) override {}

  std::uint32_t critical_entries = 0U;
  std::uint32_t critical_exits = 0U;

 private:
  std::uint32_t cycles_ = 0U;
  std::uint32_t pair_count_ = 0U;
  bool pair_open_ = false;
};

class FakeGpioClockPlatform final : public gpio_clock::Platform {
 public:
  bool execute(const gpio_clock::Plan &plan,
               wire::GpioClockDiagnosticResponse &snapshot) override {
    ++calls;
    observed = plan;
    snapshot.dwt_counter_hz = constants::kGpioClockDwtHz;
    snapshot.dwt_elapsed_cycles = plan.measurement_cycles;
    snapshot.tcd_biter = plan.tcd_major_count;
    snapshot.tcd_citer_final = static_cast<std::uint16_t>(
        plan.tcd_major_count - plan.requested_event_count);
    snapshot.dma_sample_count = plan.requested_event_count;
    snapshot.pit_channel = board::kGpioPitChannel;
    snapshot.xbar_input = board::kGpioXbarInput;
    snapshot.xbar_output = board::kGpioXbarOutput;
    snapshot.edma_channel = board::kGpioEdmaChannel;
    snapshot.dmamux_source = board::kGpioDmamuxSource;
    snapshot.edma_priority = board::kGpioEdmaPriority;
    snapshot.tcd_nbytes = sizeof(std::uint32_t);
    return true;
  }

  std::uint32_t calls = 0U;
  gpio_clock::Plan observed{};
};

class ReadyAdcPlatform final : public adc::Platform {
 public:
  adc::PrepareStatus prepareConverter(
      const board::AdcConverterConfiguration &,
      const adc::Settings &) override {
    return adc::PrepareStatus::kOk;
  }
  bool beginCycleCounter(std::uint32_t &frequency_hz) override {
    frequency_hz = thingdaq::input_experiment::kCpuHz;
    return true;
  }
  std::uint32_t readCycles() override {
    const std::uint32_t value = cycles;
    cycles += 100U;
    return value;
  }
  bool startCalibration(
      const board::AdcConverterConfiguration &) override {
    return true;
  }
  bool calibrationActive(
      const board::AdcConverterConfiguration &) override {
    return false;
  }
  bool calibrationFailed(
      const board::AdcConverterConfiguration &) override {
    return false;
  }
  bool verifyConverter(const board::AdcConverterConfiguration &,
                       const adc::Settings &) override {
    return true;
  }
  void abortCalibration(
      const board::AdcConverterConfiguration &) override {}

 private:
  std::uint32_t cycles = 0U;
};

class LifecycleTriggerPlatform final : public adc_trigger::Platform {
 public:
  explicit LifecycleTriggerPlatform(std::vector<std::string> &operations)
      : operations_(operations) {}

  adc_trigger::ConfigureResult configureStopped() override {
    adc_trigger::ConfigureResult result{};
    result.configuration_flags = adc_trigger::kStoppedConfigurationFlags;
    return result;
  }
  bool beginCycleCounter(std::uint32_t &frequency_hz) override {
    frequency_hz = thingdaq::input_experiment::kCpuHz;
    return true;
  }
  std::uint32_t readCycles() override {
    const std::uint32_t value = cycles_;
    cycles_ += 100U;
    return value;
  }
  bool armFromStopped(bool completion_diagnostic) override {
    operations_.push_back(completion_diagnostic ? "diagnostic_arm"
                                                : "trigger_arm");
    if (trigger_hook) trigger_hook(true);
    return arm_ok;
  }
  std::array<std::uint32_t, 2U> completionCounts() override {
    return {1U, 1U};
  }
  std::array<std::uint32_t, 2U> firstCompletionCycles() override {
    return {100U, 100U + thingdaq::input_experiment::scaleDwt(
                            constants::kAdcCompletionExpectedDwtCycles)};
  }
  std::uint32_t triggerErrorFlags() override { return 0U; }
  std::uint32_t triggerErrorCount() override { return 0U; }
  bool stop() override {
    operations_.push_back("trigger_stop");
    if (stop_ok && trigger_hook) trigger_hook(false);
    return stop_ok;
  }
  adc_trigger::HardwareEvidence evidence() override { return {}; }

  std::function<void(bool)> trigger_hook{};
  bool arm_ok = true;
  bool stop_ok = true;

 private:
  std::vector<std::string> &operations_;
  std::uint32_t cycles_ = 0U;
};

class LifecycleAdcCapture final : public adc_capture::HardwareCapture {
 public:
  using InspectHook = void (*)(void *context);

  explicit LifecycleAdcCapture(std::vector<std::string> &operations)
      : operations_(operations) {}

  adc_capture::StartStatus inspectStart(std::uint32_t epoch) override {
    ++inspect_calls;
    if (inspect_hook != nullptr) {
      InspectHook hook = inspect_hook;
      inspect_hook = nullptr;
      hook(inspect_hook_context);
    }
    if (inspect_status != adc_capture::StartStatus::kOk) {
      return inspect_status;
    }
    return epoch != 0U && snapshot_.quiescent
               ? adc_capture::StartStatus::kOk
               : adc_capture::StartStatus::kNotQuiescent;
  }

  adc_capture::StartStatus prepare(std::uint32_t epoch) override {
    if (inspectStart(epoch) != adc_capture::StartStatus::kOk) {
      return adc_capture::StartStatus::kNotQuiescent;
    }
    operations_.push_back("dma_prepare");
    if (prepare_status != adc_capture::StartStatus::kOk) {
      return prepare_status;
    }
    epoch_ = epoch;
    snapshot_.progress = {};
    snapshot_.epoch = epoch;
    snapshot_.running = true;
    snapshot_.quiescent = false;
    snapshot_.hardware_prepared = true;
    snapshot_.faulted = false;
    return adc_capture::StartStatus::kOk;
  }

  adc_capture::StopReport stopAfterTriggers() override {
    operations_.push_back("dma_stop");
    adc_capture::StopReport report{};
    if (!snapshot_.running) {
      return report;
    }
    snapshot_.running = false;
    snapshot_.hardware_prepared = false;
    snapshot_.quiescent = !ready_ && !leased_;
    report.status = adc_capture::OperationStatus::kOk;
    report.ready_buffers_to_drain = ready_ ? 1U : 0U;
    return report;
  }

  bool stopAtBoundaryBeforeTriggers() override {
    operations_.push_back("dma_boundary_stop");
    return !snapshot_.faulted;
  }

  std::size_t serviceOwnership() override { return 0U; }

  adc_capture::AcquireResult acquireReady() override {
    if (!ready_ || leased_) {
      return {};
    }
    leased_ = true;
    snapshot_.ready_depth = 0U;
    snapshot_.reading_depth = 1U;
    ++snapshot_.progress.buffers_acquired;
    snapshot_.progress.pairs_delivered += constants::kAdcPairsPerFrame;
    adc_capture::BufferHandle handle{};
    handle.pairs = buffer_.pairs.data();
    handle.first_pair = first_pair_;
    handle.pair_count = constants::kAdcPairsPerFrame;
    handle.epoch = epoch_;
    handle.lease = lease_;
    handle.buffer_index = 0U;
    return {adc_capture::OperationStatus::kOk, handle};
  }

  adc_capture::OperationStatus release(
      const adc_capture::BufferHandle &handle) override {
    if (!leased_ || handle.pairs != buffer_.pairs.data() ||
        handle.epoch != epoch_ || handle.lease != lease_) {
      return adc_capture::OperationStatus::kInvalidHandle;
    }
    leased_ = false;
    ready_ = false;
    snapshot_.reading_depth = 0U;
    ++snapshot_.progress.buffers_released;
    snapshot_.quiescent = !snapshot_.running;
    return adc_capture::OperationStatus::kOk;
  }

  adc_capture::Snapshot rawSnapshot() override { return snapshot_; }

  void publish(std::uint64_t first_pair) {
    first_pair_ = first_pair;
    ++lease_;
    if (lease_ == 0U) {
      ++lease_;
    }
    for (std::size_t pair = 0U; pair < buffer_.pairs.size(); ++pair) {
      buffer_.pairs[pair].adc0 =
          static_cast<std::uint16_t>(pair & 0x0FFFU);
      buffer_.pairs[pair].adc1 =
          static_cast<std::uint16_t>((pair + 1U) & 0x0FFFU);
    }
    ready_ = true;
    snapshot_.quiescent = false;
    snapshot_.ready_depth = 1U;
    snapshot_.progress.ready_high_water = 1U;
    ++snapshot_.progress.channel_major_loops[0];
    ++snapshot_.progress.channel_major_loops[1];
    snapshot_.progress.channel_results[0] += constants::kAdcPairsPerFrame;
    snapshot_.progress.channel_results[1] += constants::kAdcPairsPerFrame;
    ++snapshot_.progress.paired_major_loops;
    ++snapshot_.progress.buffers_completed;
    snapshot_.progress.pairs_captured += constants::kAdcPairsPerFrame;
  }

  void fault() { snapshot_.faulted = true; }

  adc_capture::StartStatus inspect_status =
      adc_capture::StartStatus::kOk;
  adc_capture::StartStatus prepare_status =
      adc_capture::StartStatus::kOk;
  InspectHook inspect_hook = nullptr;
  void *inspect_hook_context = nullptr;
  std::uint32_t inspect_calls = 0U;

 private:
  std::vector<std::string> &operations_;
  adc_capture::PairBuffer buffer_{};
  adc_capture::Snapshot snapshot_{};
  std::uint64_t first_pair_ = 0U;
  std::uint32_t epoch_ = 0U;
  std::uint32_t lease_ = 0U;
  bool ready_ = false;
  bool leased_ = false;
};

class LifecycleGpioCapture final : public gpio_capture::HardwareCapture {
 public:
  using InspectHook = void (*)(void *context);

  explicit LifecycleGpioCapture(std::vector<std::string> &operations)
      : operations_(operations) {}

  // Use the compiled GPIO default for both legacy and fixed-rate fixtures.
  gpio_capture::StartStatus inspectStart(thingdaq::protocol_v2::RateProfile profile) override {
    return profile == control::kPhysicalGpioConfiguration.rate_profile
               ? inspectStart() : gpio_capture::StartStatus::kHardwareError;
  }

  gpio_capture::StartStatus prepare(thingdaq::protocol_v2::RateProfile profile) override {
    return profile == control::kPhysicalGpioConfiguration.rate_profile
               ? prepare() : gpio_capture::StartStatus::kHardwareError;
  }

  gpio_capture::StartStatus inspectStart() override {
    ++inspect_calls;
    if (inspect_hook != nullptr) {
      InspectHook hook = inspect_hook;
      inspect_hook = nullptr;
      hook(inspect_hook_context);
    }
    if (inspect_status != gpio_capture::StartStatus::kOk) {
      return inspect_status;
    }
    return snapshot_.quiescent ? gpio_capture::StartStatus::kOk
                               : gpio_capture::StartStatus::kNotQuiescent;
  }

  gpio_capture::StartStatus prepare() override {
    operations_.push_back("gpio_dma_prepare");
    if (prepare_status != gpio_capture::StartStatus::kOk) {
      return prepare_status;
    }
    if (!snapshot_.quiescent) {
      return gpio_capture::StartStatus::kNotQuiescent;
    }
    snapshot_.progress = {};
    snapshot_.running = true;
    snapshot_.quiescent = false;
    snapshot_.hardware_prepared = true;
    snapshot_.faulted = false;
    return gpio_capture::StartStatus::kOk;
  }

  gpio_capture::StartStatus start() override {
    const gpio_capture::StartStatus prepared = prepare();
    if (prepared == gpio_capture::StartStatus::kOk) {
      operations_.push_back("gpio_trigger_start");
    }
    return prepared;
  }

  gpio_capture::StopReport stopAfterTriggers() override {
    operations_.push_back("gpio_dma_stop");
    if (refuse_stop) return {};
    return finishStop();
  }

  gpio_capture::StopReport stop() override {
    operations_.push_back("gpio_boundary_stop");
    return finishStop();
  }

  gpio_capture::AcquireResult acquireReady() override {
    if (!ready_ || leased_) {
      return {};
    }
    leased_ = true;
    snapshot_.ready_depth = 0U;
    snapshot_.packing_depth = 1U;
    ++snapshot_.progress.buffers_acquired;
    snapshot_.progress.samples_delivered += constants::kGpioSamplesPerFrame;
    gpio_capture::BufferHandle handle{};
    handle.words = buffer_.words.data();
    handle.first_sample = first_sample_;
    handle.sample_count = constants::kGpioSamplesPerFrame;
    handle.lease = lease_;
    handle.buffer_index = 0U;
    return {gpio_capture::OperationStatus::kOk, handle};
  }

  gpio_capture::OperationStatus release(
      const gpio_capture::BufferHandle &handle) override {
    if (!leased_ || handle.words != buffer_.words.data() ||
        handle.lease != lease_) {
      return gpio_capture::OperationStatus::kInvalidHandle;
    }
    leased_ = false;
    ready_ = false;
    snapshot_.packing_depth = 0U;
    ++snapshot_.progress.buffers_released;
    snapshot_.quiescent = !snapshot_.running;
    return gpio_capture::OperationStatus::kOk;
  }

  gpio_capture::Snapshot rawSnapshot() override { return snapshot_; }

  void publish(std::uint64_t first_sample) {
    first_sample_ = first_sample;
    ++lease_;
    if (lease_ == 0U) {
      ++lease_;
    }
    for (std::size_t sample = 0U; sample < buffer_.words.size(); ++sample) {
      const std::uint8_t logical = static_cast<std::uint8_t>(sample);
      std::uint32_t raw = 0U;
      for (std::size_t bit = 0U;
           bit < board::countOf(board::kGpioMappingsByPackedBit); ++bit) {
        if ((logical & static_cast<std::uint8_t>(1U << bit)) != 0U) {
          raw |= std::uint32_t{1U}
                 << board::kGpioMappingsByPackedBit[bit].gpio2_bit;
        }
      }
      buffer_.words[sample] = raw;
    }
    ready_ = true;
    snapshot_.quiescent = false;
    snapshot_.ready_depth = 1U;
    snapshot_.progress.ready_high_water = 1U;
    ++snapshot_.progress.major_loops_completed;
    ++snapshot_.progress.buffers_completed;
    snapshot_.progress.samples_captured += constants::kGpioSamplesPerFrame;
  }

  void fault() { snapshot_.faulted = true; }

  gpio_capture::StartStatus prepare_status =
      gpio_capture::StartStatus::kOk;
  bool refuse_stop = false;
  gpio_capture::StartStatus inspect_status =
      gpio_capture::StartStatus::kOk;
  InspectHook inspect_hook = nullptr;
  void *inspect_hook_context = nullptr;
  std::uint32_t inspect_calls = 0U;

 private:
  gpio_capture::StopReport finishStop() {
    gpio_capture::StopReport report{};
    if (!snapshot_.running && !snapshot_.hardware_prepared) {
      return report;
    }
    snapshot_.running = false;
    snapshot_.hardware_prepared = false;
    snapshot_.quiescent = !ready_ && !leased_;
    report.status = gpio_capture::OperationStatus::kOk;
    report.ready_buffers_to_drain = ready_ ? 1U : 0U;
    report.packing_buffers_to_release = leased_ ? 1U : 0U;
    return report;
  }

  std::vector<std::string> &operations_;
  gpio_capture::RawBuffer buffer_{};
  gpio_capture::Snapshot snapshot_{};
  std::uint64_t first_sample_ = 0U;
  std::uint32_t lease_ = 0U;
  bool ready_ = false;
  bool leased_ = false;
};

class AuditGpioCapture final : public thingdaq::gpio_capture::HardwareCapture {
 public:
  thingdaq::gpio_capture::StartStatus inspectStart() override {
    ++inspect_calls;
    return inspect_status;
  }
  thingdaq::gpio_capture::StartStatus prepare() override {
    return inspect_status;
  }
  thingdaq::gpio_capture::StartStatus start() override {
    return inspect_status;
  }
  thingdaq::gpio_capture::StopReport stopAfterTriggers() override {
    return {};
  }
  thingdaq::gpio_capture::StopReport stop() override { return {}; }
  thingdaq::gpio_capture::AcquireResult acquireReady() override {
    return {};
  }
  thingdaq::gpio_capture::OperationStatus release(
      const thingdaq::gpio_capture::BufferHandle &) override {
    return thingdaq::gpio_capture::OperationStatus::kInvalidHandle;
  }
  thingdaq::gpio_capture::Snapshot rawSnapshot() override {
    return snapshot;
  }

  thingdaq::gpio_capture::StartStatus inspect_status =
      thingdaq::gpio_capture::StartStatus::kOk;
  thingdaq::gpio_capture::Snapshot snapshot{};
  std::uint32_t inspect_calls = 0U;
};

struct CombinedControllerFixture {
  packet::OwnedPacketBufferStorage packet_storage{};
  packet::PacketBufferPipeline packet_pipeline{packet_storage};
  thingdaq::stats::Statistics statistics{};
  std::vector<std::string> operations{};
  ReadyAdcPlatform adc_platform{};
  adc::Initializer adc_initializer{adc_platform};
  LifecycleTriggerPlatform trigger_platform{operations};
  adc_trigger::Scheduler trigger_scheduler{trigger_platform};
  LifecycleAdcCapture adc_capture{operations};
  adc_packer::AdcFramePacker adc_frame_packer{adc_capture};
  LifecycleGpioCapture gpio_capture{operations};
  gpio_packer::PackedBufferStorage gpio_storage{};
  gpio_packer::GpioBatchPacker gpio_frame_packer{gpio_capture,
                                                 gpio_storage};
  thingdaq::test::FakeSchedulePlatform rate_platform;
  thingdaq::variable_rate::Scheduler rates{rate_platform};
  acquisition::Controller controller{
      statistics,       packet_pipeline,   &gpio_capture,
      &gpio_frame_packer, &adc_initializer, &trigger_scheduler,
      &adc_capture,     &adc_frame_packer,
      thingdaq::input_experiment::kReleaseFixed1MHz ? &rates : nullptr};
};

wire::Configuration combinedPhysicalConfiguration() {
  wire::Configuration configuration = control::kPhysicalAdcConfiguration;
  configuration.stream_mask =
      static_cast<std::uint8_t>(constants::StreamMask::kAdc) |
      static_cast<std::uint8_t>(constants::StreamMask::kGpio);
  return configuration;
}

struct AdcPackerHookContext {
  adc_packer::AdcFramePacker *packer = nullptr;
  packet::PacketBufferPipeline *pipeline = nullptr;
  adc_packer::OperationStatus status =
      adc_packer::OperationStatus::kNotRunning;
  std::uint32_t run_id = 0U;
};

void startAdcPackerDuringInspection(void *opaque) {
  auto &context = *static_cast<AdcPackerHookContext *>(opaque);
  context.status = context.packer->startRun(
      context.run_id, constants::kDefaultChecksumAlgorithm,
      *context.pipeline, 111U);
}

struct GpioPackerHookContext {
  gpio_packer::GpioBatchPacker *packer = nullptr;
  packet::PacketBufferPipeline *pipeline = nullptr;
  gpio_packer::OperationStatus status =
      gpio_packer::OperationStatus::kNotRunning;
  std::uint32_t run_id = 0U;
};

void startGpioPackerDuringInspection(void *opaque) {
  auto &context = *static_cast<GpioPackerHookContext *>(opaque);
  context.status = context.packer->startRun(
      context.run_id, constants::kDefaultChecksumAlgorithm,
      *context.pipeline, 111U);
}

struct DrainResult {
  bool quiescent = false;
  bool saw_start = false;
  bool saw_stop = false;
  bool packet_started = false;
  bool packet_stopped = false;
  std::size_t stop_ready_frames = 0U;
  std::size_t stop_transmitting_frames = 0U;
};

DrainResult drain(app::FirmwareRuntime &firmware, FakeCdcStream &stream) {
  DrainResult result{};
  for (std::size_t iteration = 0U; iteration < 512U; ++iteration) {
    const usb::TransportSnapshot before = firmware.transportSnapshot();
    const app::LoopReport report = firmware.service();
    const usb::TransportSnapshot after = firmware.transportSnapshot();

    expect(report.receive.bytes_processed <= board::kUsbRxBudgetBytesPerLoop &&
               report.receive.io_calls <= board::kUsbRxCallsPerLoop &&
               report.transmit_before_second_acquisition.bytes_written <=
                   board::kUsbTxBudgetBytesPerVisit &&
               report.transmit_before_second_acquisition.io_calls <=
                   board::kUsbTxCallsPerVisit &&
               report.transmit.bytes_written <=
                   board::kUsbTxBudgetBytesPerVisit &&
               report.transmit.io_calls <= board::kUsbTxCallsPerVisit &&
               report.transmit_before_second_acquisition.bytes_written +
                       report.transmit.bytes_written <=
                   board::kUsbTxBudgetBytesPerLoop &&
               report.transmit_before_second_acquisition.io_calls +
                       report.transmit.io_calls <=
                   board::kUsbTxCallsPerLoop,
           "each cooperative loop respects every USB work budget");
    expect(after.commands_dequeued - before.commands_dequeued <= 1U,
           "each cooperative loop dispatches at most one command");
    expect(!report.internal_error && !report.recovered_to_idle &&
               !report.response_reservation_abandoned,
           "valid requests do not enter internal recovery");
    result.saw_start =
        result.saw_start || report.events.has(control::Event::kStartEpoch);
    result.saw_stop =
        result.saw_stop || report.events.has(control::Event::kStop);
    result.packet_started =
        result.packet_started || report.packet_run_started;
    result.packet_stopped =
        result.packet_stopped || report.packet_production_stopped;
    result.stop_ready_frames =
        std::max(result.stop_ready_frames,
                 report.packet_stop.ready_frames_to_drain);
    result.stop_transmitting_frames =
        std::max(result.stop_transmitting_frames,
                 report.packet_stop.transmitting_frames_to_drain);

    if (stream.inputEmpty() && after.pending_rx_bytes == 0U &&
        after.command_queue_depth == 0U &&
        after.response_queue_depth == 0U &&
        !after.command_awaiting_response &&
        !firmware.hasPendingTransmission()) {
      result.quiescent = true;
      break;
    }
  }
  return result;
}

std::vector<wire::DecodedFrame> decodeOutput(
    const std::vector<std::uint8_t> &output) {
  std::vector<wire::DecodedFrame> frames{};
  std::size_t offset = 0U;
  while (offset < output.size()) {
    const wire::ByteView remaining{output.data() + offset,
                                   output.size() - offset};
    std::uint32_t total_length = 0U;
    if (!wire::loadU32(remaining, constants::kHeaderTotalLengthOffset,
                       total_length) ||
        total_length > remaining.size ||
        total_length < constants::kMinFrameBytes) {
      expect(false, "response stream contains a complete bounded frame");
      break;
    }
    wire::DecodedFrame decoded{};
    expect(wire::decodeFrame(
               {remaining.data, static_cast<std::size_t>(total_length)},
               decoded)
               .ok(),
           "response frame decodes and validates");
    frames.push_back(decoded);
    offset += static_cast<std::size_t>(total_length);
  }
  expect(offset == output.size(), "response stream has no trailing bytes");
  return frames;
}

constants::ErrorCode responseError(const wire::DecodedFrame &frame) {
  std::uint16_t raw = static_cast<std::uint16_t>(
      constants::ErrorCode::kInternalError);
  expect(wire::loadU16(frame.payload,
                       constants::kResponsePrefixErrorCodeOffset, raw),
         "typed response exposes its error code");
  return static_cast<constants::ErrorCode>(raw);
}

std::string buildId(const wire::DecodedFrame &info) {
  const std::uint8_t *field =
      info.payload.data + constants::kInfoResponseBuildIdOffset;
  std::size_t length = 0U;
  while (length < constants::kInfoResponseBuildIdCount &&
         field[length] != 0U) {
    ++length;
  }
  return {reinterpret_cast<const char *>(field), length};
}

void testCompleteControlPlane() {
  FakeCdcStream stream{};
  packet::OwnedPacketBufferStorage packet_storage{};
  FakeTickClock clock{};
  app::FirmwareRuntime firmware{stream, packet_storage, clock};
  constexpr std::uint32_t hardware_serial = 167772150U;
  constexpr std::uint64_t nonce = 0x0123456789ABCDEFULL;

  expect(firmware.state() == constants::DeviceState::kBoot,
         "runtime begins in BOOT before setup");
  expect(firmware.begin(hardware_serial) &&
             firmware.state() == constants::DeviceState::kIdle &&
             firmware.hardwareSerial() == hardware_serial,
         "setup atomically binds the core serial and enters IDLE");
  expect(!firmware.begin(99U) &&
             firmware.hardwareSerial() == hardware_serial,
         "repeated initialization cannot replace hardware identity");

  stream.appendInput(emptyRequest(constants::FrameKind::kInfoRequest, 1U));
  stream.appendInput(configureRequest(2U));
  stream.appendInput(emptyRequest(constants::FrameKind::kStartRequest, 3U));
  const DrainResult started = drain(firmware, stream);
  expect(started.quiescent && started.saw_start && !started.saw_stop &&
             started.packet_started && !started.packet_stopped &&
             firmware.state() == constants::DeviceState::kRunning &&
             firmware.runId() == 1U &&
             firmware.packetSnapshot().run_id == 1U &&
             firmware.packetSnapshot().accepting_frames &&
             firmware.syntheticSnapshot().running &&
             firmware.syntheticSnapshot().mode == synthetic::Mode::kRealtime,
         "INFO-CONFIGURE-START arms the paced synthetic run cooperatively");

  wire::CommandFrame corrupt = pingRequest(90U, 90U);
  corrupt.mutableData()[corrupt.size() - 1U] ^= 0x80U;
  stream.appendInput(corrupt);
  stream.appendInput(
      emptyRequest(constants::FrameKind::kGetStatusRequest, 4U));
  stream.appendInput(pingRequest(5U, nonce));
  stream.appendInput(emptyRequest(constants::FrameKind::kStopRequest, 6U));
  const DrainResult stopped = drain(firmware, stream);
  expect(stopped.quiescent && !stopped.saw_start && stopped.saw_stop &&
             !stopped.packet_started && stopped.packet_stopped &&
             firmware.state() == constants::DeviceState::kIdle &&
             firmware.runId() == 1U &&
             !firmware.packetSnapshot().accepting_frames &&
             !firmware.syntheticSnapshot().running,
         "STATUS-PING-STOP stops synthetic production in clean IDLE");

  stream.appendInput(
      emptyRequest(constants::FrameKind::kResetStatsRequest, 7U));
  stream.appendInput(emptyRequest(constants::FrameKind::kInfoRequest, 8U));
  expect(drain(firmware, stream).quiescent,
         "RESET and INFO run after every prior response is complete");

  const std::vector<wire::DecodedFrame> frames = decodeOutput(stream.output);
  expect(frames.size() == 9U,
         "every valid or identifiable malformed request receives one response");
  if (frames.size() != 9U) {
    return;
  }

  const std::array<constants::FrameKind, 9U> expected_kinds{
      constants::FrameKind::kInfoResponse,
      constants::FrameKind::kConfigureResponse,
      constants::FrameKind::kStartResponse,
      constants::FrameKind::kErrorResponse,
      constants::FrameKind::kGetStatusResponse,
      constants::FrameKind::kPingResponse,
      constants::FrameKind::kStopResponse,
      constants::FrameKind::kResetStatsResponse,
      constants::FrameKind::kInfoResponse,
  };
  const std::array<std::uint32_t, 9U> expected_request_ids{
      1U, 2U, 3U, 90U, 4U, 5U, 6U, 7U, 8U,
  };
  for (std::size_t index = 0U; index < frames.size(); ++index) {
    expect(frames[index].header.kind == expected_kinds[index] &&
               frames[index].header.request_id == expected_request_ids[index],
           "response order, type, and echoed request ID are deterministic");
  }

  const wire::DecodedFrame &info = frames[0];
  std::uint32_t value32 = 0U;
  std::uint16_t value16 = 0U;
  expect(info.payload.data[constants::kInfoResponseProtocolVersionOffset] ==
                 identity::kProtocolVersion &&
             info.payload
                     .data[constants::kInfoResponseFirmwareVersionMajorOffset] ==
                 identity::kFirmwareVersion.major &&
             info.payload
                     .data[constants::kInfoResponseFirmwareVersionMinorOffset] ==
                 identity::kFirmwareVersion.minor &&
             info.payload
                     .data[constants::kInfoResponseFirmwareVersionPatchOffset] ==
                 identity::kFirmwareVersion.patch,
         "INFO exposes protocol and semantic firmware compatibility");
  expect(wire::loadU32(info.payload,
                       constants::kInfoResponseHardwareSerialOffset, value32) &&
             value32 == hardware_serial,
         "INFO exposes the USB chip-derived hardware identity");
  expect(wire::loadU16(info.payload, constants::kInfoResponseBoardIdOffset,
                       value16) &&
             value16 == static_cast<std::uint16_t>(identity::kBoardId) &&
             wire::loadU16(info.payload, constants::kInfoResponseMcuIdOffset,
                           value16) &&
             value16 == static_cast<std::uint16_t>(identity::kMcuId),
         "INFO exposes exact board and MCU identities");
  expect(buildId(info) == std::string(identity::kBuildId.data()),
         "INFO exposes the source-derived stale-image build key");
  expect(info.payload
                 .data[constants::kInfoResponseSupportedStreamMaskOffset] ==
             3U &&
             wire::loadU32(info.payload,
                           constants::kInfoResponseCapabilityBitsOffset,
                           value32) &&
             (value32 & static_cast<std::uint32_t>(
                            constants::Capability::kAdcStream)) != 0U &&
             (value32 & static_cast<std::uint32_t>(
                            constants::Capability::kGpioStream)) != 0U &&
             (value32 & static_cast<std::uint32_t>(
                            constants::Capability::kSyntheticSource)) != 0U &&
             (value32 & static_cast<std::uint32_t>(
                            constants::Capability::kHardwareSource)) != 0U &&
             (value32 & static_cast<std::uint32_t>(
                            constants::Capability::kGpioCaptureDiagnostic)) !=
                 0U &&
             info.payload.data[constants::kInfoResponseSupportedSourceMaskOffset] ==
                 3U,
         "INFO advertises physical GPIO, diagnostics, and synthetic mode");

  const wire::DecodedFrame &rejection = frames[3];
  expect(responseError(rejection) ==
                 constants::ErrorCode::kChecksumMismatch &&
             rejection.payload
                     .data[constants::kErrorResponseRejectedKindOffset] ==
                 static_cast<std::uint8_t>(
                     constants::FrameKind::kPingRequest) &&
             rejection.payload
                     .data[constants::kErrorResponseRejectedVersionOffset] ==
                 identity::kProtocolVersion,
         "bad-checksum requests are rejected explicitly without dispatch");

  const wire::DecodedFrame &status = frames[4];
  expect(status.header.run_id == 1U &&
             status.payload.data[constants::kStatusResponseDeviceStateOffset] ==
                 static_cast<std::uint8_t>(constants::DeviceState::kRunning) &&
             status.payload.data[constants::kStatusResponseStreamMaskOffset] ==
                 3U &&
             status.payload.data[constants::kStatusResponseSourceOffset] ==
                 static_cast<std::uint8_t>(constants::Source::kSynthetic) &&
             wire::loadU32(status.payload,
                           constants::kStatusResponseParserErrorsOffset,
                           value32) &&
             value32 == 1U,
         "RUNNING STATUS projects the synthetic profile and parser recovery");
  std::uint64_t echoed_nonce = 0U;
  expect(wire::loadU64(frames[5].payload,
                       constants::kPingResponseNonceOffset, echoed_nonce) &&
             echoed_nonce == nonce,
         "PING survives the complete receive-dispatch-transmit path");
  expect(frames[8].header.run_id == 1U &&
             frames[8]
                     .payload.data[constants::kInfoResponseDeviceStateOffset] ==
                 static_cast<std::uint8_t>(constants::DeviceState::kIdle),
         "final INFO proves retained run provenance and clean IDLE");

  const thingdaq::stats::Snapshot statistics = firmware.statistics().snapshot();
  const usb::TransportSnapshot transport = firmware.transportSnapshot();
  expect(statistics.generation == 3U &&
             statistics.commands_accepted == 2U &&
             statistics.parser_errors == 0U &&
             statistics.transport_errors == 0U,
         "RESET_STATS clears shared runtime diagnostics then counts itself");
  expect(transport.parser.bad_checksums == 1U &&
             transport.commands_dequeued == 9U &&
             transport.rejected_commands_queued == 1U &&
             transport.responses_completed == 9U &&
             transport.response_reservations_abandoned == 0U,
         "transport lifetime diagnostics account for parser recovery and I/O");
}

void testResetStatsWaitsForOlderControlResponses() {
  FakeCdcStream stream{};
  packet::OwnedPacketBufferStorage packet_storage{};
  FakeTickClock clock{};
  app::FirmwareRuntime firmware{stream, packet_storage, clock};
  expect(firmware.begin(167772151U),
         "RESET ordering runtime completes BOOT");

  stream.max_write_size = 1U;
  stream.appendInput(pingRequest(1U, 0x1122334455667788ULL));
  stream.appendInput(
      emptyRequest(constants::FrameKind::kResetStatsRequest, 2U));
  (void)firmware.service();
  (void)firmware.service();
  expect(firmware.transportSnapshot().response_queue_depth == 2U &&
             firmware.statistics().generation() == 1U,
         "RESET returns BUSY while an older response remains in flight");

  stream.max_write_size = 2048U;
  expect(drain(firmware, stream).quiescent,
         "older response and BUSY RESET response drain in order");
  std::vector<wire::DecodedFrame> frames = decodeOutput(stream.output);
  expect(frames.size() == 2U &&
             frames[0].header.kind == constants::FrameKind::kPingResponse &&
             frames[1].header.kind ==
                 constants::FrameKind::kResetStatsResponse &&
             responseError(frames[1]) == constants::ErrorCode::kBusy &&
             firmware.statistics().generation() == 1U,
         "rejected RESET preserves generation behind an older response");

  stream.appendInput(
      emptyRequest(constants::FrameKind::kResetStatsRequest, 3U));
  expect(drain(firmware, stream).quiescent,
         "quiescent RESET response drains");
  frames = decodeOutput(stream.output);
  expect(frames.size() == 3U &&
             frames[2].header.kind ==
                 constants::FrameKind::kResetStatsResponse &&
             responseError(frames[2]) == constants::ErrorCode::kOk &&
             firmware.statistics().generation() == 2U,
         "quiescent RESET starts one unambiguous response-counter epoch");
}

void testSyntheticDataCountersReachStatus() {
  FakeCdcStream stream{};
  stream.max_write_size = constants::kDataFrameBytes;
  packet::OwnedPacketBufferStorage packet_storage{};
  FakeTickClock clock{};
  app::FirmwareRuntime firmware{stream, packet_storage, clock};
  expect(firmware.begin(1234U), "counter test completes BOOT");

  stream.appendInput(configureRequest(101U));
  stream.appendInput(emptyRequest(constants::FrameKind::kStartRequest, 102U));
  expect(drain(firmware, stream).quiescent,
         "counter test reaches a paced RUNNING epoch");
  stream.output.clear();

  clock.ticks = synthetic::kFrameCoverageTicks;
  expect(drain(firmware, stream).quiescent,
         "one elapsed interval transmits both complete data frames");
  const packet::PipelineSnapshot packet_counters = firmware.packetSnapshot();
  expect(packet_counters.sources[0].frames_transmitted == 1U &&
             packet_counters.sources[1].frames_transmitted == 1U,
         "packet ownership records both transmitted source frames");

  stream.output.clear();
  stream.appendInput(
      emptyRequest(constants::FrameKind::kGetStatusRequest, 103U));
  expect(drain(firmware, stream).quiescent,
         "STATUS is serviced while the paced source waits for its deadline");
  const thingdaq::stats::Snapshot native_counters =
      firmware.statistics().snapshot();
  expect(native_counters.data_path.adc.items_generated ==
                 constants::kAdcPairsPerFrame &&
             native_counters.data_path.adc.items_framed ==
                 constants::kAdcPairsPerFrame &&
             native_counters.data_path.adc.items_emitted ==
                 constants::kAdcPairsPerFrame &&
             native_counters.data_path.adc.items_transmitted ==
                 constants::kAdcPairsPerFrame &&
             native_counters.data_path.gpio.items_generated ==
                 constants::kGpioSamplesPerFrame &&
             native_counters.data_path.gpio.items_emitted ==
                 constants::kGpioSamplesPerFrame &&
             native_counters.data_path.gpio.items_transmitted ==
                 constants::kGpioSamplesPerFrame,
         "on-demand STATUS publication retains every data ownership stage");
  const std::vector<wire::DecodedFrame> frames = decodeOutput(stream.output);
  expect(frames.size() == 1U &&
             frames[0].header.kind ==
                 constants::FrameKind::kGetStatusResponse,
         "counter query emits one typed STATUS response");
  if (frames.size() == 1U) {
    std::uint64_t adc_emitted = 0U;
    std::uint64_t gpio_emitted = 0U;
    std::uint64_t adc_dropped = 1U;
    std::uint64_t gpio_dropped = 1U;
    std::uint64_t adc_generated = 0U;
    std::uint64_t gpio_generated = 0U;
    std::uint64_t adc_payload_transmitted = 0U;
    std::uint64_t gpio_payload_transmitted = 0U;
    std::uint64_t frames_promoted = 0U;
    std::uint64_t payload_transmitted = 0U;
    std::uint16_t command_queue_high_water = 0U;
    std::uint16_t response_queue_high_water = 0U;
    expect(wire::loadU64(
               frames[0].payload,
               constants::kStatusResponseAdcFramesEmittedOffset,
               adc_emitted) &&
               wire::loadU64(
                   frames[0].payload,
                   constants::kStatusResponseGpioFramesEmittedOffset,
                   gpio_emitted) &&
               wire::loadU64(
                   frames[0].payload,
                   constants::kStatusResponseAdcItemsDroppedOffset,
                   adc_dropped) &&
               wire::loadU64(
                   frames[0].payload,
                   constants::kStatusResponseGpioItemsDroppedOffset,
                   gpio_dropped) &&
               wire::loadU64(
                   frames[0].payload,
                   constants::kStatusResponseAdcFramesGeneratedOffset,
                   adc_generated) &&
               wire::loadU64(
                   frames[0].payload,
                   constants::kStatusResponseGpioFramesGeneratedOffset,
                   gpio_generated) &&
               wire::loadU64(
                   frames[0].payload,
                   constants::kStatusResponseAdcPayloadBytesTransmittedOffset,
                   adc_payload_transmitted) &&
               wire::loadU64(
                   frames[0].payload,
                   constants::kStatusResponseGpioPayloadBytesTransmittedOffset,
                   gpio_payload_transmitted) &&
               wire::loadU64(
                   frames[0].payload,
                   constants::kStatusResponsePacketFramesPromotedOffset,
                   frames_promoted) &&
               wire::loadU64(
                   frames[0].payload,
                   constants::kStatusResponseDataPayloadBytesTransmittedOffset,
                   payload_transmitted) &&
               wire::loadU16(
                   frames[0].payload,
                   constants::kStatusResponseUsbCommandQueueHighWaterOffset,
                   command_queue_high_water) &&
               wire::loadU16(
                   frames[0].payload,
                   constants::kStatusResponseUsbResponseQueueHighWaterOffset,
                   response_queue_high_water) &&
               adc_emitted == 1U && gpio_emitted == 1U &&
               adc_dropped == 0U && gpio_dropped == 0U &&
               adc_generated == 1U && gpio_generated == 1U &&
               adc_payload_transmitted == constants::kDataPayloadBytes &&
               gpio_payload_transmitted == constants::kDataPayloadBytes &&
               frames_promoted == 2U &&
               payload_transmitted == 2U * constants::kDataPayloadBytes &&
               command_queue_high_water == 1U &&
               response_queue_high_water == 1U &&
               frames[0]
                       .payload.data[constants::kStatusResponseSourceOffset] ==
                   static_cast<std::uint8_t>(
                       constants::Source::kSynthetic),
           "wire STATUS reports source/shared byte, queue, and frame telemetry");
  }
}

void testStartupSchedulingJitterFitsPacketPool() {
  FakeCdcStream stream{};
  stream.max_read_size = 128U;
  stream.available_write_size = board::kUsbTxMaxWriteBytes;
  stream.max_write_size = constants::kDataFrameBytes;
  packet::OwnedPacketBufferStorage packet_storage{};
  FakeTickClock clock{};
  app::FirmwareRuntime firmware{stream, packet_storage, clock};
  expect(firmware.begin(6060U), "jitter test completes BOOT");

  stream.appendInput(configureRequest(151U));
  stream.appendInput(emptyRequest(constants::FrameKind::kStartRequest, 152U));
  expect(drain(firmware, stream).quiescent && firmware.runId() == 1U,
         "jitter test reaches a paced RUNNING epoch");
  stream.output.clear();

  // One 64 KiB host read contains sixteen data frames. Retain the five batches
  // measured during a 39.8 ms rig scheduling pause while an interleaved STATUS
  // response waits at a frame boundary, leaving one further batch of margin.
  constexpr std::uint64_t kJitterIntervals = 40U;
  stream.available_write_size = 0U;
  stream.appendInput(
      emptyRequest(constants::FrameKind::kGetStatusRequest, 153U));
  for (std::uint64_t interval = 1U; interval <= kJitterIntervals;
       ++interval) {
    clock.ticks = interval * synthetic::kFrameCoverageTicks;
    const app::LoopReport report = firmware.service();
    expect(report.synthetic.frames_framed == 2U &&
               report.synthetic.frames_dropped == 0U &&
               !report.synthetic.invariant_error,
           "bounded startup USB jitter retains both due source frames");
  }

  const packet::PipelineSnapshot buffered = firmware.packetSnapshot();
  expect(buffered.sources[0].frames_framed == kJitterIntervals &&
             buffered.sources[1].frames_framed == kJitterIntervals &&
             buffered.sources[0].frames_dropped == 0U &&
             buffered.sources[1].frames_dropped == 0U &&
             buffered.pool_exhaustions == 0U &&
             buffered.buffers_owned_high_water == 2U * kJitterIntervals,
         "packet pool absorbs an 80-frame host scheduling excursion");

  stream.available_write_size = board::kUsbTxMaxWriteBytes;
  expect(drain(firmware, stream).quiescent,
         "recovered USB drains the complete jitter backlog");
  const packet::PipelineSnapshot drained = firmware.packetSnapshot();
  expect(drained.sources[0].frames_transmitted == kJitterIntervals &&
             drained.sources[1].frames_transmitted == kJitterIntervals &&
             drained.sources[0].frames_dropped == 0U &&
             drained.sources[1].frames_dropped == 0U,
         "jitter recovery transmits every buffered frame without loss");

  const std::vector<wire::DecodedFrame> frames = decodeOutput(stream.output);
  std::array<std::size_t, packet::kStreamCount> data_frames{};
  std::size_t status_responses = 0U;
  for (const wire::DecodedFrame &frame : frames) {
    if (frame.header.kind == constants::FrameKind::kAdcData) {
      ++data_frames[packet::streamIndex(packet::Stream::kAdc)];
    } else if (frame.header.kind == constants::FrameKind::kGpioData) {
      ++data_frames[packet::streamIndex(packet::Stream::kGpio)];
    } else if (frame.header.kind ==
               constants::FrameKind::kGetStatusResponse) {
      ++status_responses;
    }
  }
  expect(data_frames[0] == kJitterIntervals &&
             data_frames[1] == kJitterIntervals && status_responses == 1U,
         "jitter recovery preserves both streams and interleaved STATUS");
}

void testTransmitVisitsInterleaveAcquisitionWork() {
  FakeCdcStream stream{};
  stream.max_read_size = 128U;
  stream.available_write_size = board::kUsbTxMaxWriteBytes;
  stream.max_write_size = constants::kDataFrameBytes;
  packet::OwnedPacketBufferStorage packet_storage{};
  FakeTickClock clock{};
  app::FirmwareRuntime firmware{stream, packet_storage, clock};
  expect(firmware.begin(7070U), "interleaved TX test completes BOOT");

  stream.appendInput(configureRequest(181U));
  stream.appendInput(emptyRequest(constants::FrameKind::kStartRequest, 182U));
  expect(drain(firmware, stream).quiescent && firmware.runId() == 1U,
         "interleaved TX test reaches a paced RUNNING epoch");
  stream.output.clear();
  stream.max_write_size = board::kUsbTxMinimumWriteBytes;

  clock.ticks = synthetic::kFrameCoverageTicks;
  const app::LoopReport report = firmware.service();
  expect(report.synthetic.frames_framed == 2U &&
             report.packet_promotion_before_second_acquisition.frames_promoted ==
                 2U &&
             report.transmit_before_second_acquisition.bytes_written ==
                 constants::kDataFrameBytes &&
             report.transmit_before_second_acquisition.io_calls ==
                 board::kUsbTxCallsPerVisit &&
             report.transmit_before_second_acquisition.call_budget_exhausted &&
             report.packet_promotion.frames_promoted == 0U &&
             report.transmit.bytes_written == constants::kDataFrameBytes &&
             report.transmit.io_calls == board::kUsbTxCallsPerVisit &&
             report.transmit.call_budget_exhausted &&
             report.transmit_before_second_acquisition.bytes_written +
                     report.transmit.bytes_written <=
                 board::kUsbTxBudgetBytesPerLoop,
         "two bounded post-producer visits transmit both source frames");
  const packet::PipelineSnapshot snapshot = firmware.packetSnapshot();
  expect(snapshot.sources[0].frames_transmitted == 1U &&
             snapshot.sources[1].frames_transmitted == 1U &&
             snapshot.sources[0].frames_dropped == 0U &&
             snapshot.sources[1].frames_dropped == 0U &&
             snapshot.pool_exhaustions == 0U,
         "interleaved visits preserve both streams without packet pressure");
}

void testStopDrainGatesNextStartAndPreventsStaleRunData() {
  FakeCdcStream stream{};
  stream.max_read_size = 128U;
  stream.available_write_size = board::kUsbTxMaxWriteBytes;
  stream.max_write_size = 37U;
  packet::OwnedPacketBufferStorage packet_storage{};
  FakeTickClock clock{};
  FakeBenchmarkPlatform benchmark_platform{};
  benchmark::Buffer benchmark_dtcm{};
  benchmark::Buffer benchmark_ocram{};
  benchmark::Runner checksum_benchmark{
      benchmark_platform, benchmark_dtcm, benchmark_ocram};
  app::FirmwareRuntime firmware{
      stream, packet_storage, clock, synthetic::Mode::kRealtime,
      &checksum_benchmark};
  expect(firmware.begin(8080U), "drain-gate test completes BOOT");

  stream.appendInput(configureRequest(201U));
  stream.appendInput(emptyRequest(constants::FrameKind::kStartRequest, 202U));
  expect(drain(firmware, stream).quiescent && firmware.runId() == 1U,
         "first synthetic run starts before the drain race");
  stream.output.clear();

  clock.ticks = synthetic::kFrameCoverageTicks;
  const app::LoopReport partial = firmware.service();
  expect(partial.synthetic.frames_framed == 2U &&
             partial.transmit.bytes_written > 0U &&
             firmware.transportSnapshot().active_frame_bytes_sent > 0U,
         "full-size run-one data is partially active before STOP");

  stream.appendInput(emptyRequest(constants::FrameKind::kStopRequest, 203U));
  stream.appendInput(checksumBenchmarkRequest(304U));
  stream.appendInput(
      configureRequest(204U, constants::ChecksumAlgorithm::kCrc32c));
  stream.appendInput(emptyRequest(constants::FrameKind::kStartRequest, 205U));
  const DrainResult stopped = drain(firmware, stream);
  expect(stopped.quiescent && stopped.saw_stop && stopped.packet_stopped &&
             stopped.stop_transmitting_frames == 2U &&
             firmware.state() == constants::DeviceState::kIdle &&
             firmware.runId() == 1U &&
             firmware.packetSnapshot().ready_for_start,
         "STOP drains old frames while rapid reconfiguration remains unapplied");

  const std::vector<wire::DecodedFrame> first_run =
      decodeOutput(stream.output);
  std::size_t old_data_frames = 0U;
  bool saw_busy_benchmark = false;
  bool saw_busy_configure = false;
  bool saw_unconfigured_start = false;
  for (const wire::DecodedFrame &frame : first_run) {
    if (frame.header.kind == constants::FrameKind::kAdcData ||
        frame.header.kind == constants::FrameKind::kGpioData) {
      ++old_data_frames;
      expect(frame.header.run_id == 1U,
             "every drained data frame retains the stopped run ID");
    }
    if (frame.header.request_id == 304U) {
      saw_busy_benchmark =
          responseError(frame) == constants::ErrorCode::kBusy;
    }
    if (frame.header.kind == constants::FrameKind::kConfigureResponse &&
        frame.header.request_id == 204U) {
      saw_busy_configure =
          responseError(frame) == constants::ErrorCode::kBusy;
    }
    if (frame.header.kind == constants::FrameKind::kStartResponse &&
        frame.header.request_id == 205U) {
      saw_unconfigured_start =
          responseError(frame) == constants::ErrorCode::kInvalidState;
    }
  }
  expect(old_data_frames == 2U && saw_busy_benchmark &&
             saw_busy_configure && saw_unconfigured_start &&
             benchmark_platform.critical_entries == 0U,
         "queued packet pages block the checksum lease, CRC-32C switch, and START");

  const std::size_t next_run_offset = stream.output.size();
  stream.appendInput(
      configureRequest(206U, constants::ChecksumAlgorithm::kCrc32c));
  stream.appendInput(emptyRequest(constants::FrameKind::kStartRequest, 207U));
  expect(drain(firmware, stream).quiescent && firmware.runId() == 2U &&
             firmware.state() == constants::DeviceState::kRunning,
         "retry CONFIGURE and START arm CRC-32C after the drain completes");
  clock.ticks += synthetic::kFrameCoverageTicks;
  expect(drain(firmware, stream).quiescent,
         "run two transmits one aligned frame from each source");
  stream.appendInput(emptyRequest(constants::FrameKind::kStopRequest, 208U));
  expect(drain(firmware, stream).quiescent,
         "run two STOP drains cleanly");

  const std::vector<std::uint8_t> next_run_bytes(
      stream.output.begin() + static_cast<std::ptrdiff_t>(next_run_offset),
      stream.output.end());
  const std::vector<wire::DecodedFrame> next_run =
      decodeOutput(next_run_bytes);
  expect(next_run.size() == 5U &&
             next_run[0].header.kind ==
                 constants::FrameKind::kConfigureResponse &&
             next_run[0].header.request_id == 206U &&
             next_run[0].header.checksum_algorithm ==
                 constants::kBootstrapChecksumAlgorithm &&
             responseError(next_run[0]) == constants::ErrorCode::kOk &&
             next_run[1].header.kind ==
                 constants::FrameKind::kStartResponse &&
             next_run[1].header.request_id == 207U &&
             responseError(next_run[1]) == constants::ErrorCode::kOk &&
             next_run[1].header.run_id == 2U &&
             next_run[2].header.kind == constants::FrameKind::kAdcData &&
             next_run[3].header.kind == constants::FrameKind::kGpioData &&
             next_run[2].header.run_id == 2U &&
             next_run[3].header.run_id == 2U &&
             next_run[2].header.checksum_algorithm ==
                 constants::ChecksumAlgorithm::kCrc32c &&
             next_run[3].header.checksum_algorithm ==
                 constants::ChecksumAlgorithm::kCrc32c &&
             next_run[4].header.kind ==
                 constants::FrameKind::kStopResponse,
         "bootstrap control frames surround only CRC-32C run-two data");
  const usb::TransportSnapshot transport = firmware.transportSnapshot();
  expect(transport.partial_write_events > 0U &&
             transport.zero_length_write_events == 0U &&
             transport.max_write_request_bytes ==
                 board::kUsbTxMaxWriteBytes,
         "interleaved lifecycle retained large-request and partial-write accounting");
}

void testAcquisitionControllerAuditsBothPhysicalEnginesAtomically() {
  packet::OwnedPacketBufferStorage packet_storage{};
  packet::PacketBufferPipeline packet_pipeline{packet_storage};
  thingdaq::stats::Statistics statistics{};
  std::vector<std::string> operations{};
  ReadyAdcPlatform adc_platform{};
  adc::Initializer adc_initializer{adc_platform};
  LifecycleTriggerPlatform trigger_platform{operations};
  adc_trigger::Scheduler trigger_scheduler{trigger_platform};
  LifecycleAdcCapture adc_capture{operations};
  adc_packer::AdcFramePacker adc_frame_packer{adc_capture};
  AuditGpioCapture gpio_capture{};
  gpio_packer::PackedBufferStorage gpio_storage{};
  gpio_packer::GpioBatchPacker gpio_frame_packer{gpio_capture, gpio_storage};
  acquisition::Controller controller{
      statistics, packet_pipeline, &gpio_capture, &gpio_frame_packer,
      &adc_initializer, &trigger_scheduler, &adc_capture, &adc_frame_packer};

  const wire::AdcInitializationMetadata metadata = controller.initialize();
  expect(metadata.calibration_states[0] ==
                 constants::AdcCalibrationState::kSucceeded &&
             metadata.calibration_states[1] ==
                 constants::AdcCalibrationState::kSucceeded &&
             trigger_scheduler.snapshot().ready(),
         "controller owns one bounded ADC initialization/trigger boundary");
  operations.clear();

  wire::Configuration combined = control::kPhysicalAdcConfiguration;
  combined.stream_mask =
      static_cast<std::uint8_t>(constants::StreamMask::kAdc) |
      static_cast<std::uint8_t>(constants::StreamMask::kGpio);
  expect(acquisition::Controller::isHardwareConfiguration(combined) &&
             acquisition::Controller::isExecutableConfiguration(combined),
         "combined hardware is auditable and executable behind the protocol gate");
  const acquisition::Audit ready = controller.inspect(combined, 1U);
  expect(ready.ready() && ready.contract.valid() &&
             ready.profile == acquisition::Profile::kCombined &&
             ready.adc_inspected && ready.gpio_inspected &&
             ready.adc_capture_status == adc_capture::StartStatus::kOk &&
             ready.gpio_capture_status ==
                 thingdaq::gpio_capture::StartStatus::kOk &&
             adc_capture.inspect_calls == 1U &&
             gpio_capture.inspect_calls == 1U && operations.empty(),
         "combined preflight audits both engines without arming hardware");

  const std::uint32_t adc_inspections_before_invalid =
      adc_capture.inspect_calls;
  const std::uint32_t gpio_inspections_before_invalid =
      gpio_capture.inspect_calls;
  wire::Configuration invalid = combined;
  invalid.data_frame_bytes = constants::kDataFrameBytes - 1U;
  const acquisition::Audit invalid_configuration =
      controller.inspect(invalid, 2U);
  const acquisition::Audit invalid_run = controller.inspect(combined, 0U);
  expect(invalid_configuration.has(
             acquisition::Conflict::kInvalidConfiguration) &&
             invalid_run.has(acquisition::Conflict::kInvalidRunId) &&
             adc_capture.inspect_calls == adc_inspections_before_invalid &&
             gpio_capture.inspect_calls == gpio_inspections_before_invalid &&
             operations.empty(),
         "combined preflight rejects the full configuration and run identity before target inspection");

  gpio_capture.inspect_status =
      thingdaq::gpio_capture::StartStatus::kResourceBusy;
  const acquisition::Audit conflict = controller.inspect(combined, 2U);
  expect(!conflict.ready() &&
             conflict.has(acquisition::Conflict::kGpioCaptureUnavailable) &&
             !conflict.has(acquisition::Conflict::kAdcCaptureUnavailable) &&
             conflict.adc_inspected && conflict.gpio_inspected &&
             operations.empty(),
         "one GPIO resource collision rejects the whole combined audit");
  expect(!controller.readyForStart(combined, 2U) &&
             statistics.snapshot().gpio_raw_capture.resource_conflicts == 1U,
         "runtime preflight projects a typed GPIO resource conflict once");

  acquisition::Controller missing{statistics, packet_pipeline};
  const acquisition::Audit absent = missing.inspect(combined, 3U);
  expect(absent.has(acquisition::Conflict::kAdcComponentsMissing) &&
             absent.has(acquisition::Conflict::kGpioComponentsMissing) &&
             !absent.ready(),
         "combined preflight fails closed when either engine is absent");
}

void testCombinedControllerUsesOneEpochAndDeterministicLifecycle() {
  packet::OwnedPacketBufferStorage packet_storage{};
  packet::PacketBufferPipeline packet_pipeline{packet_storage};
  thingdaq::stats::Statistics statistics{};
  std::vector<std::string> operations{};
  ReadyAdcPlatform adc_platform{};
  adc::Initializer adc_initializer{adc_platform};
  LifecycleTriggerPlatform trigger_platform{operations};
  adc_trigger::Scheduler trigger_scheduler{trigger_platform};
  LifecycleAdcCapture adc_capture{operations};
  adc_packer::AdcFramePacker adc_frame_packer{adc_capture};
  LifecycleGpioCapture gpio_capture{operations};
  gpio_packer::PackedBufferStorage gpio_storage{};
  gpio_packer::GpioBatchPacker gpio_frame_packer{gpio_capture, gpio_storage};
  acquisition::Controller controller{
      statistics, packet_pipeline, &gpio_capture, &gpio_frame_packer,
      &adc_initializer, &trigger_scheduler, &adc_capture, &adc_frame_packer};

  wire::Configuration combined = control::kPhysicalAdcConfiguration;
  combined.stream_mask =
      static_cast<std::uint8_t>(constants::StreamMask::kAdc) |
      static_cast<std::uint8_t>(constants::StreamMask::kGpio);
  combined.data_checksum_algorithm = constants::ChecksumAlgorithm::kCrc32c;
  expect(controller.initialize().trigger.error_flags == 0U,
         "combined lifecycle completes the bounded trigger BOOT gate");
  operations.clear();

  constexpr std::uint32_t kRunOne = 41U;
  constexpr std::uint64_t kEpochOne = 0x123456789ABCULL;
  expect(packet_pipeline.startRun(kRunOne,
                                  combined.data_checksum_algorithm,
                                  combined.stream_mask) ==
                 packet::OperationStatus::kOk,
         "combined lifecycle reserves one packet epoch");
  acquisition::Report started{};
  expect(controller.start(combined, kRunOne, kEpochOne, started) &&
             started.adc_packer_started && started.gpio_packer_started &&
             started.adc_capture_prepared &&
             started.gpio_capture_prepared &&
             started.gpio_capture_started && started.adc_trigger_armed &&
             controller.active() && controller.activeRunId() == kRunOne &&
             controller.epochTicks() == kEpochOne &&
             controller.activeStreamMask() == combined.stream_mask &&
             operations ==
                 std::vector<std::string>{"dma_prepare", "gpio_dma_prepare",
                                          "trigger_arm"},
         "combined START prepares ADC then GPIO DMA before one common trigger arm");
  const adc_packer::Snapshot adc_started =
      adc_frame_packer.snapshot(packet_pipeline);
  const gpio_packer::Snapshot gpio_started =
      gpio_frame_packer.snapshot(packet_pipeline);
  expect(adc_started.run_id == kRunOne && gpio_started.run_id == kRunOne &&
             adc_started.start_epoch_ticks == kEpochOne &&
             gpio_started.start_epoch_ticks == kEpochOne &&
             adc_started.next_source_pair == 0U &&
             gpio_started.next_source_sample == 0U,
         "both physical packers snapshot the same run ID and 8 MHz epoch");

  adc_capture.publish(0U);
  gpio_capture.publish(0U);
  acquisition::Report serviced{};
  controller.service(serviced);
  expect(serviced.adc_packer.frames_framed == 1U &&
             serviced.gpio_packer.frames_framed == 1U,
         "one equal-coverage ADC/GPIO interval is framed from hardware counters");
  const packet::PipelineSnapshot first_interval = packet_pipeline.snapshot();
  expect(first_interval.sources[packet::streamIndex(packet::Stream::kAdc)]
                     .frames_framed == 1U &&
             first_interval.sources[packet::streamIndex(packet::Stream::kGpio)]
                     .frames_framed == 1U,
         "combined sources retain independent frame sequences");
  expect(packet_pipeline.serviceReadyFrames(2U).frames_promoted == 2U,
         "the common packet owner promotes both first-interval frames");
  for (std::size_t frame = 0U; frame < 2U; ++frame) {
    wire::DecodedFrame decoded{};
    expect(wire::decodeFrame(packet_pipeline.frontFrame(), decoded).ok() &&
               decoded.header.run_id == kRunOne &&
               decoded.header.sequence == 0U &&
               decoded.header.first_sample_ticks == 0U &&
               (decoded.header.flags & static_cast<std::uint16_t>(
                                           constants::FrameFlag::kEpochStart)) !=
                   0U,
           "each source begins at relative tick zero without ISR timestamping");
    packet_pipeline.releaseFrontFrame();
  }

  adc_capture.publish(constants::kAdcPairsPerFrame);
  gpio_capture.publish(constants::kGpioSamplesPerFrame);
  acquisition::Report stopped{};
  expect(controller.stop(stopped) && stopped.physical_drain_pending &&
             stopped.adc_trigger_stopped && stopped.gpio_capture_stopped &&
             stopped.adc_capture_stopped &&
             operations ==
                 std::vector<std::string>{
                     "dma_prepare", "gpio_dma_prepare", "trigger_arm",
                     "trigger_stop", "gpio_dma_stop", "dma_stop"},
         "combined STOP disables the common source before GPIO and ADC DMA");
  acquisition::Report drained{};
  controller.service(drained);
  expect(!controller.active() && !controller.drainPending() &&
             drained.packet_production_stopped &&
             drained.packet_stop.ready_frames_to_drain == 2U &&
             adc_frame_packer.readyForStart() &&
             gpio_frame_packer.readyForStart(),
         "combined STOP retains only complete unsent frames and drains both packers");
  expect(packet_pipeline.serviceReadyFrames(2U).frames_promoted == 2U,
         "both complete STOP-boundary frames remain transportable");
  for (std::size_t frame = 0U; frame < 2U; ++frame) {
    wire::DecodedFrame decoded{};
    const bool valid =
        wire::decodeFrame(packet_pipeline.frontFrame(), decoded).ok();
    const std::uint64_t expected_ticks =
        decoded.header.kind == constants::FrameKind::kAdcData
            ? constants::kAdcPairsPerFrame *
                  constants::kAdcPairPeriodTicks
            : constants::kGpioSamplesPerFrame *
                  constants::kGpioSamplePeriodTicks;
    expect(valid && decoded.header.run_id == kRunOne &&
               decoded.header.sequence == 1U &&
               decoded.header.first_sample_ticks == expected_ticks,
           "complete STOP frames preserve equal run-relative coverage");
    packet_pipeline.releaseFrontFrame();
  }
  expect(packet_pipeline.readyForStart() && controller.quiescent() &&
             controller.activeRunId() == 0U && controller.epochTicks() == 0U,
         "the complete combined run returns every owner to reusable IDLE");

  constexpr std::uint32_t kFaultRun = 42U;
  expect(packet_pipeline.startRun(kFaultRun,
                                  combined.data_checksum_algorithm,
                                  combined.stream_mask) ==
                 packet::OperationStatus::kOk,
         "a fresh packet epoch starts after the combined drain");
  acquisition::Report restarted{};
  expect(controller.start(combined, kFaultRun, kEpochOne + 1U, restarted),
         "a second combined run starts without stale ownership");
  const adc_packer::Snapshot adc_restarted =
      adc_frame_packer.snapshot(packet_pipeline);
  const gpio_packer::Snapshot gpio_restarted =
      gpio_frame_packer.snapshot(packet_pipeline);
  const packet::PipelineSnapshot packet_restarted =
      packet_pipeline.snapshot();
  expect(adc_restarted.run_id == kFaultRun &&
             gpio_restarted.run_id == kFaultRun &&
             adc_restarted.start_epoch_ticks == kEpochOne + 1U &&
             gpio_restarted.start_epoch_ticks == kEpochOne + 1U &&
             adc_restarted.next_source_pair == 0U &&
             gpio_restarted.next_source_sample == 0U &&
             adc_restarted.service_calls == 0U &&
             gpio_restarted.service_calls == 0U &&
             packet_restarted.run_id == kFaultRun &&
             packet_restarted.ready_queue_depth == 0U &&
             packet_restarted.transmit_queue_depth == 0U &&
             packet_restarted.sources[packet::streamIndex(packet::Stream::kAdc)]
                     .next_sequence == 0U &&
             packet_restarted.sources[packet::streamIndex(packet::Stream::kGpio)]
                     .next_sequence == 0U &&
             adc_capture.rawSnapshot().progress.buffers_completed == 0U &&
             gpio_capture.rawSnapshot().progress.buffers_completed == 0U,
         "a new run resets source counters, sequences, queues, and packer generations");
  operations.clear();
  gpio_capture.fault();
  acquisition::Report faulted{};
  controller.service(faulted);
  expect(faulted.physical_fault_detected && faulted.internal_error &&
             faulted.packet_production_stopped && !controller.active() &&
             !controller.drainPending() && controller.quiescent() &&
             packet_pipeline.readyForStart() &&
             operations ==
                 std::vector<std::string>{"trigger_stop", "gpio_dma_stop",
                                          "dma_stop"},
         "a combined source fault stops the common schedule first and returns reusable IDLE");
}

void testCombinedStartRollsBackEveryPreparedOwner() {
  packet::OwnedPacketBufferStorage packet_storage{};
  packet::PacketBufferPipeline packet_pipeline{packet_storage};
  thingdaq::stats::Statistics statistics{};
  std::vector<std::string> operations{};
  ReadyAdcPlatform adc_platform{};
  adc::Initializer adc_initializer{adc_platform};
  LifecycleTriggerPlatform trigger_platform{operations};
  adc_trigger::Scheduler trigger_scheduler{trigger_platform};
  LifecycleAdcCapture adc_capture{operations};
  adc_packer::AdcFramePacker adc_frame_packer{adc_capture};
  LifecycleGpioCapture gpio_capture{operations};
  gpio_packer::PackedBufferStorage gpio_storage{};
  gpio_packer::GpioBatchPacker gpio_frame_packer{gpio_capture, gpio_storage};
  acquisition::Controller controller{
      statistics, packet_pipeline, &gpio_capture, &gpio_frame_packer,
      &adc_initializer, &trigger_scheduler, &adc_capture, &adc_frame_packer};
  wire::Configuration combined = control::kPhysicalAdcConfiguration;
  combined.stream_mask =
      static_cast<std::uint8_t>(constants::StreamMask::kAdc) |
      static_cast<std::uint8_t>(constants::StreamMask::kGpio);
  expect(controller.initialize().trigger.error_flags == 0U,
         "rollback fixture completes the trigger BOOT gate");
  operations.clear();

  expect(packet_pipeline.startRun(50U,
                                  combined.data_checksum_algorithm,
                                  packet::kAdcStreamMask) ==
                 packet::OperationStatus::kOk,
         "mismatch fixture reserves an ADC-only packet epoch");
  acquisition::Report mismatched{};
  expect(!controller.start(combined, 50U, 8999U, mismatched) &&
             mismatched.internal_error &&
             mismatched.packet_production_stopped && operations.empty() &&
             controller.quiescent() && packet_pipeline.readyForStart(),
         "combined acquisition rejects a different packet stream mask before arming any owner");

  gpio_capture.prepare_status = gpio_capture::StartStatus::kHardwareError;
  expect(packet_pipeline.startRun(51U,
                                  combined.data_checksum_algorithm,
                                  combined.stream_mask) ==
                 packet::OperationStatus::kOk,
         "rollback fixture reserves the packet epoch");

  acquisition::Report failed{};
  expect(!controller.start(combined, 51U, 9000U, failed) &&
             failed.internal_error && failed.adc_packer_started &&
             failed.gpio_packer_started && failed.adc_capture_prepared &&
             !failed.gpio_capture_prepared && failed.adc_capture_stopped &&
             failed.adc_packer_stopped && failed.gpio_packer_stopped &&
             failed.packet_production_stopped && !controller.active() &&
             !controller.drainPending() && controller.quiescent() &&
             packet_pipeline.readyForStart() &&
             operations ==
                 std::vector<std::string>{"dma_prepare", "gpio_dma_prepare",
                                          "dma_stop"},
         "a GPIO prepare failure rolls ADC, both packers, and packet ownership back atomically");
}

enum class CombinedStartFailurePoint : std::uint8_t {
  kPreflight,
  kPacketReservation,
  kAdcPacker,
  kGpioPacker,
  kAdcPrepare,
  kGpioPrepare,
  kTriggerArm,
};

void exerciseCombinedStartRollback(CombinedStartFailurePoint point) {
  CombinedControllerFixture fixture{};
  const wire::Configuration combined = combinedPhysicalConfiguration();
  constexpr std::uint32_t kRunId = 73U;
  expect(fixture.controller.initialize().trigger.error_flags == 0U,
         "rollback matrix initializes the common trigger boundary");
  fixture.operations.clear();

  const std::uint8_t packet_mask =
      point == CombinedStartFailurePoint::kPacketReservation
          ? packet::kAdcStreamMask
          : packet::kAllStreamMask;
  expect(fixture.packet_pipeline.startRun(
             kRunId, combined.data_checksum_algorithm, packet_mask) ==
             packet::OperationStatus::kOk,
         "rollback matrix reserves a packet epoch");

  AdcPackerHookContext adc_hook{
      &fixture.adc_frame_packer, &fixture.packet_pipeline,
      adc_packer::OperationStatus::kNotRunning, kRunId};
  GpioPackerHookContext gpio_hook{
      &fixture.gpio_frame_packer, &fixture.packet_pipeline,
      gpio_packer::OperationStatus::kNotRunning, kRunId};
  switch (point) {
    case CombinedStartFailurePoint::kPreflight:
      fixture.adc_capture.inspect_status =
          adc_capture::StartStatus::kResourceBusy;
      break;
    case CombinedStartFailurePoint::kPacketReservation:
      break;
    case CombinedStartFailurePoint::kAdcPacker:
      fixture.adc_capture.inspect_hook = startAdcPackerDuringInspection;
      fixture.adc_capture.inspect_hook_context = &adc_hook;
      break;
    case CombinedStartFailurePoint::kGpioPacker:
      fixture.gpio_capture.inspect_hook = startGpioPackerDuringInspection;
      fixture.gpio_capture.inspect_hook_context = &gpio_hook;
      break;
    case CombinedStartFailurePoint::kAdcPrepare:
      fixture.adc_capture.prepare_status =
          adc_capture::StartStatus::kHardwareError;
      break;
    case CombinedStartFailurePoint::kGpioPrepare:
      fixture.gpio_capture.prepare_status =
          gpio_capture::StartStatus::kHardwareError;
      break;
    case CombinedStartFailurePoint::kTriggerArm:
      fixture.trigger_platform.arm_ok = false;
      break;
  }

  acquisition::Report report{};
  expect(!fixture.controller.start(combined, kRunId, 987654321U, report) &&
             report.internal_error && report.packet_production_stopped &&
             !fixture.controller.active() &&
             !fixture.controller.drainPending() &&
             !fixture.packet_pipeline.acceptingFrames(),
         "each combined partial START failure closes packet production and controller state");

  switch (point) {
    case CombinedStartFailurePoint::kPreflight:
    case CombinedStartFailurePoint::kPacketReservation:
    case CombinedStartFailurePoint::kAdcPacker:
      expect(fixture.operations.empty() && !report.adc_packer_started &&
                 !report.gpio_packer_started &&
                 !report.adc_capture_prepared &&
                 !report.gpio_capture_prepared &&
                 !report.adc_trigger_armed,
             "failures through ADC packer admission leave every hardware owner untouched");
      break;
    case CombinedStartFailurePoint::kGpioPacker:
      expect(fixture.operations.empty() && report.adc_packer_started &&
                 report.adc_packer_stopped &&
                 !report.gpio_packer_started &&
                 !report.adc_capture_prepared &&
                 !report.gpio_capture_prepared,
             "GPIO packer admission failure releases the earlier ADC packer only");
      break;
    case CombinedStartFailurePoint::kAdcPrepare:
      expect(fixture.operations ==
                     std::vector<std::string>{"dma_prepare"} &&
                 report.adc_packer_started && report.gpio_packer_started &&
                 report.adc_packer_stopped && report.gpio_packer_stopped &&
                 !report.adc_capture_prepared &&
                 !report.gpio_capture_prepared,
             "ADC prepare failure releases both packers without stopping an unowned DMA path");
      break;
    case CombinedStartFailurePoint::kGpioPrepare:
      expect(fixture.operations ==
                     std::vector<std::string>{"dma_prepare",
                                              "gpio_dma_prepare",
                                              "dma_stop"} &&
                 report.adc_capture_prepared &&
                 !report.gpio_capture_prepared &&
                 report.adc_capture_stopped &&
                 report.adc_packer_stopped && report.gpio_packer_stopped,
             "GPIO prepare failure unwinds the earlier ADC DMA owner in reverse order");
      break;
    case CombinedStartFailurePoint::kTriggerArm:
      expect(fixture.operations ==
                     std::vector<std::string>{
                         "dma_prepare", "gpio_dma_prepare", "trigger_arm",
                         "trigger_stop", "gpio_dma_stop", "dma_stop"} &&
                 report.adc_capture_prepared &&
                 report.gpio_capture_prepared &&
                 !report.adc_trigger_armed && report.gpio_capture_stopped &&
                 report.adc_capture_stopped &&
                 report.adc_packer_stopped && report.gpio_packer_stopped,
             "failed common-clock arm cleans the source before both prepared DMA paths");
      break;
  }

  if (adc_hook.status == adc_packer::OperationStatus::kOk) {
    (void)fixture.adc_frame_packer.stopProduction();
  }
  if (gpio_hook.status == gpio_packer::OperationStatus::kOk) {
    (void)fixture.gpio_frame_packer.stopProduction();
  }
  expect(fixture.packet_pipeline.readyForStart() &&
             fixture.controller.quiescent(),
         "every rollback matrix case is reusable after externally injected races release ownership");
}

void testCombinedStartRollbackMatrixCoversEveryAdmissionPoint() {
  for (CombinedStartFailurePoint point : {
           CombinedStartFailurePoint::kPreflight,
           CombinedStartFailurePoint::kPacketReservation,
           CombinedStartFailurePoint::kAdcPacker,
           CombinedStartFailurePoint::kGpioPacker,
           CombinedStartFailurePoint::kAdcPrepare,
           CombinedStartFailurePoint::kGpioPrepare,
           CombinedStartFailurePoint::kTriggerArm,
       }) {
    exerciseCombinedStartRollback(point);
  }
}

void testRollbackRetainsControllerReservation() {
  CombinedControllerFixture fixture{};
  auto &owner = fixture.controller;
  const auto config = combinedPhysicalConfiguration();
  expect(owner.initialize().trigger.error_flags == 0U &&
             fixture.packet_pipeline.startRun(73U, config.data_checksum_algorithm,
                                              config.stream_mask) == packet::OperationStatus::kOk,
         "prepare a packet reservation for the rejected epoch");
  fixture.operations.clear();
  fixture.trigger_platform.arm_ok = fixture.trigger_platform.stop_ok = false;
  acquisition::Report failed{}, duplicate{}, retry{}, recovered{};
  expect(!owner.start(config, 73U, 1234U, failed) && !owner.active() &&
             owner.drainPending() && !owner.quiescent() &&
             !owner.start(config, 74U, 5678U, duplicate) &&
             owner.activeRunId() == 73U && owner.epochTicks() == 1234U &&
             fixture.packet_pipeline.acceptingFrames() && !duplicate.packet_production_stopped,
         "direct duplicate START preserves ownership despite no active run");
  fixture.trigger_platform.stop_ok = true;
  fixture.gpio_capture.refuse_stop = true;
  expect(!owner.stop(retry) && retry.adc_trigger_stopped &&
             !retry.gpio_capture_stopped && !retry.adc_capture_stopped &&
             owner.rollbackPending() && !owner.readyForStart(config, 74U),
         "a not-running result cannot override a still-prepared GPIO snapshot");
  fixture.gpio_capture.refuse_stop = false;
  expect(owner.stop(recovered) && recovered.gpio_capture_stopped &&
             recovered.adc_capture_stopped && owner.quiescent() &&
             fixture.packet_pipeline.readyForStart() && owner.readyForStart(config, 74U) &&
             fixture.operations == std::vector<std::string>{
                 "dma_prepare", "gpio_dma_prepare", "trigger_arm", "trigger_stop",
                 "trigger_stop", "gpio_dma_stop", "gpio_dma_stop", "dma_stop"},
         "STOP resumes at the refused owner and retires each remaining resource in order");
}

void testPhysicalAdcLifecycleOrdersHardwareAndDrainsCompletePairs() {
  FakeCdcStream stream{};
  stream.max_read_size = 128U;
  stream.available_write_size = board::kUsbTxMaxWriteBytes;
  stream.max_write_size = constants::kDataFrameBytes;
  packet::OwnedPacketBufferStorage packet_storage{};
  FakeTickClock clock{};
  std::vector<std::string> operations{};
  ReadyAdcPlatform adc_platform{};
  adc::Initializer adc_initializer{adc_platform};
  LifecycleTriggerPlatform trigger_platform{operations};
  adc_trigger::Scheduler trigger_scheduler{trigger_platform};
  LifecycleAdcCapture adc_capture{operations};
  adc_packer::AdcFramePacker adc_frame_packer{adc_capture};
  app::FirmwareRuntime firmware{
      stream, packet_storage, clock, synthetic::Mode::kRealtime,
      nullptr, nullptr, nullptr, nullptr, nullptr, &adc_initializer,
      &trigger_scheduler, &adc_capture, &adc_frame_packer};

  expect(firmware.begin(9090U) && trigger_scheduler.snapshot().ready(),
         "physical ADC runtime completes converter and trigger BOOT gates");
  operations.clear();
  clock.ticks = 123456U;
  stream.appendInput(physicalAdcConfigureRequest(
      251U, constants::ChecksumAlgorithm::kCrc32c));
  stream.appendInput(emptyRequest(constants::FrameKind::kStartRequest, 252U));
  expect(drain(firmware, stream).quiescent &&
             firmware.state() == constants::DeviceState::kRunning &&
             firmware.runId() == 1U &&
             operations == std::vector<std::string>{"dma_prepare",
                                                    "trigger_arm"},
         "physical ADC START prepares packet/DMA ownership before arming triggers");
  stream.output.clear();

  adc_capture.publish(0U);
  expect(drain(firmware, stream).quiescent,
         "one complete dual-DMA generation reaches USB");
  std::vector<wire::DecodedFrame> frames = decodeOutput(stream.output);
  expect(frames.size() == 1U &&
             frames[0].header.kind == constants::FrameKind::kAdcData &&
             frames[0].header.run_id == 1U &&
             frames[0].header.sequence == 0U &&
             frames[0].header.first_sample_ticks == 0U &&
             frames[0].header.item_count == constants::kAdcPairsPerFrame &&
             frames[0].header.checksum_algorithm ==
                 constants::ChecksumAlgorithm::kCrc32c &&
             (frames[0].header.flags &
              static_cast<std::uint16_t>(constants::FrameFlag::kEpochStart)) !=
                 0U &&
             (frames[0].header.flags &
              static_cast<std::uint16_t>(constants::FrameFlag::kSynthetic)) ==
                 0U,
         "physical ADC frame retains run-relative pair timing, CRC-32C, and source metadata");
  if (frames.size() == 1U) {
    std::uint16_t adc0 = 1U;
    std::uint16_t adc1 = 0U;
    expect(wire::loadU16(frames[0].payload, 0U, adc0) &&
               wire::loadU16(frames[0].payload, sizeof(std::uint16_t), adc1) &&
               adc0 == 0U && adc1 == 1U,
           "physical payload keeps ADC0 then ADC1 identity in each counted pair");
  }

  stream.output.clear();
  stream.appendInput(
      emptyRequest(constants::FrameKind::kGetStatusRequest, 253U));
  expect(drain(firmware, stream).quiescent,
         "physical ADC STATUS remains responsive between DMA generations");
  frames = decodeOutput(stream.output);
  if (frames.size() == 1U) {
    std::uint64_t adc0_loops = 0U;
    std::uint64_t adc1_loops = 0U;
    std::uint64_t pairs_captured = 0U;
    std::uint64_t pairs_delivered = 0U;
    std::uint64_t pairs_framed = 0U;
    std::uint64_t pairs_transmitted = 0U;
    expect(frames[0].header.kind ==
                   constants::FrameKind::kGetStatusResponse &&
               frames[0].payload
                       .data[constants::kStatusResponseSourceOffset] ==
                   static_cast<std::uint8_t>(constants::Source::kHardware) &&
               wire::loadU64(
                   frames[0].payload,
                   constants::kStatusResponseAdc0DmaMajorLoopsOffset,
                   adc0_loops) &&
               wire::loadU64(
                   frames[0].payload,
                   constants::kStatusResponseAdc1DmaMajorLoopsOffset,
                   adc1_loops) &&
               wire::loadU64(
                   frames[0].payload,
                   constants::kStatusResponseAdcPairsCapturedOffset,
                   pairs_captured) &&
               wire::loadU64(
                   frames[0].payload,
                   constants::kStatusResponseAdcPairsDeliveredOffset,
                   pairs_delivered) &&
               wire::loadU64(
                   frames[0].payload,
                   constants::kStatusResponseAdcPairsFramedOffset,
                   pairs_framed) &&
               wire::loadU64(
                   frames[0].payload,
                   constants::kStatusResponseAdcPairsTransmittedOffset,
                   pairs_transmitted) &&
               adc0_loops == 1U && adc1_loops == 1U &&
               pairs_captured == constants::kAdcPairsPerFrame &&
               pairs_delivered == constants::kAdcPairsPerFrame &&
               pairs_framed == constants::kAdcPairsPerFrame &&
               pairs_transmitted == constants::kAdcPairsPerFrame,
           "STATUS reconciles both ADC DMA channels through transmitted pair counts");
  } else {
    expect(false, "physical ADC STATUS emits one typed response");
  }

  adc_capture.publish(constants::kAdcPairsPerFrame);
  stream.output.clear();
  stream.appendInput(emptyRequest(constants::FrameKind::kStopRequest, 254U));
  const DrainResult stopped = drain(firmware, stream);
  expect(stopped.quiescent && stopped.saw_stop && stopped.packet_stopped &&
             firmware.state() == constants::DeviceState::kIdle &&
             !firmware.physicalDrainPending() &&
             operations ==
                 std::vector<std::string>{"dma_prepare", "trigger_arm",
                                          "dma_boundary_stop", "trigger_stop",
                                          "dma_stop"},
         "physical ADC STOP finishes a paired boundary, disables triggers, then tears down DMA");
  frames = decodeOutput(stream.output);
  expect(frames.size() == 2U &&
             frames[0].header.kind == constants::FrameKind::kStopResponse &&
             frames[0].header.run_id == 1U &&
             frames[1].header.kind == constants::FrameKind::kAdcData &&
             frames[1].header.run_id == 1U &&
             frames[1].header.sequence == 1U &&
             frames[1].header.first_sample_ticks ==
                 constants::kAdcPairsPerFrame *
                     constants::kAdcPairPeriodTicks &&
             adc_frame_packer.readyForStart(),
         "STOP response precedes the final immutable old-run ADC frame");

  stream.output.clear();
  stream.appendInput(configureRequest(255U));
  stream.appendInput(emptyRequest(constants::FrameKind::kStartRequest, 256U));
  expect(drain(firmware, stream).quiescent && firmware.runId() == 2U &&
             firmware.state() == constants::DeviceState::kRunning,
         "a synthetic epoch can start only after the physical ADC drain");
  stream.output.clear();
  stream.appendInput(
      emptyRequest(constants::FrameKind::kGetStatusRequest, 257U));
  expect(drain(firmware, stream).quiescent,
         "the new synthetic generation publishes a fresh STATUS snapshot");
  frames = decodeOutput(stream.output);
  if (frames.size() == 1U) {
    std::uint64_t stale_dma_loops = 1U;
    std::uint64_t stale_pairs = 1U;
    expect(wire::loadU64(
               frames[0].payload,
               constants::kStatusResponseAdc0DmaMajorLoopsOffset,
               stale_dma_loops) &&
               wire::loadU64(
                   frames[0].payload,
                   constants::kStatusResponseAdcPairsCapturedOffset,
                   stale_pairs) &&
               stale_dma_loops == 0U && stale_pairs == 0U,
           "old physical ADC counters cannot cross the new run/statistics epoch");
  } else {
    expect(false, "the fresh synthetic epoch emits one typed STATUS response");
  }
}

void testChecksumBenchmarkRoundTripPreservesIdleAcquisitionState() {
  FakeCdcStream stream{};
  packet::OwnedPacketBufferStorage packet_storage{};
  FakeTickClock clock{};
  FakeBenchmarkPlatform platform{};
  benchmark::Buffer dtcm{};
  benchmark::Buffer ocram{};
  benchmark::Runner checksum_benchmark{platform, dtcm, ocram};
  app::FirmwareRuntime firmware{
      stream, packet_storage, clock, synthetic::Mode::kRealtime,
      &checksum_benchmark};
  expect(firmware.begin(9876U), "benchmark runtime completes BOOT");
  const thingdaq::stats::Snapshot before =
      firmware.statistics().snapshot();

  stream.appendInput(checksumBenchmarkRequest(301U));
  const DrainResult drained = drain(firmware, stream);
  expect(drained.quiescent && firmware.state() == constants::DeviceState::kIdle,
         "benchmark round trip returns with runtime in IDLE");
  const std::vector<wire::DecodedFrame> frames = decodeOutput(stream.output);
  expect(frames.size() == 1U &&
             frames[0].header.kind ==
                 constants::FrameKind::kChecksumBenchmarkResponse &&
             responseError(frames[0]) == constants::ErrorCode::kOk,
         "runtime emits one typed benchmark response");
  if (frames.size() == 1U) {
    std::uint64_t raw_cycles = 0U;
    std::uint64_t net_cycles = 0U;
    expect(wire::loadU64(
               frames[0].payload,
               constants::kChecksumBenchmarkResponseRawChecksumCyclesOffset,
               raw_cycles) &&
               wire::loadU64(
                   frames[0].payload,
                   constants::kChecksumBenchmarkResponseNetChecksumCyclesOffset,
                   net_cycles) &&
               raw_cycles == 104U && net_cycles == 100U,
           "runtime transports calibrated on-device cycle fields unchanged");
  }
  const thingdaq::stats::Snapshot after =
      firmware.statistics().snapshot();
  expect(after.generation == before.generation &&
             after.adc_frames_emitted == before.adc_frames_emitted &&
             after.gpio_frames_emitted == before.gpio_frames_emitted &&
             after.adc_items_dropped == before.adc_items_dropped &&
             after.gpio_items_dropped == before.gpio_items_dropped &&
             firmware.packetSnapshot().run_id == 0U &&
             !firmware.syntheticSnapshot().running,
         "benchmark leaves acquisition epoch, source, and counters untouched");
  expect(platform.critical_entries == platform.critical_exits &&
             platform.critical_entries ==
                 constants::kChecksumBenchmarkTimerCalibrationSamples + 1U,
         "runtime benchmark excludes interrupts only during timed intervals");
}

void testGpioClockRoundTripPreservesIdleAcquisitionState() {
  FakeCdcStream stream{};
  packet::OwnedPacketBufferStorage packet_storage{};
  FakeTickClock clock{};
  FakeGpioClockPlatform platform{};
  gpio_clock::Runner diagnostic{platform};
  app::FirmwareRuntime firmware{
      stream, packet_storage, clock, synthetic::Mode::kRealtime, nullptr,
      &diagnostic};
  expect(firmware.begin(9877U), "GPIO clock runtime completes BOOT");
  const thingdaq::stats::Snapshot before =
      firmware.statistics().snapshot();

  stream.appendInput(gpioClockDiagnosticRequest(302U, 1000000U, 4096U));
  const DrainResult drained = drain(firmware, stream);
  expect(drained.quiescent && firmware.state() == constants::DeviceState::kIdle,
         "GPIO clock round trip returns with runtime in IDLE");
  const std::vector<wire::DecodedFrame> frames = decodeOutput(stream.output);
  expect(frames.size() == 1U &&
             frames[0].header.kind ==
                 constants::FrameKind::kGpioClockDiagnosticResponse &&
             responseError(frames[0]) == constants::ErrorCode::kOk,
         "runtime emits one typed GPIO clock response");
  if (frames.size() == 1U) {
    std::uint32_t configured_rate = 0U;
    std::uint32_t scheduled_events = 0U;
    std::uint32_t dma_samples = 0U;
    std::uint32_t error_flags = 1U;
    expect(wire::loadU32(
               frames[0].payload,
               constants::kGpioClockDiagnosticResponseConfiguredRateHzOffset,
               configured_rate) &&
               wire::loadU32(
                   frames[0].payload,
                   constants::
                       kGpioClockDiagnosticResponseScheduledEventCountOffset,
                   scheduled_events) &&
               wire::loadU32(
                   frames[0].payload,
                   constants::kGpioClockDiagnosticResponseDmaSampleCountOffset,
                   dma_samples) &&
               wire::loadU32(
                   frames[0].payload,
                   constants::
                       kGpioClockDiagnosticResponseHardwareErrorFlagsOffset,
                   error_flags) &&
               configured_rate == 1000000U && scheduled_events == 4096U &&
               dma_samples == 4096U && error_flags == 0U,
           "runtime transports exact rate, counts, and hardware status");
  }
  const thingdaq::stats::Snapshot after =
      firmware.statistics().snapshot();
  expect(platform.calls == 1U && platform.observed.pit_load_value == 23U &&
             after.generation == before.generation &&
             after.adc_frames_emitted == before.adc_frames_emitted &&
             after.gpio_frames_emitted == before.gpio_frames_emitted &&
             firmware.packetSnapshot().run_id == 0U &&
             !firmware.syntheticSnapshot().running,
         "GPIO clock diagnostic is one isolated hardware call without an epoch");
}

void testTemperatureTraversesParserRuntimeAndUsbQueue() {
  for (bool available : {false, true}) {
    FakeCdcStream stream{};
    packet::OwnedPacketBufferStorage packet_storage{};
    FakeTickClock clock{};
    thingdaq::temperature::Reader reader = available
        ? +[]() -> thingdaq::temperature::Reading {
            return {thingdaq::temperature::Status::kValid, 42500};
          } : nullptr;
    app::FirmwareRuntime firmware{
        stream, packet_storage, clock, synthetic::Mode::kRealtime,
        nullptr, nullptr, nullptr, nullptr, nullptr, nullptr,
        nullptr, nullptr, nullptr, nullptr, nullptr, nullptr, reader};
    expect(firmware.begin(20428100), "temperature runtime boots");
    wire::FrameFields fields{};
    fields.version = 2;
    fields.kind = wire::kTemperatureRequest;
    fields.request_id = 26;
    wire::CommandFrame request{};
    expect(wire::encodeFrame(fields, {}, request).ok(), "encode temperature request");
    stream.appendInput(request);
    expect(drain(firmware, stream).quiescent, "temperature response drains USB queue");
    const auto frames = decodeOutput(stream.output);
    expect(frames.size() == 1, "temperature is not dropped by response admission");
    if (frames.size() == 1) {
      expect(frames[0].header.kind == wire::kTemperatureResponse &&
             frames[0].header.version == 2 && frames[0].header.request_id == 26,
             "correlated v2 temperature response survives fragmented USB");
      expect(frames[0].payload.data[4] == (available ? 0 : 1), "sensor availability explicit");
      std::uint32_t value = 0;
      expect(wire::loadU32(frames[0].payload, 8, value) && value == (available ? 42500U : 0U),
             "runtime uses the supplied temperature reader");
    }
    expect(firmware.state() == constants::DeviceState::kIdle,
           "temperature command does not change acquisition state");
  }
}

void testHealthTraversesParserRuntimeAndUsbQueue() {
  for (bool available : {false, true}) {
    FakeCdcStream stream{};
    packet::OwnedPacketBufferStorage packet_storage{};
    FakeTickClock clock{};
    thingdaq::health::Reader reader = available
        ? +[]() -> thingdaq::health::Reading {
            return {3, 34000, 28000, 6000, 16, 4000};
          } : nullptr;
    app::FirmwareRuntime firmware{
        stream, packet_storage, clock, synthetic::Mode::kRealtime,
        nullptr, nullptr, nullptr, nullptr, nullptr, nullptr,
        nullptr, nullptr, nullptr, nullptr, nullptr, nullptr, nullptr, reader};
    expect(firmware.begin(20428100), "health runtime boots");
    wire::FrameFields fields{};
    fields.version = 2;
    fields.kind = wire::kRuntimeHealthRequest;
    fields.request_id = 26;
    wire::CommandFrame request{};
    expect(wire::encodeFrame(fields, {}, request).ok(), "encode health request");
    stream.appendInput(request);
    expect(drain(firmware, stream).quiescent, "health response drains USB queue");
    const auto frames = decodeOutput(stream.output);
    expect(frames.size() == 1, "health is not dropped by response admission");
    if (frames.size() == 1) {
      expect(frames[0].header.kind == wire::kRuntimeHealthResponse &&
             frames[0].header.version == 2 && frames[0].header.request_id == 26,
             "correlated v2 health response survives fragmented USB");
      expect(frames[0].payload.data[4] == (available ? 3 : 0), "sensor availability explicit");
      std::uint32_t value = 0;
      expect(wire::loadU32(frames[0].payload, 8, value) && value == (available ? 34000U : 0U),
             "runtime uses the supplied health reader");
    }
    expect(firmware.state() == constants::DeviceState::kIdle,
           "health command does not change acquisition state");
  }
}

wire::CommandFrame v3Request(thingdaq::protocol_v3::CommandKind kind, std::uint32_t id,
                             wire::ByteView payload = {}) {
  wire::FrameFields fields{};
  fields.version = thingdaq::protocol_v3::kProtocolVersion;
  fields.kind = static_cast<constants::FrameKind>(kind);
  fields.request_id = id;
  wire::CommandFrame frame;
  expect(wire::encodeFrame(fields, payload, frame).ok(), "encode v3 command");
  return frame;
}

namespace v3 = thingdaq::protocol_v3;

void checkReply(const wire::DecodedFrame &reply, v3::CommandKind kind, std::uint32_t id,
                std::uint32_t run, constants::ErrorCode error) {
  const auto label = "v3 reply " + std::to_string(id);
  expect(reply.header.version == 3U && reply.header.request_id == id &&
             static_cast<unsigned>(reply.header.kind) == (static_cast<unsigned>(kind) | 0x80U) &&
             reply.header.run_id == run, label + " identifies request and accepted epoch");
  expect(responseError(reply) == error &&
             (error == constants::ErrorCode::kOk ||
              (reply.payload.size == v3::kResponsePrefixPayloadSize &&
               reply.header.flags == static_cast<unsigned>(v3::FrameFlag::kResponseError))),
         label + " has expected result");
}

// One visit per request, including failures. No extra data or abandoned reservation.
struct WireVisit {
  app::FirmwareRuntime &firmware;
  FakeCdcStream &stream;
  std::uint32_t &id;
  app::LoopReport report{};

  wire::DecodedFrame send(v3::CommandKind kind, std::uint32_t run,
                          constants::ErrorCode error = constants::ErrorCode::kOk,
                          wire::ByteView payload = {}) {
    stream.output.clear();
    stream.appendInput(v3Request(kind, ++id, payload));
    report = firmware.service();
    const auto frames = decodeOutput(stream.output);
    assert(report.command_dispatched && report.response_queued &&
           !report.response_reservation_abandoned && frames.size() == 1U);
    checkReply(frames.front(), kind, id, run, error);
    return frames.front();
  }

  std::vector<std::uint8_t> stopped(std::uint32_t run) {
    const auto status = send(v3::CommandKind::kGetStatus, run).payload;
    std::uint32_t pending{}, epoch{};
    assert(status.size == v3::kStatusResponsePayloadSize);
    expect(status.data[v3::kStatusResponseStateOffset] ==
               static_cast<unsigned>(v3::DeviceState::kStopped) &&
               wire::loadU32(status, v3::kStatusResponseRunIdOffset, epoch) && epoch == run &&
               wire::loadU32(status, v3::kStatusResponsePendingFramesOffset, pending) && !pending,
           "verified STOPPED/0 preserves the accepted run");
    return {status.data, status.data + status.size};
  }

  void blocked(std::uint32_t run, const thingdaq::settings::Record &settings) {
    using Kind = v3::CommandKind;
    using Error = constants::ErrorCode;
    send(Kind::kGetStatus, run, Error::kInternalError);
    send(Kind::kStop, run, Error::kInternalError);
    send(Kind::kStart, run, Error::kBusy);
    const auto other = thingdaq::test::rawRunSettings(packet::kGpioStreamMask);
    send(Kind::kConfigure, run, Error::kBusy, {other.data(), other.size()});
    const auto echo = send(Kind::kGetSettings, run).payload;
    expect(echo.size == v3::kSettingsResponsePayloadSize &&
               std::equal(settings.begin(), settings.end(), echo.data + v3::kSettingsResponseSettingsOffset),
           "pending rollback preserves applied settings");
    expect(firmware.physicalDrainPending() && !firmware.packetSnapshot().ready_for_start &&
               firmware.packetSnapshot().pending_frames == 0U, "no rejected data to drain");
  }
};

// Exercise both the production rings and the target adapters with identical requests.
template <class Complete>
void transitionMatrix(WireVisit &visit, const char *backend, Complete complete) {
  using Kind = v3::CommandKind;
  using Error = constants::ErrorCode;
  auto &firmware = visit.firmware;
  auto &stream = visit.stream;
  unsigned reported = 0U;
  for (unsigned pass : {1U, 2U}) {
    for (unsigned from : {8U, 16U, 0U, 108U, 116U}) {
      for (unsigned to : {0U, 8U, 16U, 108U, 116U}) {
        if (from == to) continue;
        if (((from == 8 || from == 16) && to == 108) ||
            (from == 0 && to > 100)) ++reported;
        for (unsigned mode : {from, to}) {
          const bool adc_on = mode == 0 || mode > 100;
          const auto width = static_cast<std::uint8_t>(mode % 100);
          const auto settings = thingdaq::test::rawRunSettings(
              !width ? packet::kAdcStreamMask :
              adc_on ? packet::kAllStreamMask : packet::kGpioStreamMask,
              width ? width : 8U);
          auto run = firmware.runId();
          std::cerr << backend << " pass=" << pass << " pair=" << from << "->" << to
                    << " adc=" << adc_on << " gpio=" << unsigned(width);
          for (auto kind : {Kind::kConfigure, Kind::kGetSettings, Kind::kStart}) {
            if (kind == Kind::kStart) ++run;
            const auto reply = visit.send(kind, run, Error::kOk, kind == Kind::kConfigure
                ? wire::ByteView{settings.data(), settings.size()} : wire::ByteView{});
            std::cerr << " req=" << visit.id << "/" << unsigned(responseError(reply));
            assert(reply.payload.size == v3::kSettingsResponsePayloadSize &&
                   std::equal(settings.begin(), settings.end(),
                              reply.payload.data + v3::kSettingsResponseSettingsOffset));
          }
          assert(firmware.runId() == run && firmware.state() == constants::DeviceState::kRunning);
          stream.output.clear();
          complete(adc_on, width);
          assert(drain(firmware, stream).quiescent);
          constexpr auto size = thingdaq::settings::kRawFrameBytes;
          assert(stream.output.size() == size * (unsigned(adc_on) + unsigned(width != 0)));
          unsigned seen = 0;
          for (std::size_t i = 0; i < stream.output.size(); i += size) {
            wire::ByteView frame{stream.output.data() + i, size};
            std::uint32_t epoch{}, seq{}, count{};
            std::uint64_t ticks{};
            assert((frame.data[v3::kHeaderFlagsOffset] & unsigned(v3::FrameFlag::kEpochStart)) &&
                   wire::validV3DataView(frame) &&
                   wire::loadU32(frame, v3::kHeaderRunIdOffset, epoch) && epoch == run &&
                   wire::loadU32(frame, v3::kHeaderSequenceOffset, seq) && seq == 0 &&
                   wire::loadU64(frame, v3::kHeaderFirstSampleTicksOffset, ticks) && ticks == 0 &&
                   wire::loadU32(frame, v3::kHeaderItemCountOffset, count) && count);
            seen |= frame.data[v3::kHeaderKindOffset];
            std::cerr << " items=" << count << " ticks=" << ticks;
          }
          assert(seen == settings[v3::kSettingsStreamMaskOffset]);
          visit.send(Kind::kStop, run);
          visit.stopped(run);
          assert(firmware.packetSnapshot().ready_for_start && !firmware.physicalDrainPending());
          std::cerr << " run=" << run << " STOPPED/0 released=1" << std::endl;
        }
      }
    }
  }
  assert(reported == 8 && firmware.runId() == 80);
  visit.send(Kind::kStart, 81);
  visit.send(Kind::kStart, 81, Error::kInvalidState);
  visit.send(Kind::kStop, 81);
  visit.stopped(81);
}

void testRingTransitions() {
  FakeCdcStream stream;
  stream.max_read_size = 128U;
  stream.max_write_size = constants::kDataFrameBytes;
  packet::OwnedPacketBufferStorage storage;
  FakeTickClock clock;
  std::vector<std::string> operations;
  ReadyAdcPlatform converters;
  adc::Initializer initializer{converters};
  LifecycleTriggerPlatform trigger{operations};
  adc_trigger::Scheduler triggers{trigger};
  thingdaq::test::FakeSchedulePlatform platform;
  thingdaq::variable_rate::Scheduler rates{platform};
  thingdaq::test::RuntimeAdc capture;
  thingdaq::test::RuntimeGpio8 gpio8;
  thingdaq::test::RuntimeGpio16 gpio16;
  adc_packer::AdcFramePacker adc_frames{capture};
  gpio_packer::PackedBufferStorage packed{};
  gpio_packer::GpioBatchPacker gpio_frames{gpio8, packed};
  thingdaq::gpio_aux_packer::AuxiliaryBatchPacker paired_frames{gpio16};
  app::FirmwareRuntime firmware{
      stream, storage, clock, synthetic::Mode::kRealtime, nullptr, nullptr,
      &gpio8, &gpio_frames, nullptr, &initializer, &triggers, &capture,
      &adc_frames, &rates, &gpio16, &paired_frames};
  assert(firmware.begin(12345678U));
  std::uint32_t id{};
  WireVisit visit{firmware, stream, id};
  transitionMatrix(visit, "ring", [&](bool analog, unsigned width) {
    if (analog) capture.complete();
    if (width == 8) gpio8.complete();
    if (width == 16) gpio16.complete();
  });
}

void exerciseRejectedEpoch(unsigned gpio_width, bool permanent = false) {
  using Kind = thingdaq::protocol_v3::CommandKind;
  using Rate = thingdaq::protocol_v2::RateProfile;
  FakeCdcStream stream;
  stream.max_read_size = 128U;
  stream.max_write_size = constants::kDataFrameBytes;
  packet::OwnedPacketBufferStorage storage;
  FakeTickClock clock;
  std::vector<std::string> operations;
  ReadyAdcPlatform converters;
  adc::Initializer initializer{converters};
  LifecycleTriggerPlatform trigger{operations};
  adc_trigger::Scheduler triggers{trigger};
  thingdaq::test::FakeSchedulePlatform platform;
  thingdaq::variable_rate::Scheduler rates{platform};
  thingdaq::test::RuntimeAdc capture;
  thingdaq::test::RuntimeGpio8 gpio8;
  thingdaq::test::RuntimeGpio16 gpio16;
  adc_packer::AdcFramePacker adc_frames{capture};
  gpio_packer::PackedBufferStorage packed{};
  gpio_packer::GpioBatchPacker gpio_frames{gpio8, packed};
  thingdaq::gpio_aux_packer::AuxiliaryBatchPacker paired_frames{gpio16};
  app::FirmwareRuntime firmware{
      stream, storage, clock, synthetic::Mode::kRealtime, nullptr, nullptr,
      &gpio8, &gpio_frames, nullptr, &initializer, &triggers, &capture,
      &adc_frames, &rates, &gpio16, &paired_frames};
  constexpr auto previous = Rate::kAdc500khzGpio2mhz;
  expect(firmware.begin(12345678U) && rates.configure(previous).ok(),
         "rollback starts with a distinct verified schedule");
  const auto settings = thingdaq::test::rawRunSettings(
      gpio_width ? packet::kAllStreamMask : packet::kAdcStreamMask,
      gpio_width == 16U ? 16U : 8U);
  stream.appendInput(v3Request(Kind::kConfigure, 1U, {settings.data(), settings.size()}));
  expect(drain(firmware, stream).quiescent, "configure hardware rollback case");
  stream.output.clear();
  operations.clear();
  auto complete = [&]() {
    capture.complete();
    if (gpio_width == 8U) gpio8.complete();
    if (gpio_width == 16U) gpio16.complete();
  };
  std::uint32_t id = 100U;
  WireVisit wire_visit{firmware, stream, id};
  wire_visit.send(Kind::kStart, 1U);
  complete();
  stream.output.clear();
  stream.appendInput(v3Request(Kind::kStop, ++id));
  expect(drain(firmware, stream).quiescent, "drain completed seed buffers");
  constexpr auto stop_bytes = v3::kHeaderSize + v3::kStopResponsePayloadSize + 4U;
  wire::DecodedFrame draining{};
  assert(stream.output.size() > stop_bytes &&
         wire::decodeFrame({stream.output.data(), stop_bytes}, draining).ok());
  checkReply(draining, Kind::kStop, id, 1U, constants::ErrorCode::kOk);
  std::uint32_t pending{};
  expect(draining.payload.data[v3::kStatusResponseStateOffset] ==
             static_cast<unsigned>(v3::DeviceState::kDraining) &&
             wire::loadU32(draining.payload, v3::kStatusResponsePendingFramesOffset, pending) &&
             pending > 0U, "ordinary STOP reports positive-frame DRAINING");
  const auto prior = wire_visit.stopped(1U);
  std::uint64_t produced{};
  assert(wire::loadU64({prior.data(), prior.size()}, v3::kStatusResponseAdcFramesProducedOffset,
                       produced) && produced == 1U);
  const auto generation = firmware.statistics().generation();
  assert(rates.configure(previous).ok());
  stream.output.clear();
  operations.clear();
  capture.stop_calls = gpio8.stop_calls = gpio16.stop_calls = 0U;
  trigger.arm_ok = trigger.stop_ok = false;
  trigger.trigger_hook = [&](bool enabled) {
    capture.triggers_live = enabled;
    if (enabled && !trigger.arm_ok) complete();  // Before the final readback.
  };
  stream.appendInput(v3Request(Kind::kStart, 2U));
  const auto failed = firmware.service();
  expect(failed.internal_error && failed.recovered_to_idle &&
             firmware.state() == constants::DeviceState::kIdle &&
             firmware.physicalDrainPending() && !failed.packet_production_stopped &&
             !firmware.packetSnapshot().ready_for_start && !adc_frames.readyForStart() &&
             capture.rawSnapshot().ready_depth == 1U && capture.triggers_live &&
             capture.stop_calls == 0U && gpio8.stop_calls == 0U && gpio16.stop_calls == 0U &&
             rates.selected().profile == Rate::kAdc1mhzGpio1mhz,
         "rejected START retains the packet epoch and DMA until trigger shutdown");
  const auto before = operations.size();
  const auto retry = firmware.service();
  expect(retry.physical_drain_pending && operations.size() == before + 1U &&
             operations.back() == "trigger_stop" &&
             capture.stop_calls == 0U && firmware.packetSnapshot().pending_frames == 0U,
         "empty foreground loop retries trigger STOP exactly once");
  trigger.arm_ok = true;
  stream.appendInput(v3Request(Kind::kStart, 3U));
  firmware.service();
  const auto rejected = decodeOutput(stream.output);
  assert(rejected.size() == 2U);
  checkReply(rejected.front(), Kind::kStart, 2U, 1U, constants::ErrorCode::kInternalError);
  expect(rejected[1].header.request_id == 3U &&
             responseError(rejected[1]) == constants::ErrorCode::kBusy &&
             firmware.runId() == 1U &&
             std::count(operations.begin(), operations.end(), "trigger_arm") == 1,
         "USB sees failed START then BUSY and no data from the rejected epoch");

  stream.appendInput(v3Request(Kind::kStop, 4U));
  const auto explicit_stop = firmware.service();
  const auto responses = decodeOutput(stream.output);
  expect(explicit_stop.internal_error && explicit_stop.physical_drain_pending &&
             operations.size() == before + 3U && capture.stop_calls == 0U &&
             responses.size() == 3U && responses.back().header.request_id == 4U &&
             responseError(responses.back()) == constants::ErrorCode::kInternalError,
         "explicit STOP retries once and cannot claim stopped while PIT is live");
  wire_visit.blocked(1U, settings);
  expect(firmware.statistics().generation() == generation, "PIT wait preserves generation");
  app::SerialQueryBuffers buffers{};
  app::SerialQueryPort serial{buffers};
  FakeCdcStream observer;
  observer.max_read_size = observer.max_write_size = 128U;
  observer.appendInput(v3Request(Kind::kGetStatus, 1U));
  for (unsigned i = 0; i < 8U; ++i) serial.service(firmware, observer, 1U);
  const auto observed = decodeOutput(observer.output);
  assert(observed.size() == 1U);
  checkReply(observed.front(), Kind::kGetStatus, 1U, 1U, constants::ErrorCode::kInternalError);
  trigger.stop_ok = true;
  capture.refuse_stop = true;
  const auto refused = firmware.service();
  expect(!capture.triggers_live && capture.live_stop_calls == 0U &&
             capture.stop_calls == 1U &&
             !refused.adc_capture_stopped && firmware.physicalDrainPending() &&
             gpio8.stop_calls == unsigned(gpio_width == 8U) &&
             gpio16.stop_calls == unsigned(gpio_width == 16U) &&
             rates.selected().profile != previous && !firmware.packetSnapshot().ready_for_start,
         "DMA refusal retains ownership after stopping the common clock and selected GPIO");
  wire_visit.blocked(1U, settings);
  stream.output.clear();
  capture.refuse_stop = false;
  platform.rollback_ok = !permanent;
  const auto attempts = platform.begin_calls;
  const auto checkAttempts = [&](unsigned failed, unsigned committed) {
    expect(platform.begin_calls == attempts + failed + committed &&
               platform.apply_calls == platform.begin_calls &&
               platform.readback_calls == platform.begin_calls &&
               platform.rollback_calls == failed && platform.commit_calls == attempts + committed,
           "count only actual scheduler platform transactions");
  };
  platform.corrupt_readback = true;
  const auto restore = firmware.service();
  expect(restore.adc_capture_stopped && !restore.rate_restored &&
             firmware.physicalDrainPending() && platform.rollback_calls == 1U &&
             !firmware.packetSnapshot().ready_for_start &&
             capture.rawSnapshot().quiescent && gpio8.rawSnapshot().quiescent &&
             gpio16.rawSnapshot().quiescent &&
             capture.rawSnapshot().progress.buffers_released == 1U &&
             gpio8.rawSnapshot().progress.buffers_released == unsigned(gpio_width == 8U) &&
             gpio16.rawSnapshot().progress.buffers_released == unsigned(gpio_width == 16U),
         "discard ready leases without packetization and retain failed rate restoration");
  const auto stops = capture.stop_calls;
  checkAttempts(1U, 0U);
  expect(rates.faulted() == permanent && platform.active == permanent &&
             restore.internal_error == permanent, "failed rollback reports terminal scheduler fault");
  for (unsigned i = 0; i < 3U; ++i) {
    const auto visit = firmware.service();
    expect(visit.internal_error == permanent && visit.physical_drain_pending &&
               !visit.packet_production_stopped && capture.stop_calls == stops,
           "bounded retry or stable terminal fault without double release");
    checkAttempts(permanent ? 1U : 2U + i, 0U);
  }
  wire_visit.blocked(1U, settings);
  checkAttempts(permanent ? 1U : 9U, 0U);
  platform.corrupt_readback = false;
  platform.rollback_ok = true;
  if (permanent) {
    wire_visit.blocked(1U, settings);
    checkAttempts(1U, 0U);
    expect(rates.faulted() && platform.active && firmware.service().internal_error &&
               firmware.statistics().generation() == generation && capture.stop_calls == stops &&
               !firmware.packetSnapshot().ready_for_start, "permanent fault requires reset");
    return;
  }
  const auto recovered = firmware.service();
  checkAttempts(9U, 1U);
  expect(recovered.rate_restored && rates.selected().profile == previous &&
             recovered.packet_production_stopped && !firmware.physicalDrainPending() &&
             firmware.packetSnapshot().ready_for_start && capture.stop_calls == stops &&
             gpio8.stop_calls == unsigned(gpio_width == 8U) &&
             gpio16.stop_calls == unsigned(gpio_width == 16U) &&
             decodeOutput(stream.output).size() == 1U,
         "verified rate restoration releases the epoch without repeated DMA stops");

  expect(wire_visit.stopped(1U) == prior && firmware.statistics().generation() == generation,
         "rejection preserves all STATUS counters and diagnostics");
  stream.output.clear();
  stream.appendInput(v3Request(Kind::kStart, 6U));
  expect(drain(firmware, stream).quiescent && firmware.runId() == 2U &&
             firmware.statistics().generation() == generation + 1U &&
             firmware.state() == constants::DeviceState::kRunning &&
             decodeOutput(stream.output).size() == 1U,
         "next START succeeds with no stale data");
  if (firmware.state() != constants::DeviceState::kRunning) return;
  // The rejected DMA buffers contained zeroes. Mark the new samples so a
  // stale buffer reframed under the next run ID also fails the test.
  stream.output.clear();
  for (auto &buffer : capture.storage.buffers) buffer.pairs[0].adc0 = 0x34U;
  for (auto &buffer : gpio8.storage.buffers) buffer.words[0] = 0xFFFFFFFFU;
  for (auto &buffer : gpio16.storage.primary) buffer.words[0] = 0xFFFFFFFFU;
  complete();
  namespace v3 = thingdaq::protocol_v3;
  constexpr auto size = thingdaq::settings::kRawFrameBytes;
  expect(drain(firmware, stream).quiescent &&
             stream.output.size() == size * (gpio_width ? 2U : 1U) &&
             firmware.packetSnapshot().sources[0].frames_transmitted == 1U &&
             firmware.packetSnapshot().sources[1].frames_transmitted == unsigned(gpio_width != 0U),
         "USB receives one fresh frame per enabled source");
  for (std::size_t offset = 0U; offset + size <= stream.output.size(); offset += size) {
    const wire::ByteView frame{stream.output.data() + offset, size};
    std::uint32_t run = 0U, sequence = 0U;
    const auto kind = static_cast<v3::FrameKind>(frame.data[v3::kHeaderKindOffset]);
    expect(wire::validV3DataView(frame) &&
               wire::loadU32(frame, v3::kHeaderRunIdOffset, run) && run == 2U &&
               wire::loadU32(frame, v3::kHeaderSequenceOffset, sequence) && sequence == 0U &&
               frame.data[v3::kHeaderSize + v3::kDataPrefixBytes] ==
                   (kind == v3::FrameKind::kAdcData ? 0x34U : 0xFFU),
           "only new samples appear under the accepted run ID at sequence zero");
  }
  stream.output.clear();
  stream.appendInput(v3Request(Kind::kStop, 7U));
  expect(drain(firmware, stream).quiescent && firmware.packetSnapshot().ready_for_start &&
             decodeOutput(stream.output).size() == 1U,
         "normal STOP remains reusable");
}

void testIndependentSerialQueries() {
  namespace v3 = thingdaq::protocol_v3;
  using Kind = v3::CommandKind;
  using Error = constants::ErrorCode;
  FakeCdcStream vendor, serial;
  FakeTickClock clock;
  packet::OwnedPacketBufferStorage storage;
  app::FirmwareRuntime firmware{vendor, storage, clock};
  app::SerialQueryBuffers buffers;
  app::SerialQueryPort port{buffers};
  unsigned generation = 1;
  auto visit = [&] {
    firmware.service();
    const auto reads = serial.read_calls, writes = serial.write_calls;
    port.service(firmware, serial, generation);
    expect(serial.read_calls - reads <= 1 && serial.write_calls - writes <= 1 &&
           serial.largest_read_request <= 64 && serial.largest_write_request <= 64,
           "one bounded CDC read and write per acquisition visit");
  };
  static thingdaq::carrier::Snapshot observation;
  static unsigned queries;
  observation = {v3::CarrierMode::kAuto, v3::CarrierPath::kDirect,
                 v3::CarrierProbe::kUnstable, v3::CarrierFault::kNone};
  queries = 0;
  expect(firmware.begin(1717, [] {
    ++queries;
    return observation;
  }), "composite runtime boots");
  vendor.appendInput(v3Request(Kind::kGetCarrier, 10));
  expect(drain(firmware, vendor).quiescent, "stopped owner reads direct selection");
  const auto direct = decodeOutput(vendor.output);
  expect(queries == 1 && direct.size() == 1 && direct[0].header.run_id == 0 &&
         direct[0].payload.size == v3::kCarrierResponsePayloadSize &&
         direct[0].payload.data[v3::kCarrierResponsePathOffset] == 1 &&
         direct[0].payload.data[v3::kCarrierResponseProbeOffset] == 2,
         "direct selection retains the unstable probe result");
  vendor.output.clear();
  // Supply a separate buffered scenario to both ports for the active run.
  observation = {v3::CarrierMode::kStrict, v3::CarrierPath::kBuffered,
                 v3::CarrierProbe::kMatch, v3::CarrierFault::kNone};
  auto settings = thingdaq::settings::kBuildDefaults;
  settings[v3::kSettingsSourceOffset] = 1;
  const auto configure = v3Request(Kind::kConfigure, 1, {settings.data(), settings.size()});
  vendor.appendInput(configure);
  vendor.appendInput(v3Request(Kind::kStart, 2));
  serial.appendInput(v3Request(Kind::kGetCapabilities, 1));
  serial.available_write_size = 0;
  for (int i = 0; i < 20; ++i) visit();
  expect(firmware.state() == constants::DeviceState::kRunning && serial.output.empty(),
         "vendor can start with a stalled CDC reply");
  clock.ticks += 64000;
  for (int i = 0; i < 1000 && !firmware.packetSnapshot().sources[0].items_transmitted; ++i)
    visit();
  expect(drain(firmware, vendor).quiescent, "vendor drains sample data while CDC is stalled");
  expect(firmware.packetSnapshot().sources[0].items_transmitted > 0, "vendor accepted ADC samples");
  const auto before = firmware.statistics().snapshot();
  // GET_STATUS publishes the latest packet totals into the statistics mirror.
  const auto produced = firmware.packetSnapshot().sources[0].items_produced;

  observation.fault = v3::CarrierFault::kOe;
  vendor.output.clear();
  vendor.appendInput(v3Request(Kind::kGetCarrier, 11));
  serial.appendInput(v3Request(Kind::kInfo, 2));
  serial.appendInput(v3Request(Kind::kGetSettings, 3));
  serial.appendInput(v3Request(Kind::kGetStatus, 4));
  serial.appendInput(v3Request(Kind::kGetStatus, 4));
  serial.appendInput(v3Request(Kind::kStart, 5));
  serial.appendInput(v3Request(Kind::kStop, 6));
  serial.appendInput(v3Request(Kind::kConfigure, 7, {settings.data(), settings.size()}));
  serial.appendInput(emptyRequest(constants::FrameKind::kResetStatsRequest, 8));
  serial.appendInput(v3Request(Kind::kGetCarrier, 11));
  serial.appendInput(v3Request(Kind::kGetCarrier, 11));
  serial.max_read_size = serial.available_write_size = serial.max_write_size = 1024;
  for (int i = 0; i < 600; ++i) visit();
  const auto replies = decodeOutput(serial.output);
  const Error expected[] = {Error::kOk, Error::kOk, Error::kOk, Error::kOk,
                            Error::kInvalidRequestId, Error::kUnsupportedConfiguration,
                            Error::kUnsupportedConfiguration, Error::kUnsupportedConfiguration,
                            Error::kUnsupportedConfiguration, Error::kOk,
                            Error::kInvalidRequestId};
  const unsigned ids[] = {1, 2, 3, 4, 4, 5, 6, 7, 8, 11, 11};
  expect(replies.size() == std::size(ids), "CDC returns exactly one checked frame per command");
  if (replies.size() == std::size(ids)) {
    for (std::size_t i = 0; i < replies.size(); ++i)
      expect(replies[i].header.request_id == ids[i] && replies[i].header.run_id == 1 &&
             responseError(replies[i]) == expected[i], "CDC error and correlation match");
    expect(replies[0].payload.size == v3::kCapabilitiesResponsePayloadSize &&
           replies[1].payload.size == v3::kInfoResponsePayloadSize &&
           replies[1].payload.data[v3::kInfoResponseHardwareSerialOffset] == '1' &&
           replies[2].payload.data[v3::kSettingsResponseSettingsOffset + v3::kSettingsSourceOffset] == 1,
           "CDC reports capabilities, identity and live vendor settings");
    const auto bulk = decodeOutput(vendor.output);
    const auto& carrier = replies[9];
    expect(queries == 3 && bulk.size() == 1 && bulk[0].header.run_id == 1 &&
           bulk[0].header.request_id == 11 && bulk[0].header.kind == carrier.header.kind &&
           static_cast<v3::FrameKind>(carrier.header.kind) == v3::FrameKind::kGetCarrierResponse &&
           carrier.payload.size == v3::kCarrierResponsePayloadSize &&
           carrier.payload.data[v3::kCarrierResponseFaultOffset] == 1 &&
           carrier.payload.data[v3::kCarrierResponsePathOffset] == 2 &&
           bulk[0].payload.size == carrier.payload.size &&
           std::equal(carrier.payload.data, carrier.payload.data + carrier.payload.size,
                      bulk[0].payload.data),
           "bulk and CDC see the same latched fault with independent request histories");
    std::uint64_t items = 0;
    expect(replies[3].payload.data[v3::kStatusResponseStateOffset] ==
               static_cast<unsigned>(v3::DeviceState::kRunning) &&
           wire::loadU64(replies[3].payload, v3::kStatusResponseAdcItemsProducedOffset, items) &&
           items == firmware.packetSnapshot().sources[0].items_produced && items != 0,
           "CDC status reports the running vendor counters");
  }
  const auto after = firmware.statistics().snapshot();
  expect(after.commands_accepted == before.commands_accepted &&
         after.commands_rejected == before.commands_rejected && after.generation == before.generation,
         "CDC and carrier queries preserve owner counters");
  expect(firmware.packetSnapshot().sources[0].items_produced == produced &&
         vendor.session_open && !vendor.closing && firmware.runId() == 1 &&
         firmware.state() == constants::DeviceState::kRunning,
         "observer leaves acquisition and vendor ownership intact");

  serial.output.clear();
  serial.max_write_size = 11;
  serial.appendInput(v3Request(Kind::kGetCapabilities, 9));
  for (int i = 0; i < 10 && serial.output.empty(); ++i) visit();
  expect(serial.output.size() == serial.max_write_size, "CDC response is partially sent");
  serial.output.clear();
  ++generation;  // DTR dropped and rose between foreground visits.
  serial.appendInput(v3Request(Kind::kInfo, 9));
  for (int i = 0; i < 40; ++i) visit();
  const auto reopened = decodeOutput(serial.output);
  expect(reopened.size() == 1 && reopened[0].header.request_id == 9 &&
         responseError(reopened[0]) == Error::kOk, "new CDC session drops old tail and reuses ID");

  serial.session_open = false;
  visit();
  expect(firmware.state() == constants::DeviceState::kRunning && firmware.runId() == 1,
         "DTR close leaves vendor capture running");
  vendor.output.clear();
  vendor.appendInput(v3Request(Kind::kGetStatus, 2));
  vendor.appendInput(v3Request(Kind::kStop, 9));
  expect(drain(firmware, vendor).quiescent, "owner stops normally");
  const auto owner = decodeOutput(vendor.output);
  expect(owner.size() == 2 && responseError(owner[0]) == Error::kInvalidRequestId &&
         owner[1].header.request_id == 9 && responseError(owner[1]) == Error::kOk &&
         firmware.state() == constants::DeviceState::kIdle, "CDC reopen preserves vendor replay window");
}

void testVendorRecoveryDuringV3Data() {
  namespace v3 = thingdaq::protocol_v3;
  FakeCdcStream stream;
  FakeTickClock clock;
  packet::OwnedPacketBufferStorage storage;
  app::FirmwareRuntime firmware{stream, storage, clock};
  expect(firmware.begin(1717), "vendor recovery boots");
  auto settings = thingdaq::settings::kBuildDefaults;
  settings[v3::kSettingsSourceOffset] = 1;  // synthetic
  auto send = [&](v3::CommandKind kind, std::uint32_t id, wire::ByteView payload = {}) {
    stream.appendInput(v3Request(kind, id, payload));
  };
  send(v3::CommandKind::kConfigure, 1, {settings.data(), settings.size()});
  send(v3::CommandKind::kStart, 2);
  expect(drain(firmware, stream).quiescent && firmware.runId() == 1, "start vendor run");
  clock.ticks += 64000;
  for (unsigned i = 0; i < 5; ++i) firmware.service();
  const auto before = firmware.packetSnapshot();
  expect(before.pending_frames && firmware.transportSnapshot().active_frame_bytes_sent,
         "disconnect during a partially accepted v3 frame");
  stream.session_open = false;
  const auto end_of_output = stream.output.size();
  stream.closing = true;
  for (unsigned i = 0; i < board::kPacketBufferCount && stream.closing; ++i)
    firmware.service();
  const auto summary = stream.final_run;
  expect(!stream.closing && firmware.state() == constants::DeviceState::kIdle &&
         firmware.packetSnapshot().ready_for_start && !firmware.syntheticSnapshot().running,
         "vendor close stops acquisition and releases all pages");
  expect(summary.run_id == 1 && summary.adc_pairs_accepted + summary.adc_pairs_dropped ==
         before.sources[0].items_produced && summary.gpio_samples_accepted +
         summary.gpio_samples_dropped == before.sources[1].items_produced &&
         summary.adc_pairs_dropped + summary.gpio_samples_dropped > 0,
         "closed run accounts for accepted and abandoned logical samples");
  expect(stream.output.size() == end_of_output, "no old bytes during cleanup");
  stream.output.clear();
  stream.session_open = true;
  send(v3::CommandKind::kInfo, 1);
  expect(drain(firmware, stream).quiescent, "new owner reuses a request ID");
  const auto frames = decodeOutput(stream.output);
  expect(frames.size() == 1 && frames[0].header.request_id == 1 &&
         frames[0].payload.data[0] == 0, "new session starts at a clean frame boundary");
}

void testV3ControlsTraverseRuntimeAndUsbQueue() {
  namespace v3 = thingdaq::protocol_v3;
  FakeCdcStream stream{};
  stream.max_write_size = 7U;
  packet::OwnedPacketBufferStorage storage{};
  FakeTickClock clock{};
  app::FirmwareRuntime firmware{stream, storage, clock};
  expect(firmware.begin(12345678U), "v3 runtime boots");
  const std::uint8_t kinds[] = {16U, 28U, 29U, 17U, 19U, 20U, 18U};
  std::uint32_t id = 1U;
  for (const auto kind : kinds) {
    wire::FrameFields fields{};
    fields.version = 3U;
    fields.kind = static_cast<constants::FrameKind>(kind);
    fields.request_id = id++;
    wire::CommandFrame request{};
    const auto &defaults = thingdaq::settings::kBuildDefaults;
    const wire::ByteView payload = kind == 17U
        ? wire::ByteView{defaults.data(), defaults.size()} : wire::ByteView{};
    expect(wire::encodeFrame(fields, payload, request).ok(), "encode v3 runtime command");
    stream.appendInput(request);
  }
  expect(drain(firmware, stream).quiescent, "v3 controls drain fragmented USB");
  const auto frames = decodeOutput(stream.output);
  expect(frames.size() == 7U, "all v3 response kinds admitted to USB queue");
  for (std::size_t i = 0U; i < frames.size() && i < 7U; ++i) {
    expect(frames[i].header.version == 3U && frames[i].header.request_id == i + 1U &&
           static_cast<std::uint8_t>(frames[i].header.kind) == (kinds[i] | 0x80U),
           "v3 control correlation survives partial writes");
    expect(frames[i].payload.data[0] == (kinds[i] == 18U ? 1U : 0U),
           "only public acquisition remains gated");
  }
  if (frames.size() == 7U)
    expect(frames[1].header.payload_length == v3::kCapabilitiesResponsePayloadSize,
           "complete 1404-byte capabilities payload reaches USB");
  expect(firmware.state() == constants::DeviceState::kIdle && firmware.runId() == 0U,
         "v3 controls never start legacy acquisition");
}

}  // namespace

int main() {
  testRingTransitions();
  testV3ControlsTraverseRuntimeAndUsbQueue();
  testVendorRecoveryDuringV3Data();
  testIndependentSerialQueries();
  testHealthTraversesParserRuntimeAndUsbQueue();
  testTemperatureTraversesParserRuntimeAndUsbQueue();
  testCompleteControlPlane();
  testResetStatsWaitsForOlderControlResponses();
  testSyntheticDataCountersReachStatus();
  testStartupSchedulingJitterFitsPacketPool();
  testTransmitVisitsInterleaveAcquisitionWork();
  testStopDrainGatesNextStartAndPreventsStaleRunData();
  testAcquisitionControllerAuditsBothPhysicalEnginesAtomically();
  testCombinedControllerUsesOneEpochAndDeterministicLifecycle();
  testCombinedStartRollsBackEveryPreparedOwner();
  testCombinedStartRollbackMatrixCoversEveryAdmissionPoint();
  testRollbackRetainsControllerReservation();
  for (unsigned width : {0U, 8U, 16U}) exerciseRejectedEpoch(width);
  exerciseRejectedEpoch(16U, true);
  testPhysicalAdcLifecycleOrdersHardwareAndDrainsCompletePairs();
  testChecksumBenchmarkRoundTripPreservesIdleAcquisitionState();
  testGpioClockRoundTripPreservesIdleAcquisitionState();
  if (failures != 0) {
    std::cerr << failures << " firmware runtime assertion(s) failed\n";
    return 1;
  }
  std::cout << "firmware runtime integration tests passed\n";
  return 0;
}
