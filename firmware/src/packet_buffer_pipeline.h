#pragma once

#include <array>
#include <cstddef>
#include <cstdint>

#include "board_config.h"
#include "protocol.h"
#if THINGDAQ_PATTERN
#include "pattern_engine.h"
#include <imxrt.h>
#endif
#include "stream_layout.h"
#include "usb_transport.h"

namespace thingdaq::runtime {
class FirmwareRuntime;
}

namespace thingdaq::packet {

#if defined(THINGDAQ_TESTING)
struct PacketBufferPipelineTestAccess;
#endif

// These values describe ownership, not merely progress. Only FILLING exposes
// mutable payload bytes. The deferred codec path keeps complete raw pages
// FILLING (frame_size != 0, producer lease invalidated) in the source FIFO
// until a codec completes; they are invisible to promotion. READY is immutable,
// and TRANSMITTING is immutable until CdcTransport releases the complete
// frame after its final byte. Recycling always returns through FREE.
enum class BufferState : std::uint8_t {
  kFree = 0U,
  kFilling = 1U,
  kReady = 2U,
  kTransmitting = 3U,
};

enum class Stream : std::uint8_t {
  kAdc = 0U,
  kGpio = 1U,
};

inline constexpr std::size_t kStreamCount = 2U;
inline constexpr std::uint8_t kInvalidBufferIndex = 0xFFU;
inline constexpr std::uint8_t kAdcStreamMask =
    static_cast<std::uint8_t>(protocol_v1::StreamMask::kAdc);
inline constexpr std::uint8_t kGpioStreamMask =
    static_cast<std::uint8_t>(protocol_v1::StreamMask::kGpio);
inline constexpr std::uint8_t kAllStreamMask =
    static_cast<std::uint8_t>(kAdcStreamMask | kGpioStreamMask);

constexpr std::size_t streamIndex(Stream stream) {
  return static_cast<std::size_t>(stream);
}

constexpr bool validStream(Stream stream) {
  return streamIndex(stream) < kStreamCount;
}

constexpr std::uint8_t streamBit(Stream stream) {
  return stream == Stream::kAdc ? kAdcStreamMask : kGpioStreamMask;
}

constexpr bool validStreamMask(std::uint8_t mask) {
  return mask != 0U && (mask & static_cast<std::uint8_t>(~kAllStreamMask)) == 0U;
}

constexpr bool streamEnabled(std::uint8_t mask, Stream stream) {
  return validStream(stream) && (mask & streamBit(stream)) != 0U;
}

constexpr protocol_v1::FrameKind frameKind(Stream stream) {
  return stream == Stream::kAdc ? protocol_v1::FrameKind::kAdcData
                                : protocol_v1::FrameKind::kGpioData;
}

constexpr std::uint32_t itemsPerFrame(Stream stream) {
  return stream == Stream::kAdc
             ? static_cast<std::uint32_t>(protocol_v1::kAdcPairsPerFrame)
             : static_cast<std::uint32_t>(
                   protocol_v1::kGpioSamplesPerFrame);
}

constexpr std::uint32_t payloadBytesPerItem(Stream stream) {
  return stream == Stream::kAdc
             ? static_cast<std::uint32_t>(protocol_v1::kAdcBytesPerPair)
             : 1U;
}

constexpr std::uint64_t roundedRate(std::uint64_t bytes_per_frame) {
  return (bytes_per_frame * protocol_v1::kTimestampHz +
          protocol_v1::kFrameCoverageTicks / 2U) /
         protocol_v1::kFrameCoverageTicks;
}

inline constexpr std::uint64_t kNominalPayloadBytesPerSecondPerStream =
    roundedRate(protocol_v1::kDataPayloadBytes);
inline constexpr std::uint64_t kNominalFramedBytesPerSecondPerStream =
    roundedRate(protocol_v1::kDataFrameBytes);
inline constexpr std::uint64_t kNominalCombinedPayloadBytesPerSecond =
    kStreamCount * kNominalPayloadBytesPerSecondPerStream;
inline constexpr std::uint64_t kNominalCombinedFramedBytesPerSecond =
    kStreamCount * kNominalFramedBytesPerSecondPerStream;

using PacketFrame =
    std::array<std::uint8_t, protocol_v1::kDataFrameBytes>;

// Packet bytes stay CPU-owned: the pinned Teensy 1.62 USB Serial core memcpy()s
// each write into its own aligned DMAMEM TX ring and flushes that destination.
// The primary bank remains cacheless DTCM; the aligned reserve bank is cached
// OCRAM but is likewise never handed to USB DMA directly.
struct alignas(board::kCacheLineBytes) PacketBufferPrimaryStorage {
  std::array<PacketFrame, board::kUsablePrimary> frames{};
#if THINGDAQ_PATTERN
  pattern::Cpu playback;
  std::uint8_t padding[board::kPatternPagesPerBank * sizeof(PacketFrame) - sizeof(pattern::Cpu)];
#endif
};

struct alignas(board::kCacheLineBytes) PacketBufferReserveStorage {
  std::array<PacketFrame, board::kUsableReserve> frames{};
#if THINGDAQ_PATTERN
  pattern::Dma playback;
  std::uint8_t padding[board::kPatternPagesPerBank * sizeof(PacketFrame) - sizeof(pattern::Dma)];
#endif
};

class PacketBufferStorage final {
 public:
  PacketBufferStorage(PacketBufferPrimaryStorage &primary,
                      PacketBufferReserveStorage &reserve)
      : primary_(primary), reserve_(reserve) {}
  PacketBufferStorage(const PacketBufferStorage &) = delete;
  PacketBufferStorage &operator=(const PacketBufferStorage &) = delete;

