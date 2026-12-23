// Portable GPIO2 replay and bounded virtual service. No hardware timing.
#include <algorithm>
#include <cassert>
#include "gpio_batch_packer.h"
#include "flexio4_receive.h"
#include "../tests/gpio_replay_source.h"
#include <iostream>
#include "deferred_codec.h"
#include "packet_buffer_pipeline.h"

using namespace thingdaq;

static packet::OwnedPacketBufferStorage storage;
static packet::PacketBufferPipeline pipeline(storage);

// Service is a byte budget per frame period. Keep a partially transferred front
// page pinned between visits and account every failed admission.
static void burst(unsigned dense, unsigned recovery, unsigned service, unsigned hz) {
  unsigned seq = 0, next = 0;
  std::size_t offset = 0;
  auto drain = [&](std::size_t budget) {
    while (budget) {
      const auto frame = pipeline.frontFrame();
      if (!frame.size) break;
      if (!offset) {
        assert(pipeline.prepareFrontFrame());
        pipeline.markFrontFrameStarted();
        std::uint32_t sent;
        std::uint64_t first;
        assert(protocol::loadU32(frame, protocol_v3::kHeaderSequenceOffset, sent));
        assert(protocol::loadU64(frame, protocol_v3::kHeaderFirstSampleTicksOffset, first));
        assert(sent >= next && first == std::uint64_t{sent} * 4032U);
        if (sent != next) assert((frame.data[protocol_v3::kHeaderFlagsOffset] & 10U) == 10U);
        next = sent + 1;
        const bool alternating = sent >= 4 && (sent - 4) % (dense + recovery) < dense;
        const auto *samples = frame.data + protocol_v3::kHeaderSize + protocol_v3::kDataPrefixBytes;
        if (alternating) {
          assert(frame.size == 4092U);
          for (unsigned i = 0; i < 4032; ++i) assert(samples[i] == (i & 1U) * 255U);
        } else {
          assert(frame.size == 63U && samples[0] == 0xc0 && samples[1] == 0x0f &&
                 samples[2] == 0x5a);
        }
      }
      const auto n = std::min(frame.size - offset, budget);
      offset += n;
      budget -= n;
      if (offset == frame.size) {
        pipeline.releaseFrontFrame();
        offset = 0;
      }
    }
  };
  auto arrive = [&](bool alternating) {
    const auto ticks = std::uint64_t{seq} * 4032U * 8000000U / hz;
    pipeline.setDeferredClock(ticks);
    const auto fill = pipeline.beginFill(packet::Stream::kGpio);
    if (fill.ok()) {
      auto data = pipeline.writablePayload(fill.handle);
      assert(data.size == 4032U && seq == fill.handle.sequence);
      for (unsigned i = 0; i < data.size; ++i)
        data.data[i] = alternating ? (i & 1U) * 255U : 0x5aU;
      packet::FrameCompletion done{};
      done.first_sample_ticks = std::uint64_t{seq} * data.size;
      done.flags = seq ? 0U : 4U;
      done.payload_bytes_written = data.size;
      assert(pipeline.finishFill(fill.handle, done).ok());
      pipeline.serviceDeferred(ticks);
      pipeline.serviceReadyFrames();
    } else {
      assert(fill.status == packet::OperationStatus::kPoolExhausted);
    }
    ++seq;
  };
  for (unsigned i = 0; i < 4; ++i) { arrive(false); drain(service); }
  for (unsigned cycle = 0; cycle < 3; ++cycle) {
    const auto before = pipeline.snapshot().pending_frames;
    std::size_t peak = before;
    for (unsigned i = 0; i < dense; ++i) {
      arrive(true);
      peak = std::max(peak, pipeline.snapshot().pending_frames);
      if (i + 1 < dense) drain(service);
    }
    const auto end = pipeline.snapshot().pending_frames;
    unsigned drained = 0;
    for (unsigned i = 1; i <= recovery; ++i) {
      drain(service);
      if (!drained && pipeline.quiescent()) drained = i;
      arrive(false);
      peak = std::max(peak, pipeline.snapshot().pending_frames);
    }
    drain(service);
    const auto after = pipeline.snapshot();
    std::cout << before << ' ' << end << ' ' << peak << ' ' << after.pending_frames
              << ' ' << drained << ' ' << after.sources[1].items_dropped << '\n';
  }
  pipeline.stopProduction();
  drain(board::kPacketBufferCount * 4096U);
  const auto snap = pipeline.snapshot();
  const auto &gpio = snap.sources[1];
  assert(pipeline.quiescent() && !snap.invalid_operations && !snap.encoding_rejections &&
         !snap.pressure_evictions && gpio.items_transmitted + gpio.items_dropped ==
         std::uint64_t{seq} * 4032U);
  const auto &codec = deferred_codec::counters[1];
  std::cout << gpio.wire_bytes_transmitted << ' ' << gpio.items_dropped << ' '
            << codec.resource_drops << ' ' << board::kPacketBufferCount << ' '
            << codec.raw << ' ' << codec.completed - codec.raw << '\n';
}

