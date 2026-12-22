#include <array>
#include <cstddef>
#include <cstdint>
#include <iostream>
#include <string>

#include "gpio_batch_packer.h"
#if THINGDAQ_GPIO4_PACKED
#include "flexio4_receive.h"
#endif
#include "gpio_raw_capture.h"
#include "packet_buffer_pipeline.h"
#include "protocol.h"
#include "statistics.h"

namespace {

namespace capture = thingdaq::gpio_capture;
namespace constants = thingdaq::protocol_v1;
namespace experimental = thingdaq::protocol_v2;
namespace layout = thingdaq::stream_layout;
namespace packet = thingdaq::packet;
namespace packer = thingdaq::gpio_packer;
namespace stats = thingdaq::stats;
namespace wire = thingdaq::protocol;

int failures = 0;

void expect(bool condition, const std::string &message) {
  if (!condition) {
    std::cerr << "FAIL: " << message << '\n';
    ++failures;
  }
}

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

  bool add(std::uint64_t first_sample, std::uint32_t sample_count) {
    if (batch_count_ >= batches_.size() || sample_count == 0U ||
        sample_count > constants::kGpioSamplesPerFrame) {
      return false;
    }
    Batch &batch = batches_[batch_count_++];
    batch.first_sample = first_sample;
    batch.sample_count = sample_count;
    for (std::size_t index = 0U; index < sample_count; ++index) {
      const std::uint64_t sample = first_sample + index;
      batch.words[index] = rawWord(
          static_cast<std::uint8_t>(sample & 0xFFU),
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

class FakeCycleCounter final : public packer::CycleCounter {
 public:
  bool begin() override {
    began = true;
    return true;
  }

  std::uint32_t read() override {
    if (next >= values.size()) {
      return values.back();
    }
    return values[next++];
  }

  std::array<std::uint32_t, 3U> values{
      0xFFFFFFF0U, 0x00000010U, 0x00000030U};
  std::size_t next = 0U;
  bool began = false;
};

struct PipelineFixture {
  packet::OwnedPacketBufferStorage packet_storage{};
  packet::PacketBufferPipeline pipeline{packet_storage};
  packer::PackedBufferStorage packed_storage{};
};

wire::DecodedFrame decodeAndRelease(packet::PacketBufferPipeline &pipeline,
                                    const std::string &message) {
  wire::DecodedFrame frame{};
  expect(wire::decodeFrame(pipeline.frontFrame(), frame).ok(), message);
  pipeline.releaseFrontFrame();
  return frame;
}

void expectPayloadRamp(const wire::DecodedFrame &frame,
                       std::uint64_t first_sample,
                       const std::string &message) {
  bool valid = frame.payload.valid() &&
               frame.payload.size == constants::kDataPayloadBytes;
  for (std::size_t index = 0U; valid && index < frame.payload.size; ++index) {
    valid = frame.payload.data[index] ==
            static_cast<std::uint8_t>((first_sample + index) & 0xFFU);
  }
  expect(valid, message);
}

void testExactMappingAndBatchPrimitive() {
  std::array<std::uint32_t, 256U> source{};
  std::array<std::uint8_t, 256U> destination{};
  for (std::size_t value = 0U; value < source.size(); ++value) {
    source[value] = rawWord(static_cast<std::uint8_t>(value),
                            static_cast<std::uint32_t>(value * 0x01010101U));
    expect(packer::packGpio2Word(source[value]) == value,
           "scalar mapping preserves D6-D13 user order");
  }
  expect(packer::packGpio2Batch(source.data(), source.size(),
                                destination.data(), destination.size()) ==
             source.size(),
         "batch mapping writes one byte for every raw word");
  for (std::size_t value = 0U; value < destination.size(); ++value) {
    expect(destination[value] == value,
           "batch output matches every possible packed GPIO byte");
  }
  expect(packer::packGpio2Batch(source.data(), source.size(),
                                destination.data(), destination.size() - 1U) ==
             0U,
         "batch mapping rejects a short destination");
}

void testDisabledExperimentalProfileRetainsOneBankPacker() {
  {
    FakeRawSource source{};
    expect(source.add(0U, constants::kGpioSamplesPerFrame) &&
               source.add(constants::kGpioSamplesPerFrame,
                          constants::kGpioSamplesPerFrame),
           "prepare two reduced-rate one-bank GPIO frames");
    PipelineFixture fixture{};
    constexpr auto profile =
        experimental::RateProfile::kAdc125khzGpio500khz;
    const layout::Result selected = layout::experimental(
        experimental::AuxBankMode::kDisabled, profile);
    expect(selected.ok() &&
               fixture.pipeline.startRun(
                   39U, constants::ChecksumAlgorithm::kCrc32c,
                   packet::kGpioStreamMask, selected.layout) ==
                   packet::OperationStatus::kOk,
           "bind a DISABLED reduced-rate layout to the packet pool");
    packer::GpioBatchPacker gpio{source, fixture.packed_storage};
    expect(gpio.startRun(39U, constants::ChecksumAlgorithm::kCrc32c,
                         fixture.pipeline) ==
               packer::OperationStatus::kOk,
           "the original one-bank packer accepts DISABLED v2 profiles");
    const packer::ServiceReport serviced =
        gpio.service(fixture.pipeline, 2U, 2U);
    expect(serviced.frames_framed == 2U &&
               fixture.pipeline.serviceReadyFrames(2U).frames_promoted ==
                   2U,
           "the original one-bank path frames both reduced-rate batches");

    wire::ByteView frame = fixture.pipeline.frontFrame();
    std::uint32_t item_count = 0U;
    std::uint64_t first_ticks = 1U;
    expect(frame.size == experimental::kMaxDataFrameBytes &&
               frame.data[constants::kHeaderVersionOffset] ==
                   experimental::kProtocolVersion &&
               wire::loadU32(frame, constants::kHeaderItemCountOffset,
                             item_count) &&
               wire::loadU64(frame,
                             constants::kHeaderFirstSampleTicksOffset,
                             first_ticks) &&
               item_count == constants::kGpioSamplesPerFrame &&
               first_ticks == 0U,
           "the first one-bank frame preserves its established byte shape");
    fixture.pipeline.releaseFrontFrame();
    frame = fixture.pipeline.frontFrame();
    expect(wire::loadU64(frame,
                         constants::kHeaderFirstSampleTicksOffset,
                         first_ticks) &&
               first_ticks ==
                   constants::kGpioSamplesPerFrame * 16U,
           "the original packer timestamps with the selected GPIO period");
    fixture.pipeline.releaseFrontFrame();
    const packer::Snapshot snapshot = gpio.snapshot(fixture.pipeline);
    expect(snapshot.layout == selected.layout &&
               snapshot.progress.samples_transmitted ==
                   2U * constants::kGpioSamplesPerFrame &&
               snapshot.progress.samples_dropped == 0U,
           "one-bank profile counters conserve the unchanged item count");
    (void)gpio.stopProduction();
    (void)fixture.pipeline.stopProduction();
  }

  {
    FakeRawSource source{};
    PipelineFixture fixture{};
    const layout::Result selected = layout::experimental(
        experimental::AuxBankMode::kInput,
        experimental::RateProfile::kAdc1mhzGpio4mhz);
    expect(selected.ok() &&
               fixture.pipeline.startRun(
                   41U, constants::ChecksumAlgorithm::kCrc32c,
                   packet::kGpioStreamMask, selected.layout) ==
                   packet::OperationStatus::kOk,
           "bind an INPUT layout for the fail-closed check");
    packer::GpioBatchPacker gpio{source, fixture.packed_storage};
    expect(gpio.startRun(41U, constants::ChecksumAlgorithm::kCrc32c,
                         fixture.pipeline) ==
               packer::OperationStatus::kPipelineNotReady,
           "the one-bank packer cannot consume an auxiliary INPUT layout");
    (void)fixture.pipeline.stopProduction();
  }
}

void testPublicGpio8Blocks(thingdaq::settings::Record settings, std::uint32_t dma_count) {
  FakeRawSource source{};
  expect(source.add(0U, dma_count) && source.add(dma_count, dma_count), "two consecutive DMA blocks");
  PipelineFixture fixture{};
  settings[thingdaq::protocol_v3::kSettingsAuxBankModeOffset] = 0U;
  settings[thingdaq::protocol_v3::kSettingsGpioWidthBitsOffset] = 8U;
  settings[thingdaq::protocol_v3::kSettingsGpioPolicyOffset] = 0U;
  settings[thingdaq::protocol_v3::kSettingsAdcPolicyOffset] = 0U;
  const auto selected = thingdaq::stream_layout::publicV3(settings);
  expect(fixture.pipeline.startRun(99U, constants::ChecksumAlgorithm::kAdler32,
      packet::kGpioStreamMask, selected.layout) == packet::OperationStatus::kOk, "public GPIO8 layout starts");
  packer::GpioBatchPacker gpio{source, fixture.packed_storage};
  expect(gpio.startRun(99U, constants::ChecksumAlgorithm::kAdler32, fixture.pipeline) == packer::OperationStatus::kOk,
      "one-bank packer accepts 4032 samples");
  const auto packed = gpio.service(fixture.pipeline, 8U, 8U);
  expect(packed.frames_framed == 2U && !packed.pipeline_error && !packed.source_error,
      "two DMA blocks produce two public frames");
  expect(gpio.stopProduction().partial_samples_discarded == 2U * (dma_count - layout::kV3Gpio8Samples), "only actual incomplete tail is dropped");
  fixture.pipeline.serviceReadyFrames();
  for (std::uint64_t i = 0U; i < 2U; ++i) {
    const auto bytes = fixture.pipeline.frontFrame();
    expect(bytes.size == 4092U && wire::validV3DataView(bytes), "GPIO8 public RAW envelope");
    std::uint64_t ticks = 0U;
    wire::loadU64(bytes, 32U, ticks);
    expect(ticks == i * selected.layout.streams[1].coverage_ticks, "GPIO8 logical coverage is independent of raw DMA blocks");
    if (bytes.size != 4092U) return;
    for (std::size_t n = 0U; n < 4032U; ++n)
      expect(bytes.data[56U + n] == static_cast<std::uint8_t>((i * 4032U + n) & 255U), "continuous packed values");
    fixture.pipeline.releaseFrontFrame();
  }
}

void testRawBoundariesBecomeExactChecksummedFrames() {
  FakeRawSource source{};
  expect(source.add(0U, 17U) && source.add(17U, 2000U) &&
             source.add(2017U, 2031U) && source.add(4048U, 1U) &&
             source.add(4049U, 4047U),
         "prepare continuous batches that cross two frame boundaries");
  PipelineFixture fixture{};
  expect(fixture.pipeline.startRun(
             42U, constants::ChecksumAlgorithm::kAdler32,
             packet::kGpioStreamMask) ==
             packet::OperationStatus::kOk,
         "start packet epoch for physical GPIO");
  packer::GpioBatchPacker gpio{source, fixture.packed_storage};
  expect(gpio.startRun(42U, constants::ChecksumAlgorithm::kAdler32,
                       fixture.pipeline) == packer::OperationStatus::kOk,
         "start packer against the matching packet/checksum epoch");

  const packer::ServiceReport serviced =
      gpio.service(fixture.pipeline, 8U, 8U);
  expect(serviced.raw_buffers_consumed == 5U &&
             serviced.samples_consumed == 8096U &&
             serviced.frames_packed == 2U && serviced.frames_framed == 2U &&
             !serviced.source_error && !serviced.pipeline_error &&
             source.remaining() == 0U,
         "one cooperative visit packs arbitrary raw boundaries exactly");
  expect(fixture.pipeline.serviceReadyFrames(2U).frames_promoted == 2U,
         "common fixed ready/transmit queues accept both GPIO frames");

  const wire::DecodedFrame first =
      decodeAndRelease(fixture.pipeline, "decode first checksummed GPIO frame");
  const wire::DecodedFrame second =
      decodeAndRelease(fixture.pipeline, "decode second checksummed GPIO frame");
  const std::uint16_t epoch =
      static_cast<std::uint16_t>(constants::FrameFlag::kEpochStart);
  const std::uint16_t gaps = static_cast<std::uint16_t>(
      static_cast<std::uint16_t>(constants::FrameFlag::kGapBefore) |
      static_cast<std::uint16_t>(constants::FrameFlag::kOverrunBefore));
  expect(first.header.kind == constants::FrameKind::kGpioData &&
             first.header.run_id == 42U && first.header.sequence == 0U &&
             first.header.first_sample_ticks == 0U &&
             first.header.item_count == constants::kGpioSamplesPerFrame &&
             first.header.checksum_algorithm ==
                 constants::ChecksumAlgorithm::kAdler32 &&
             (first.header.flags & epoch) != 0U &&
             (first.header.flags & gaps) == 0U,
         "first frame carries exact run/sequence/timestamp/checksum metadata");
  expect(second.header.run_id == 42U && second.header.sequence == 1U &&
             second.header.first_sample_ticks == 8096U &&
             second.header.flags == 0U,
         "second frame starts at its first packed sample two ticks apart");
  expectPayloadRamp(first, 0U, "first frame preserves every packed sample");
  expectPayloadRamp(second, 4048U,
                    "second frame preserves every packed sample");

  const packer::Snapshot snapshot = gpio.snapshot(fixture.pipeline);
  expect(snapshot.progress.frames_produced == 2U &&
             snapshot.progress.samples_produced == 8096U &&
             snapshot.progress.frames_packed == 2U &&
             snapshot.progress.samples_packed == 8096U &&
             snapshot.progress.frames_framed == 2U &&
             snapshot.progress.samples_framed == 8096U &&
             snapshot.progress.frames_transmitted == 2U &&
             snapshot.progress.samples_transmitted == 8096U &&
             snapshot.progress.samples_dropped == 0U &&
             snapshot.raw_buffers_acquired == 5U &&
             snapshot.raw_buffers_released == 5U,
         "produced/packed/framed/transmitted counters reconcile exactly");

  const packer::StopReport stopped = gpio.stopProduction();
  expect(stopped.partial_samples_discarded == 0U &&
             stopped.packed_frames_to_drain == 0U && gpio.quiescent(),
         "STOP leaves a fully drained packer quiescent");
  fixture.pipeline.stopProduction();
}

void testRawGapAdvancesSequenceWithoutDoubleCountingStatus() {
  FakeRawSource source{};
  expect(source.add(0U, constants::kGpioSamplesPerFrame) &&
             source.add(2U * constants::kGpioSamplesPerFrame,
                        constants::kGpioSamplesPerFrame),
         "prepare one exact missing raw frame");
  PipelineFixture fixture{};
  expect(fixture.pipeline.startRun(
             51U, constants::kDefaultChecksumAlgorithm,
             packet::kGpioStreamMask) == packet::OperationStatus::kOk,
         "start raw-gap packet epoch");
  packer::GpioBatchPacker gpio{source, fixture.packed_storage};
  expect(gpio.startRun(51U, constants::kDefaultChecksumAlgorithm,
                       fixture.pipeline) == packer::OperationStatus::kOk,
         "start raw-gap packer epoch");
  const packer::ServiceReport report = gpio.service(fixture.pipeline, 2U, 2U);
  expect(report.frames_packed == 2U && report.frames_framed == 2U &&
             report.frames_dropped == 1U,
         "raw gap produces two retained frames and one exact source drop");
  expect(fixture.pipeline.serviceReadyFrames(2U).frames_promoted == 2U,
         "promote retained frames around the raw gap");
  const wire::DecodedFrame first =
      decodeAndRelease(fixture.pipeline, "decode pre-gap GPIO frame");
  const wire::DecodedFrame after =
      decodeAndRelease(fixture.pipeline, "decode post-gap GPIO frame");
  const std::uint16_t gap_flags = static_cast<std::uint16_t>(
      static_cast<std::uint16_t>(constants::FrameFlag::kGapBefore) |
      static_cast<std::uint16_t>(constants::FrameFlag::kOverrunBefore));
  expect(first.header.sequence == 0U && after.header.sequence == 2U &&
             after.header.first_sample_ticks == 16192U &&
             (after.header.flags & gap_flags) == gap_flags,
         "raw loss advances sequence, timestamp, and firmware gap metadata");

  const packer::Snapshot packed = gpio.snapshot(fixture.pipeline);
  expect(packed.progress.frames_produced == 3U &&
             packed.progress.samples_produced == 12144U &&
             packed.progress.raw_gap_samples == 4048U &&
             packed.progress.raw_drop_samples_projected == 4048U &&
             packed.progress.samples_dropped == 4048U,
         "packer reports the exact missing source sample count once");

  stats::Statistics statistics{};
  stats::DataPathProgress data_path{};
  const packet::PipelineSnapshot packet_snapshot = fixture.pipeline.snapshot();
  const packet::SourceCounters &packet_gpio =
      packet_snapshot.sources[packet::streamIndex(packet::Stream::kGpio)];
  data_path.gpio.frames_generated = packet_gpio.frames_produced;
  data_path.gpio.items_generated = packet_gpio.items_produced;
  data_path.gpio.frames_framed = packet_gpio.frames_framed;
  data_path.gpio.items_framed = packet_gpio.items_framed;
  data_path.gpio.frames_transmitted = packet_gpio.frames_transmitted;
  data_path.gpio.items_transmitted = packet_gpio.items_transmitted;
  data_path.gpio.frames_dropped = packet_gpio.frames_dropped;
  data_path.gpio.items_dropped = packet_gpio.items_dropped;
  stats::GpioRawCaptureProgress raw{};
  raw.samples_lost = 4048U;
  statistics.publishDataPath(data_path);
  statistics.publishGpioRawCapture(raw);
  statistics.publishGpioPacker(packed.progress);
  expect(statistics.snapshot().gpio_items_dropped == 4048U,
         "common STATUS projection does not count one raw gap twice");

  gpio.stopProduction();
  fixture.pipeline.stopProduction();
}

void testPackedRingPressureStaysBoundedAndVisible() {
  FakeRawSource source{};
  for (std::uint64_t frame = 0U; frame < 6U; ++frame) {
    expect(source.add(frame * constants::kGpioSamplesPerFrame,
                      constants::kGpioSamplesPerFrame),
           "prepare packed-ring pressure frame");
  }
  PipelineFixture fixture{};
  expect(fixture.pipeline.startRun(
             61U, constants::kDefaultChecksumAlgorithm,
             packet::kGpioStreamMask) == packet::OperationStatus::kOk,
         "start packed-pressure packet epoch");
  packer::GpioBatchPacker gpio{source, fixture.packed_storage};
  expect(gpio.startRun(61U, constants::kDefaultChecksumAlgorithm,
                       fixture.pipeline) == packer::OperationStatus::kOk,
         "start packed-pressure packer epoch");

  const packer::ServiceReport filled = gpio.service(fixture.pipeline, 5U, 0U);
  expect(filled.frames_packed == thingdaq::board::kGpioPackedRingDepth &&
             filled.frames_dropped == 1U &&
             gpio.snapshot(fixture.pipeline).ready_depth ==
                 thingdaq::board::kGpioPackedRingDepth,
         "fixed packed ring drops a complete fifth frame without allocation");
  const packer::ServiceReport drained = gpio.service(fixture.pipeline, 0U, 4U);
  expect(drained.frames_framed == 4U,
         "bounded framing drains the four retained packed buffers");
  const packer::ServiceReport resumed = gpio.service(fixture.pipeline, 1U, 1U);
  expect(resumed.frames_packed == 1U && resumed.frames_framed == 1U &&
             source.remaining() == 0U,
         "capture resumes after packed pressure without stale ownership");

  expect(fixture.pipeline.serviceReadyFrames(5U).frames_promoted == 5U,
         "common queues retain all non-dropped pressure frames");
  for (std::uint32_t expected_sequence : {0U, 1U, 2U, 3U, 5U}) {
    const wire::DecodedFrame frame =
        decodeAndRelease(fixture.pipeline, "decode pressure-sequence frame");
    expect(frame.header.sequence == expected_sequence,
           "packed-ring drop remains visible as one sequence skip");
    if (expected_sequence == 5U) {
      const std::uint16_t gaps = static_cast<std::uint16_t>(
          static_cast<std::uint16_t>(constants::FrameFlag::kGapBefore) |
          static_cast<std::uint16_t>(constants::FrameFlag::kOverrunBefore));
      expect(frame.header.first_sample_ticks == 40480U &&
                 (frame.header.flags & gaps) == gaps,
             "first post-pressure frame carries exact gap timestamp/flags");
    }
  }
  const packer::Snapshot snapshot = gpio.snapshot(fixture.pipeline);
  expect(snapshot.progress.packer_drop_samples == 4048U &&
             snapshot.progress.packer_drop_samples_projected == 4048U &&
             snapshot.progress.samples_dropped == 4048U &&
             snapshot.ready_high_water ==
                 thingdaq::board::kGpioPackedRingDepth,
         "pressure counters and high-water mark are exact");
  gpio.stopProduction();
  fixture.pipeline.stopProduction();
}

void testStopDrainsReadyFrameAndDiscardsOnlyPartialTail() {
  FakeRawSource source{};
  expect(source.add(0U, constants::kGpioSamplesPerFrame) &&
             source.add(constants::kGpioSamplesPerFrame, 37U),
         "prepare one complete frame followed by a partial STOP tail");
  PipelineFixture fixture{};
  expect(fixture.pipeline.startRun(
             71U, constants::kDefaultChecksumAlgorithm,
             packet::kGpioStreamMask) == packet::OperationStatus::kOk,
         "start STOP-race packet epoch");
  packer::GpioBatchPacker gpio{source, fixture.packed_storage};
  expect(gpio.startRun(71U, constants::kDefaultChecksumAlgorithm,
                       fixture.pipeline) == packer::OperationStatus::kOk,
         "start STOP-race packer epoch");

  const packer::ServiceReport filled =
      gpio.service(fixture.pipeline, 2U, 0U);
  const packer::Snapshot before_stop = gpio.snapshot(fixture.pipeline);
  expect(filled.raw_buffers_consumed == 2U &&
             filled.samples_consumed ==
                 constants::kGpioSamplesPerFrame + 37U &&
             filled.frames_packed == 1U &&
             before_stop.ready_depth == 1U &&
             before_stop.current_frame_samples == 37U &&
             before_stop.buffer_states[0] == packer::BufferState::kReady &&
             before_stop.buffer_states[1] == packer::BufferState::kFilling,
         "queue ownership separates a ready frame from its partial successor");

  const packer::StopReport stopped = gpio.stopProduction();
  const packer::Snapshot after_stop = gpio.snapshot(fixture.pipeline);
  expect(stopped.partial_samples_discarded == 37U &&
             stopped.packed_frames_to_drain == 1U &&
             after_stop.ready_depth == 1U &&
             after_stop.current_frame_samples == 0U &&
             after_stop.buffer_states[0] == packer::BufferState::kReady &&
             after_stop.buffer_states[1] == packer::BufferState::kFree &&
             !after_stop.running && !after_stop.quiescent,
         "STOP recycles only the partial tail while retaining the ready frame");
  expect(gpio.startRun(72U, constants::kDefaultChecksumAlgorithm,
                       fixture.pipeline) ==
             packer::OperationStatus::kNotQuiescent,
         "a new run cannot overtake the old run's ready frame");

  const packer::ServiceReport drained =
      gpio.service(fixture.pipeline, 8U, 1U);
  expect(drained.raw_buffers_consumed == 0U &&
             drained.frames_framed == 1U && gpio.quiescent(),
         "post-STOP service drains old ready ownership without acquiring input");
  expect(fixture.pipeline.serviceReadyFrames(1U).frames_promoted == 1U,
         "the retained STOP-race frame reaches the transmit queue");
  const wire::DecodedFrame frame =
      decodeAndRelease(fixture.pipeline, "decode retained STOP-race frame");
  expect(frame.header.run_id == 71U && frame.header.sequence == 0U &&
             frame.header.first_sample_ticks == 0U,
         "the drained frame retains its original run and timestamp epoch");

  const packer::Snapshot final = gpio.snapshot(fixture.pipeline);
  expect(final.raw_buffers_acquired == 2U &&
             final.raw_buffers_released == 2U &&
             final.progress.samples_produced ==
                 constants::kGpioSamplesPerFrame + 37U &&
             final.progress.packer_drop_samples == 37U,
         "STOP counters account the exact partial tail and balanced leases");
  fixture.pipeline.stopProduction();
}

void testRawWordDiagnosticIsExplicitAndBounded() {
  FakeRawSource source{};
  expect(source.add(0U, constants::kGpioSamplesPerFrame),
         "prepare one diagnostic raw buffer");
  capture::BoundedRawWordDiagnostic diagnostic{source};
  expect(diagnostic.acquire(0U).status ==
                 capture::OperationStatus::kInvalidDiagnosticLimit &&
             diagnostic.acquire(capture::kRawWordDiagnosticMaxSamples + 1U)
                     .status ==
                 capture::OperationStatus::kInvalidDiagnosticLimit &&
             source.remaining() == 1U,
         "raw-word troubleshooting rejects unbounded requests before ownership");
  const capture::RawWordDiagnosticAcquireResult acquired =
      diagnostic.acquire(64U);
  expect(acquired.ok() && acquired.lease.valid() &&
             acquired.lease.sample_count == 64U &&
             packer::packGpio2Word(acquired.lease.words[37U]) == 37U,
         "bounded diagnostic exposes only the requested raw-word prefix");
  expect(diagnostic.release(acquired.lease) ==
                 capture::OperationStatus::kOk &&
             source.remaining() == 0U,
         "bounded diagnostic releases the complete underlying DMA lease");
}

void testTargetProcessingProfileHandlesCounterWrap() {
  FakeRawSource source{};
  FakeCycleCounter counter{};
  PipelineFixture fixture{};
  expect(fixture.pipeline.startRun(
             81U, constants::kDefaultChecksumAlgorithm,
             packet::kGpioStreamMask) == packet::OperationStatus::kOk,
         "start packet epoch for processing profile");
  packer::GpioBatchPacker gpio{source, fixture.packed_storage, &counter};
  expect(gpio.startRun(81U, constants::kDefaultChecksumAlgorithm,
                       fixture.pipeline) == packer::OperationStatus::kOk &&
             counter.began,
         "start DWT processing profile with the GPIO epoch");
  const packer::ServiceReport report = gpio.service(fixture.pipeline, 1U, 1U);
  const packer::Snapshot snapshot = gpio.snapshot(fixture.pipeline);
  expect(report.waiting_for_raw_buffer && !report.source_error &&
             !report.pipeline_error,
         "profiled empty service retains normal bounded behavior");
  expect(snapshot.processing_elapsed_cycles == 64U &&
             snapshot.processing_active_cycles == 32U &&
             snapshot.processing_cpu_basis_points == 5000U &&
             snapshot.progress.processing_cpu_basis_points == 5000U,
         "processing profile computes a wrap-safe 50 percent DWT ratio");
  gpio.stopProduction();
  fixture.pipeline.stopProduction();
}

#if THINGDAQ_GPIO4_PACKED
void testGpio4() {
  // Independently constructed SHIFTBUF then a partially filled shifter.
  // The earliest uncommitted nibble is at 32 - 4*n, including odd tails.
  constexpr unsigned expected[] = {1, 2, 4, 8, 0, 15, 5, 10, 12, 3, 7, 11, 13, 14, 6, 9};
  for (unsigned n = 0; n <= 8; ++n) {
    std::uint32_t words[17] = {0xC3F08241, 0x96EBD75A};
    if (n && n < 8) words[1] <<= 4 * (8 - n);
    words[8 + n] = 0xDEADBEEF;
    thingdaq::flexio4::expand(words, 8 + n);
    std::uint8_t bytes[8]{};
    expect(packer::packGpio4Batch(words, 8 + n, bytes, 8) == 8 + n &&
           words[8 + n] == 0xDEADBEEF, "exact FlexIO tail extent");
    for (unsigned i = 0; i < 8 + n; ++i)
      expect(((static_cast<unsigned>(bytes[i / 2]) >> (4 * (i % 2))) & 15U) == expected[i],
             "FlexIO low-first wire order");
    if (n % 2) expect(bytes[(8 + n) / 2] < 16, "clear high padding");
  }
  // Independent PSR literals in D10..D13 logical order. All unrelated bits high.
  constexpr std::uint32_t psr[] = {0,1,4,5,2,3,6,7,8,9,12,13,10,11,14,15};
  for (unsigned pair = 0; pair < 256; ++pair) {
    const std::uint32_t words[] = {0xfffffff0U | psr[pair & 15U], psr[pair >> 4U]};
    std::uint8_t bytes[] = {0xff,0x55};
    expect(packer::packGpio4Batch(words, 2, bytes, 0) == 0 && bytes[0] == 255, "bounded write");
    expect(packer::packGpio4Batch(words, 1, bytes, 1) == 1 && bytes[0] == (pair & 15U), "odd pad");
    expect(packer::packGpio4Batch(words+1, 1, bytes, 1, 1) == 1 && bytes[0] == pair, "split pair");
    expect(packer::packGpio4Batch(words, 2, bytes, 1) == 2 && bytes[0] == pair && bytes[1] == 0x55, "pair");
  }
  volatile std::uint32_t gpr = 0xffffffffU, dir = 0xffffffffU;
  capture::selectStandardGpioInputs(gpr, dir, true);
  expect(gpr == 0xfffffff0U && dir == gpr, "only D10..D13");
  const auto record = thingdaq::settings::record(thingdaq::protocol_v3::kGpio4Configurations[2]);
  const auto selected = layout::publicV3(record);
  expect(selected.ok() && selected.layout.gpio4(), "indexed GPIO4");
  PipelineFixture fixture{};
  auto &pipe = fixture.pipeline;
  FakeRawSource source{};
  packer::GpioBatchPacker gpio{source, fixture.packed_storage};
  const auto checksum = constants::ChecksumAlgorithm::kAdler32;
  for (unsigned epoch = 1; epoch <= 2; ++epoch) {
    expect(pipe.startRun(epoch,checksum,packet::kGpioStreamMask,selected.layout) ==
           packet::OperationStatus::kOk, "pipeline restart");
    expect(gpio.startRun(epoch,checksum,pipe) == packer::OperationStatus::kOk, "restart");
    expect(source.add(0,17) && source.add(17,4032), "odd DMA boundary");
    expect(gpio.service(pipe,8,8).frames_framed == 1, "full frame");
    expect(gpio.stopProduction(4049).partial_samples_discarded == 0, "retain tail");
    expect(gpio.service(pipe,0,8).frames_framed == 1, "drain odd tail");
    pipe.serviceReadyFrames();
    for (unsigned i = 0; i < 2; ++i) {
      const auto view = pipe.frontFrame();
      const auto count = i ? 17U : 4032U;
      expect(view.size == 60U + (count+1U)/2U && wire::validV3DataView(view), "frame bounds");
      if (view.size < 61U) return;
      std::uint32_t actual = 0;
      std::uint64_t index = 0;
      wire::loadU32(view,40U,actual);
      wire::loadU64(view,32U,index);
      expect(actual == count && index == 4032U*i && view.data[44] == 3, "logical counts");
      for (unsigned j = 0; j < count; ++j)
        expect(((static_cast<unsigned>(view.data[56+j/2]) >> (4*(j%2))) & 15U) ==
               (((index+j) >> 4) & 15U), "projected value");
      if (i) {
        std::array<std::uint8_t,69> bad{};
        for (unsigned j=0; j<bad.size(); ++j) bad[j]=view.data[j];
        bad[64] |= 0x10U;
        expect(!wire::validV3DataView({bad.data(),bad.size()}), "reject dirty pad");
      }
      pipe.releaseFrontFrame();
    }
    pipe.stopProduction();
    const auto stats = pipe.sourceCounters(packet::Stream::kGpio);
    expect(stats.items_transmitted == 4049 && !stats.items_dropped, "logical STOP total");
  }
}
#endif

}  // namespace

int main() {
#if THINGDAQ_GPIO4_PACKED
  testGpio4();
#else
  expect(!thingdaq::settings::boardSupports(thingdaq::settings::record(
      thingdaq::protocol_v3::kGpio4Configurations[0])), "stock image rejects GPIO4");
#endif
  testPublicGpio8Blocks(thingdaq::settings::kBoardDefaults, constants::kGpioSamplesPerFrame);
#if THINGDAQ_EXPERIMENTAL_COMPOSITE_RATES
  for (const auto &rate : thingdaq::protocol_v3::kExperimentalRateProfiles) {
    for (const auto &row : thingdaq::protocol_v3::kExperimentalConfigurations) {
      if (row[thingdaq::protocol_v3::kSettingsRateProfileOffset] == rate[0]) {
        testPublicGpio8Blocks(thingdaq::settings::record(row), layout::kV3Gpio8Samples);
        break;
      }
    }
  }
#endif
  testExactMappingAndBatchPrimitive();
  testDisabledExperimentalProfileRetainsOneBankPacker();
  testRawBoundariesBecomeExactChecksummedFrames();
  testRawGapAdvancesSequenceWithoutDoubleCountingStatus();
  testPackedRingPressureStaysBoundedAndVisible();
  testStopDrainsReadyFrameAndDiscardsOnlyPartialTail();
  testRawWordDiagnosticIsExplicitAndBounded();
  testTargetProcessingProfileHandlesCounterWrap();
  if (failures != 0) {
    std::cerr << failures << " GPIO batch packer assertion(s) failed\n";
    return 1;
  }
  std::cout << "GPIO batch packer tests passed\n";
  return 0;
}