  PacketFrame &frame(std::size_t index) {
    return index < board::kUsablePrimary
               ? primary_.frames[index]
               : reserve_.frames[index - board::kUsablePrimary];
  }

  const PacketFrame &frame(std::size_t index) const {
    return index < board::kUsablePrimary
               ? primary_.frames[index]
               : reserve_.frames[index - board::kUsablePrimary];
  }

 private:
  PacketBufferPrimaryStorage &primary_;
  PacketBufferReserveStorage &reserve_;
};

#if !defined(ARDUINO_TEENSY40) || !defined(__IMXRT1062__)
// Portable tests own both banks contiguously on the host while exercising the
// same indexed view used by the split target placement.
class OwnedPacketBufferStorage final {
 public:
  OwnedPacketBufferStorage() : storage_(primary_, reserve_) {}

  operator PacketBufferStorage &() { return storage_; }
  PacketFrame &frame(std::size_t index) { return storage_.frame(index); }
  const PacketFrame &frame(std::size_t index) const {
    return storage_.frame(index);
  }

 private:
  PacketBufferPrimaryStorage primary_{};
  PacketBufferReserveStorage reserve_{};
  PacketBufferStorage storage_;
};
#endif

struct FillHandle {
  std::uint8_t buffer_index = kInvalidBufferIndex;
  Stream stream = Stream::kAdc;
  std::uint32_t sequence = 0U;
  std::uint32_t lease = 0U;

  constexpr bool valid() const {
    return buffer_index != kInvalidBufferIndex && validStream(stream) &&
           lease != 0U;
  }
};

struct FrameCompletion {
  std::uint64_t first_sample_ticks = 0U;
  std::uint16_t flags = 0U;
  protocol_v1::ChecksumAlgorithm checksum_algorithm =
      protocol_v1::kDefaultChecksumAlgorithm;
  std::size_t payload_bytes_written = 0U;
};

enum class OperationStatus : std::uint8_t {
  kOk,
  kInvalidRunId,
  kRunActive,
  kNotRunning,
  kPoolExhausted,
  kInvalidHandle,
  kIncompletePayload,
  kEncodingRejected,
  kQueueFull,
  kTransmissionPending,
  kUnsupportedChecksum,
  kChecksumMismatch,
  kInvalidStreamMask,
  kStreamDisabled,
  kInvalidLayout,
};

struct BeginFillResult {
  OperationStatus status = OperationStatus::kNotRunning;
  FillHandle handle{};

