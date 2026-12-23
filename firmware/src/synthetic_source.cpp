#include "synthetic_source.h"

#include <limits>

#ifdef THINGDAQ_CAPACITY_DIAGNOSTIC
#include <cstring>
#include "imxrt.h"
#endif

#include "board_config.h"

namespace thingdaq::synthetic {
namespace {

template <typename Integer>
void saturatingAdd(Integer &value, Integer amount) {
  const Integer maximum = std::numeric_limits<Integer>::max();
  value = amount > maximum - value ? maximum : value + amount;
}

template <typename Integer>
void saturatingIncrement(Integer &value) {
  saturatingAdd(value, Integer{1U});
}

constexpr std::uint16_t flag(protocol_v1::FrameFlag value) {
  return static_cast<std::uint16_t>(value);
}

}  // namespace

#if defined(__IMXRT1062__)
__attribute__((section(".flashmem.synthetic.start"), noinline, noipa, used))
#endif
OperationStatus SyntheticSource::startRun(
    std::uint32_t run_id, const protocol::Configuration &configuration,
    std::uint64_t start_clock_ticks,
    const packet::PacketBufferPipeline &pipeline) {
  if (run_id == 0U || run_id == run_id_) {
    return OperationStatus::kInvalidRunId;
  }
  const std::uint8_t known_streams =
      static_cast<std::uint8_t>(protocol_v1::StreamMask::kAdc) |
      static_cast<std::uint8_t>(protocol_v1::StreamMask::kGpio);
  if (configuration.stream_mask == 0U ||
      (configuration.stream_mask &
       static_cast<std::uint8_t>(~known_streams)) != 0U ||
      configuration.source != protocol_v1::Source::kSynthetic ||
      !protocol::isSupportedChecksum(
          configuration.data_checksum_algorithm) ||
      configuration.data_frame_bytes != (configuration.protocol_version == protocol_v3::kProtocolVersion
          ? settings::kRawFrameBytes : protocol_v1::kDataFrameBytes)) {
    return OperationStatus::kInvalidConfiguration;
  }
  if (!pipeline.acceptingFrames() || pipeline.runId() != run_id ||
      pipeline.enabledStreamMask() != configuration.stream_mask ||
      pipeline.checksumAlgorithm() !=
          configuration.data_checksum_algorithm) {
    return OperationStatus::kPipelineNotReady;
  }

  streams_ = {};
  for (std::size_t index = 0U; index < streams_.size(); ++index) {
    const auto &layout = pipeline.streamLayout(static_cast<packet::Stream>(index));
    streams_[index].item_count = layout.item_count;
    streams_[index].coverage_ticks = layout.coverage_ticks;
  }
  configuration_ = configuration;
  run_id_ = run_id;
  start_clock_ticks_ = start_clock_ticks;
  last_elapsed_ticks_ = 0U;
  service_calls_ = 0U;
  frames_framed_ = 0U;
  frames_dropped_ = 0U;
  next_stream_ = 0U;
  running_ = true;
  return OperationStatus::kOk;
}

void SyntheticSource::stop() {
  running_ = false;
}

#if defined(__IMXRT1062__) && THINGDAQ_GPIO4_PACKED
__attribute__((section(".flashmem.synthetic.service"), noinline, noipa))
#endif
ServiceReport SyntheticSource::service(
    std::uint64_t now_ticks, packet::PacketBufferPipeline &pipeline) {
  ServiceReport report{};
  if (!running_) {
    return report;
  }

  saturatingIncrement(service_calls_);
  last_elapsed_ticks_ = now_ticks - start_clock_ticks_;
  while (report.frames_generated < board::kSyntheticFramesPerLoop) {
    bool selected = false;
    const packet::Stream stream =
        selectDueStream(last_elapsed_ticks_, selected);
    if (!selected) {
      report.waiting_for_deadline = mode_ == Mode::kRealtime;
      break;
    }

    // Unpaced mode is demand-limited rather than clock-limited. It waits for
    // ownership instead of inventing drops at CPU-loop speed. Real-time mode
    // must account for every elapsed frame even when the pool is exhausted.
    if (mode_ == Mode::kUnpacedDiagnostic &&
        pipeline.freeBuffers() == 0U) {
      report.waiting_for_buffer = true;
      break;
    }

    (void)generateFrame(stream, pipeline, report);
    next_stream_ = (packet::streamIndex(stream) + 1U) % packet::kStreamCount;
  }

  if (report.frames_generated == board::kSyntheticFramesPerLoop) {
    bool selected = false;
    (void)selectDueStream(last_elapsed_ticks_, selected);
    report.work_limit_reached = selected;
  }
  return report;
}

Snapshot SyntheticSource::snapshot() const {
  Snapshot result{};
  for (std::size_t index = 0U; index < streams_.size(); ++index) {
    const StreamState &source = streams_[index];
    StreamSnapshot &destination = result.streams[index];
    destination.frames_generated = source.frames_generated;
    destination.items_generated = source.items_generated;
    destination.next_item_index =
        source.logical_frames * source.item_count;
    destination.next_frame_first_ticks =
        source.logical_frames * source.coverage_ticks;
    destination.epoch_frame_pending = source.epoch_frame_pending;
    destination.gap_before_pending = source.gap_before_pending;
  }
  result.configuration = configuration_;
  result.mode = mode_;
  result.run_id = run_id_;
  result.start_clock_ticks = start_clock_ticks_;
  result.last_elapsed_ticks = last_elapsed_ticks_;
  result.service_calls = service_calls_;
  result.frames_framed = frames_framed_;
  result.frames_dropped = frames_dropped_;
  result.next_stream = next_stream_;
  result.running = running_;
  return result;
}

bool SyntheticSource::streamEnabled(packet::Stream stream) const {
  return packet::streamEnabled(configuration_.stream_mask, stream);
}

#if defined(__IMXRT1062__) && THINGDAQ_GPIO4_PACKED
__attribute__((section(".flashmem.synthetic.due"), noinline, noipa))
#endif
bool SyntheticSource::frameDue(packet::Stream stream,
                               std::uint64_t elapsed_ticks) const {
  if (!streamEnabled(stream)) {
    return false;
  }
  if (mode_ == Mode::kUnpacedDiagnostic) {
    return true;
  }
  const StreamState &source = streams_[packet::streamIndex(stream)];
  // Compare whole periods at 8 MHz. At 12 MS/s one complete batch
  // spans exactly 2688 clock ticks. The transmitted position stays in samples.
  auto duration = source.coverage_ticks;
#if THINGDAQ_INDEXED_PAGE
  if (board_profile::indexed(static_cast<std::uint8_t>(configuration_.rate_profile))) {
    // Compare without truncating fractional batch duration (20 MS/s).
    const auto hz = board_profile::rateFor(
        static_cast<protocol_v3::RateProfile>(configuration_.rate_profile)).gpio_hz;
    const auto batches = elapsed_ticks / 8000000U * hz +
                         elapsed_ticks % 8000000U * hz / 8000000U;
    return source.logical_frames < batches / duration;
  }
#endif
  const std::uint64_t completed_frames = elapsed_ticks / duration;
  return source.logical_frames < completed_frames;
}

packet::Stream SyntheticSource::selectDueStream(
    std::uint64_t elapsed_ticks, bool &selected) const {
  for (std::size_t attempt = 0U; attempt < packet::kStreamCount; ++attempt) {
    const std::size_t index = (next_stream_ + attempt) % packet::kStreamCount;
    const packet::Stream stream = static_cast<packet::Stream>(index);
    if (frameDue(stream, elapsed_ticks)) {
      selected = true;
      return stream;
    }
  }
  selected = false;
  return packet::Stream::kAdc;
}

#if defined(__IMXRT1062__) && THINGDAQ_GPIO4_PACKED
__attribute__((section(".flashmem.synthetic.generate"), noinline, noipa))
#endif
bool SyntheticSource::generateFrame(
    packet::Stream stream, packet::PacketBufferPipeline &pipeline,
    ServiceReport &report) {
  StreamState &source = streams_[packet::streamIndex(stream)];
  const std::uint64_t first_item_index =
      source.logical_frames * source.item_count;
  const std::uint64_t first_sample_ticks =
      source.logical_frames * source.coverage_ticks;
  ++source.logical_frames;
  saturatingIncrement(source.frames_generated);
  saturatingAdd(source.items_generated,
                static_cast<std::uint64_t>(source.item_count));
  ++report.frames_generated;

  const packet::BeginFillResult begun = pipeline.beginFill(stream);
  if (!begun.ok()) {
    source.gap_before_pending = true;
    saturatingIncrement(frames_dropped_);
    ++report.frames_dropped;
    report.invariant_error =
        begun.status != packet::OperationStatus::kPoolExhausted;
    return false;
  }

  protocol::MutableByteView payload = pipeline.writablePayload(begun.handle);
  if (!payload.valid() || payload.size != pipeline.layout().wireBytes(static_cast<stream_layout::Stream>(stream), source.item_count)) {
    (void)pipeline.cancelFill(begun.handle);
    source.gap_before_pending = true;
    saturatingIncrement(frames_dropped_);
    ++report.frames_dropped;
    report.invariant_error = true;
    return false;
  }
  if (stream == packet::Stream::kAdc) {
    fillAdc(payload, first_item_index);
  } else {
    if (pipeline.layout().gpio4()) {
      // Project the upper four lanes of the alternating v3 GPIO8 pattern.
      for (std::size_t i = 0; i < payload.size; ++i)
        payload.data[i] = (source.logical_frames & 1U) ? 0U :
            ((first_item_index & 1U) ? 0xa5U : 0x5aU);
      if (source.item_count & 1U) payload.data[payload.size - 1U] &= 0xfU;
    } else fillGpio(payload, first_item_index, pipeline.streamLayout(stream).item_bytes,
             source.logical_frames - 1U);
  }

  packet::FrameCompletion completion{};
  completion.first_sample_ticks = first_sample_ticks;
  completion.flags = flag(protocol_v1::FrameFlag::kSynthetic);
  if (source.epoch_frame_pending) {
    completion.flags = static_cast<std::uint16_t>(
        completion.flags | flag(protocol_v1::FrameFlag::kEpochStart));
  }
  if (source.gap_before_pending) {
    completion.flags = static_cast<std::uint16_t>(
        completion.flags | flag(protocol_v1::FrameFlag::kGapBefore) |
        flag(protocol_v1::FrameFlag::kOverrunBefore));
  }
  completion.checksum_algorithm = configuration_.data_checksum_algorithm;
  completion.payload_bytes_written = payload.size;
  const packet::FinishFillResult finished =
      pipeline.finishFill(begun.handle, completion);
  if (!finished.ok()) {
    source.gap_before_pending = true;
    saturatingIncrement(frames_dropped_);
    ++report.frames_dropped;
    report.invariant_error = true;
    return false;
  }

  source.epoch_frame_pending = false;
  source.gap_before_pending = false;
  saturatingIncrement(frames_framed_);
  ++report.frames_framed;
  return true;
}

#if defined(__IMXRT1062__)
__attribute__((section(".flashmem.synthetic.fillAdc"), noinline, noipa, used))
#endif
void SyntheticSource::fillAdc(protocol::MutableByteView payload,
                              std::uint64_t first_pair_index) {
  for (std::size_t pair = 0U; pair < payload.size / 4U;
       ++pair) {
    const std::uint64_t index = first_pair_index + pair;
    std::uint16_t adc0 = adc0Code(index);
    std::uint16_t adc1 = adc1Code(index);
    // Match the public v3 SDK's edge pairs; legacy ramps are unchanged.
    constexpr std::uint16_t edges[4][2] = {
        {0U, 0U}, {4095U, 4095U}, {0xABCU, 0x123U}, {0x555U, 0xAAAU}};
    const auto phase = index % 2048U;
    if (configuration_.protocol_version == protocol_v3::kProtocolVersion &&
        phase < 4U) {
      adc0 = edges[phase][0];
      adc1 = edges[phase][1];
    }
    const std::size_t offset = pair * 4U;
    payload.data[offset] = static_cast<std::uint8_t>(adc0 & 0xFFU);
    payload.data[offset + 1U] =
        static_cast<std::uint8_t>((adc0 >> 8U) & 0xFFU);
    payload.data[offset + 2U] = static_cast<std::uint8_t>(adc1 & 0xFFU);
    payload.data[offset + 3U] =
        static_cast<std::uint8_t>((adc1 >> 8U) & 0xFFU);
  }
}

#if defined(__IMXRT1062__)
__attribute__((section(".flashmem.synthetic.fillGpio"), noinline, noipa, used))
#endif
void SyntheticSource::fillGpio(protocol::MutableByteView payload,
                               std::uint64_t first_sample_index, std::uint32_t item_bytes,
                               std::uint64_t logical_frame) {
#ifdef THINGDAQ_CAPACITY_DIAGNOSTIC
  // RAW GPIO frames carry a sequence tag, source cycles and a rotating PRBS window.
  // The staged capacity image uses only synthetic v3 RAW GPIO settings.
  if (configuration_.protocol_version == protocol_v3::kProtocolVersion &&
      payload.size >= 8U && payload.size % 4U == 0U) {
    const auto sequence = static_cast<std::uint32_t>(logical_frame);
    const auto started = ARM_DWT_CYCCNT;
    std::uint32_t state = 0x6d2b79f5U;
    const auto skip = sequence & 255U;
    for (std::size_t i = 0; i < skip + (payload.size - 8U) / 4U; ++i) {
      state ^= state << 13;
      state ^= state >> 17;
      state ^= state << 5;
      if (i >= skip)
        std::memcpy(payload.data + 8U + 4U * (i - skip), &state, 4U);
    }
    asm volatile("" ::: "memory");
    const std::uint32_t cycles = ARM_DWT_CYCCNT - started;
    std::memcpy(payload.data, &sequence, 4U);
    std::memcpy(payload.data + 4U, &cycles, 4U);
    return;
  }
#endif
  for (std::size_t sample = 0U;
       sample < payload.size / item_bytes; ++sample) {
    const auto value = first_sample_index + sample;
    // V3 alternates compressible and high-transition frames, as specified by
    // its SDK validator/simulator. Logical frame parity survives counted loss.
    if (configuration_.protocol_version == protocol_v3::kProtocolVersion) {
      const bool held = (logical_frame & 1U) == 0U;
      const bool even = (value & 1U) == 0U;
      payload.data[sample * item_bytes] = held ? 0U : (even ? 0xAAU : 0x55U);
      if (item_bytes == 2U)
        payload.data[sample * item_bytes + 1U] = held ? 0U : (even ? 0x0FU : 0xF0U);
      continue;
    }
    payload.data[sample * item_bytes] = gpioByte(value);
    if (item_bytes == 2U)
      payload.data[sample * item_bytes + 1U] = gpioByte(value >> 8U);
  }
}

}  // namespace thingdaq::synthetic