int main(int argc, char **argv) {
  using namespace protocol_v3;
  settings::Record tuple{};
  if (!std::cin.read(reinterpret_cast<char *>(tuple.data()), tuple.size())) return 1;
  const auto selected = stream_layout::publicV3(tuple);
  assert(selected.ok() && selected.layout.gpio8Trial() && tuple[kSettingsSourceOffset] == 0U);
  const auto hz = board_profile::rateFor(static_cast<RateProfile>(selected.layout.rate_profile)).gpio_hz;
  assert(pipeline.startRun(140U, protocol_v1::kDefaultChecksumAlgorithm,
                           packet::kGpioStreamMask, selected.layout) == packet::OperationStatus::kOk);
  if (argc == 4) {
    assert(selected.layout.gpio_policy == GpioPolicy::kRleAuto);
    burst(std::stoul(argv[1]), std::stoul(argv[2]), std::stoul(argv[3]), hz);
    return 0;
  }
  // Inject completed GPIO2 words through the same leases as the packer tests.
  test::FakeRawSource source;
  gpio_packer::PackedBufferStorage packed{};
  gpio_packer::GpioBatchPacker gpio(source, packed);
  assert(gpio.startRun(140U, protocol_v1::kDefaultChecksumAlgorithm, pipeline)
         == gpio_packer::OperationStatus::kOk);
  std::uint64_t position = 0;
  for (const auto count : {4032U, 4032U, 4032U, 37U}) {
    std::uint8_t samples[4032];
    std::uint32_t words[4032];
    if (selected.layout.gpio4()) {
      const auto requests = THINGDAQ_FLEXIO4 ? (count + 7) / 8 : count;
      for (unsigned i = 0; i < requests; ++i) {
        words[i] = 0;
        for (unsigned shift = 0; shift < 32; shift += 8) {
          const auto byte = std::cin.get();
          if (byte < 0) return 2;
          words[i] |= static_cast<unsigned>(byte) << shift;
        }
      }
      if (THINGDAQ_FLEXIO4) flexio4::expand(words, count);
      assert(source.add(position, count, nullptr, words));
    } else {
      if (!std::cin.read(reinterpret_cast<char *>(samples), count)) return 2;
      assert(source.add(position, count, samples));
    }
    const auto ticks = position * 8000000U / hz;
    pipeline.setDeferredClock(ticks);
    const auto report = gpio.service(pipeline, 1U, 1U);
    assert(report.samples_consumed == count && !report.pipeline_error && !report.source_error);
    position += count;
    if (count == 37U) {
      const auto stop = gpio.stopProduction(position);
      assert(!stop.partial_samples_discarded && stop.packed_frames_to_drain == 1U);
      assert(gpio.service(pipeline, 0U, 1U).frames_framed == 1U);
      pipeline.stopProduction();
    }
    pipeline.serviceDeferred(ticks);
    pipeline.serviceReadyFrames();
    assert(pipeline.prepareFrontFrame());
    pipeline.markFrontFrameStarted();
    const auto frame = pipeline.frontFrame();
    assert(frame.size && frame.size <= 4092U);
    std::cout.write(reinterpret_cast<const char *>(frame.data), frame.size);
    pipeline.releaseFrontFrame();
  }
  const auto stats = pipeline.sourceCounters(packet::Stream::kGpio);
  assert(pipeline.quiescent() && !stats.frames_dropped && stats.items_transmitted == position);
}