  constexpr bool ok() const { return status == OperationStatus::kOk; }
};

struct FinishFillResult {
  OperationStatus status = OperationStatus::kInvalidHandle;
  protocol::Result encoding = protocol::Result::success();

  constexpr bool ok() const { return status == OperationStatus::kOk; }
};

struct SourceCounters {
  // Selected wire bytes; logical item/payload counters remain uncompressed.
  std::uint64_t wire_bytes_framed = 0U;
  std::uint64_t wire_bytes_emitted = 0U;
  std::uint64_t wire_bytes_transmitted = 0U;
  std::uint64_t encoded_bytes_transmitted = 0U;
  std::uint64_t wire_bytes_evicted = 0U;
  std::uint64_t frames_produced = 0U;
  std::uint64_t items_produced = 0U;
  std::uint64_t frames_framed = 0U;
  std::uint64_t items_framed = 0U;
  std::uint64_t frames_emitted = 0U;
  std::uint64_t items_emitted = 0U;
  std::uint64_t frames_transmitted = 0U;
  std::uint64_t items_transmitted = 0U;
  std::uint64_t frames_dropped = 0U;
  std::uint64_t items_dropped = 0U;
  // Pressure evictions are the subset of drops where a complete, immutable,
  // not-yet-started frame was removed to admit newer live data.
  std::uint64_t frames_evicted = 0U;
  std::uint64_t items_evicted = 0U;
  std::uint64_t frames_evicted_after_promotion = 0U;
  // Every drop is classified by the latest ownership stage it reached. These
  // totals include pressure evictions and exceptional invariant/encoding
  // failures, so live conservation never has to infer a missing stage.
  std::uint64_t frames_dropped_after_framing = 0U;
  std::uint64_t frames_dropped_after_promotion = 0U;
  std::uint32_t next_sequence = 0U;
  std::size_t ready_queue_high_water = 0U;
  std::size_t transmit_queue_high_water = 0U;
};

// Payload bytes describe uncompressed logical items. Framed bytes include the
// actual selected wire envelope and encoded payload, accumulated per record.
// Never derive time coverage or retention from these wire byte totals.
struct SourceByteCounters {
  std::uint64_t payload_bytes_produced = 0U;
  std::uint64_t payload_bytes_framed = 0U;
  std::uint64_t payload_bytes_emitted = 0U;
  std::uint64_t payload_bytes_transmitted = 0U;
  std::uint64_t payload_bytes_dropped = 0U;
  std::uint64_t payload_bytes_evicted = 0U;
  std::uint64_t framed_bytes_framed = 0U;
  std::uint64_t framed_bytes_emitted = 0U;
  std::uint64_t framed_bytes_transmitted = 0U;
  std::uint64_t framed_bytes_evicted = 0U;
};

struct PipelineSnapshot {
  std::array<SourceCounters, kStreamCount> sources{};
  std::array<SourceByteCounters, kStreamCount> source_bytes{};
  std::array<std::size_t, 4U> buffers_by_state{};
  std::array<std::size_t, kStreamCount> ready_depth_by_source{};
  std::array<std::size_t, kStreamCount> transmit_depth_by_source{};
  std::array<std::size_t, kStreamCount> filling_depth_by_source{};
  std::uint32_t run_id = 0U;
  std::uint8_t enabled_stream_mask = 0U;
  protocol_v1::ChecksumAlgorithm checksum_algorithm =
      protocol_v1::kDefaultChecksumAlgorithm;
  stream_layout::RunLayout layout = stream_layout::legacy();
  std::uint32_t run_starts = 0U;
  std::uint32_t run_start_rejections = 0U;
  std::uint32_t pool_exhaustions = 0U;
  std::uint32_t invalid_operations = 0U;
  std::uint32_t encoding_rejections = 0U;
  std::uint32_t ready_queue_rejections = 0U;
  std::uint32_t transmit_queue_rejections = 0U;
  std::uint64_t frames_promoted = 0U;
  std::uint64_t fairness_deferrals = 0U;
  std::uint64_t pressure_evictions = 0U;
  std::uint64_t capacity_drops_without_evictable_frame = 0U;
  std::uint64_t accounted_frame_skew = 0U;
  std::uint64_t data_payload_bytes_transmitted = 0U;
  std::uint64_t data_framed_bytes_transmitted = 0U;
  std::size_t ready_queue_depth = 0U;
  std::size_t transmit_queue_depth = 0U;
  // Complete pages, including deferred codecs and a partial USB tail.
  std::size_t pending_frames = 0U;
  std::size_t buffers_owned = 0U;
  std::size_t ready_queue_high_water = 0U;
  std::size_t transmit_queue_high_water = 0U;
  std::size_t buffers_owned_high_water = 0U;
  bool accepting_frames = false;
  bool drain_pending = false;
  bool ready_for_start = true;
};

struct PromotionReport {
  std::size_t frames_promoted = 0U;
  bool transmit_queue_full = false;
  bool fairness_deferred = false;
  bool invariant_error = false;
};

struct StopReport {
  std::size_t filling_frames_canceled = 0U;
  std::size_t ready_frames_to_drain = 0U;
  std::size_t transmitting_frames_to_drain = 0U;
};

// Main-loop-only packet ownership pipeline. A future pacing ISR may publish a
// compact event/tick count, but it must never call this class: frame filling,
// validation, checksum construction, queue mutation, and USB service all stay
// in cooperative context.
class PacketBufferPipeline final : public usb::LowerPriorityFrameSource {
 public:
  explicit PacketBufferPipeline(PacketBufferStorage &storage)
      : storage_(storage) {}
  PacketBufferPipeline(const PacketBufferPipeline &) = delete;
  PacketBufferPipeline &operator=(const PacketBufferPipeline &) = delete;
  PacketBufferPipeline(PacketBufferPipeline &&) = delete;
  PacketBufferPipeline &operator=(PacketBufferPipeline &&) = delete;

  // START is admitted only after STOP has made the prior run quiescent. This
  // prevents resetting READY work or abandoning a partially written frame.
  OperationStatus startRun(
      std::uint32_t run_id,
      protocol_v1::ChecksumAlgorithm checksum_algorithm =
          protocol_v1::kDefaultChecksumAlgorithm,
      std::uint8_t enabled_stream_mask = kAllStreamMask);
  OperationStatus startRun(
      std::uint32_t run_id,
      protocol_v1::ChecksumAlgorithm checksum_algorithm,
      std::uint8_t enabled_stream_mask,
      const stream_layout::RunLayout &layout);
  // STOP cancels producer-owned partial construction, then drains deferred
  // complete pages and every
  // already complete READY/TRANSMITTING frame through normal USB ownership.
  StopReport stopProduction();
  void discardSessionFrames();

  // Calling beginFill represents production of one complete source frame.
  // Sequence and production counts advance before pool admission so a pool
  // drop remains visible as a sequence gap, as required by protocol v1.
  BeginFillResult beginFill(Stream stream);
  // Acquisition owners can lose complete canonical frames before packet
  // storage exists (for example, a GPIO raw-ring or packer overrun). Record
  // those frames in chronological cooperative context before beginning the
  // next retained frame so sequence and source counters preserve the gap.
  OperationStatus recordSourceFrameDrops(Stream stream,
                                         std::uint64_t frame_count);
  protocol::MutableByteView writablePayload(const FillHandle &handle);
  FinishFillResult finishFill(const FillHandle &handle,
                              const FrameCompletion &completion);
  bool cancelFill(const FillHandle &handle);

  // Low-priority cooperative worker. Clock is absolute 8 MHz, deadline 10 ms
  // from admission. A zero budget still expires queued work under overload.
  void setDeferredClock(std::uint64_t ticks) { deferred_now_ = static_cast<std::uint32_t>(ticks); }
  void serviceDeferred(std::uint64_t ticks, std::size_t budget = 1U,
                       std::uint64_t (*read_ticks)(void *) = nullptr, void *clock_context = nullptr);

  // Move a bounded number of complete READY frames into immutable transport
  // ownership. A combined active run admits at most one equal-duration frame
  // beyond the other source's emitted-or-dropped coverage; STOP relaxes that
  // wait so every remaining complete frame drains.
  PromotionReport serviceReadyFrames(
      std::size_t limit = board::kPacketPromotionsPerLoop);

  protocol::ByteView frontFrame() const override;
  bool prepareFrontFrame() override;
  void markFrontFrameStarted() override;
  bool abortFrontFrame() override;
  void releaseFrontFrame() override;
  std::size_t queuedFrames() const override;

  std::size_t readyFrames() const;
  std::size_t freeBuffers() const;
  bool quiescent() const;
  bool readyForStart() const;
  constexpr bool acceptingFrames() const { return accepting_frames_; }
  constexpr std::uint32_t runId() const { return run_id_; }
  constexpr std::uint8_t enabledStreamMask() const {
    return enabled_stream_mask_;
  }
  constexpr protocol_v1::ChecksumAlgorithm checksumAlgorithm() const {
    return checksum_algorithm_;
  }
  constexpr const stream_layout::RunLayout &layout() const {
    return layout_;
  }
  constexpr const stream_layout::FrameLayout &streamLayout(
      Stream stream) const {
    const std::size_t index = streamIndex(stream);
    return layout_.streams[index < kStreamCount ? index : 0U];
  }
  constexpr bool accepts(
      Stream stream, std::uint32_t run_id,
      protocol_v1::ChecksumAlgorithm checksum_algorithm) const {
    return accepting_frames_ && run_id_ == run_id &&
           checksum_algorithm_ == checksum_algorithm &&
           streamEnabled(enabled_stream_mask_, stream);
  }
  SourceCounters sourceCounters(Stream stream) const {
    return validStream(stream) ? source_counters_[streamIndex(stream)]
                               : SourceCounters{};
  }
  PipelineSnapshot snapshot() const;

 private:
  friend class runtime::FirmwareRuntime;
  // The runtime arms hardware between reservation and commit. No producer
  // may submit a frame in this window. A failed arm keeps the reservation
  // until stopProduction(), but never starts a new counter epoch.
  OperationStatus reserveRun(std::uint32_t run_id,
                             protocol_v1::ChecksumAlgorithm checksum_algorithm,
                             std::uint8_t enabled_stream_mask,
                             const stream_layout::RunLayout &layout);
  void commitRun();
  void cancelReservation(const stream_layout::RunLayout &previous_layout) {
    run_id_ = 0U;
    layout_ = previous_layout;
  }

#if defined(THINGDAQ_TESTING)
  friend struct PacketBufferPipelineTestAccess;
#endif

  struct BufferRecord {
    BufferState state = BufferState::kFree;
    Stream stream = Stream::kAdc;
    bool transmission_started = false;
    bool gap_before_required = false;
    std::uint32_t run_id = 0U;
    std::uint32_t sequence = 0U;
    std::uint32_t item_count = 0U;
    std::uint32_t lease = 0U;
    std::size_t frame_size = 0U;
  };

  using BufferIndex = std::uint8_t;
  using ReadyQueue =
      usb::detail::FixedQueue<BufferIndex, board::kPacketReadyQueueDepth>;
  using TransmitQueue = usb::detail::FixedQueue<
      BufferIndex, board::kPacketTransmitQueueDepth>;

  bool handleMatches(const FillHandle &handle) const;
  std::size_t selectReadySource(bool &fairness_deferred) const;
  std::uint64_t coverageFrames(std::size_t source_index) const;
  std::uint64_t accountedFrames(std::size_t source_index) const;
  BufferIndex takeFreeBuffer();
  bool validFrameSize(BufferIndex index) const;
  bool compressGpio(BufferIndex index);
  bool packAdc12(BufferIndex index);
  void publishReady(BufferIndex index);
  BufferIndex oldestEvictableCompleteBuffer() const;
  bool evictCompleteBuffer(BufferIndex index);
  void dropBuffer(BufferIndex index, bool pressure_eviction);
  void propagateGapAfter(const BufferRecord &dropped);
  void markGapBefore(BufferIndex index);
  bool finalizeGapBefore(BufferIndex index);
  void recycle(BufferIndex index);
  void recordDrop(Stream stream, std::uint32_t item_count);
  void updateOwnedHighWater();
  std::size_t ownedBuffers() const;

  PacketBufferStorage &storage_;
  std::array<BufferRecord, board::kUsablePackets> records_{};
  std::array<ReadyQueue, kStreamCount> ready_queues_{};
  TransmitQueue transmit_queue_{};
  std::array<SourceCounters, kStreamCount> source_counters_{};
  std::array<std::size_t, kStreamCount> transmit_depth_by_source_{};
  std::uint32_t run_id_ = 0U;
  std::uint8_t enabled_stream_mask_ = 0U;
  protocol_v1::ChecksumAlgorithm checksum_algorithm_ =
      protocol_v1::kDefaultChecksumAlgorithm;
  stream_layout::RunLayout layout_ = stream_layout::legacy();
  std::uint32_t next_lease_ = 1U;
  std::uint32_t run_starts_ = 0U;
  std::uint32_t run_start_rejections_ = 0U;
  std::uint32_t pool_exhaustions_ = 0U;
  std::uint32_t invalid_operations_ = 0U;
  std::uint32_t encoding_rejections_ = 0U;
  std::uint32_t ready_queue_rejections_ = 0U;
  std::uint32_t transmit_queue_rejections_ = 0U;
  std::uint64_t frames_promoted_ = 0U;
  std::uint64_t fairness_deferrals_ = 0U;
  std::uint64_t pressure_evictions_ = 0U;
  std::uint64_t capacity_drops_without_evictable_frame_ = 0U;
  std::size_t next_free_search_ = 0U;
  std::size_t next_ready_source_ = 0U;
  std::size_t next_eviction_source_ = 0U;
  std::size_t ready_queue_high_water_ = 0U;
  std::size_t transmit_queue_high_water_ = 0U;
  std::size_t buffers_owned_high_water_ = 0U;
  std::array<bool, kStreamCount> gap_before_next_frame_{};
  std::uint32_t deferred_now_ = 0U;
  std::size_t next_codec_source_ = 0U;
  bool accepting_frames_ = false;
};

static_assert(kStreamCount == 2U);
static_assert(kAllStreamMask == 3U);
static_assert(protocol_v1::kAdcPairsPerFrame *
                      protocol_v1::kAdcBytesPerPair ==
                  protocol_v1::kDataPayloadBytes);
static_assert(protocol_v1::kGpioSamplesPerFrame ==
              protocol_v1::kDataPayloadBytes);
static_assert(kNominalPayloadBytesPerSecondPerStream == 4000000U);
static_assert(kNominalCombinedPayloadBytesPerSecond == 8000000U);
static_assert(board::kPacketBufferCount < kInvalidBufferIndex);
static_assert(alignof(PacketBufferPrimaryStorage) == board::kCacheLineBytes);
static_assert(alignof(PacketBufferReserveStorage) == board::kCacheLineBytes);
static_assert(sizeof(PacketBufferPrimaryStorage) ==
              board::kPacketBufferPrimaryStorageBytes);
static_assert(sizeof(PacketBufferReserveStorage) ==
              board::kPacketBufferReserveStorageBytes);
static_assert(sizeof(PacketBufferPrimaryStorage) +
                      sizeof(PacketBufferReserveStorage) ==
                  board::kPacketBufferStorageBytes);
static_assert(protocol_v1::kDataFrameBytes % board::kCacheLineBytes == 0U);
static_assert(sizeof(PacketBufferPipeline) <=
              board::kPacketPipelineStateBudgetBytes);

}  // namespace thingdaq::packet
