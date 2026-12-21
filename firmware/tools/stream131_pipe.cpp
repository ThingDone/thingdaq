// Portable, frame-at-a-time probe. Virtual sample time and host costs are separate.
#include <algorithm>
#include <cassert>
#include <chrono>
#include <iostream>
#include "deferred_codec.h"
#include "packet_buffer_pipeline.h"

using namespace thingdaq;
using Clock = std::chrono::steady_clock;
static packet::OwnedPacketBufferStorage storage;
static packet::PacketBufferPipeline pipeline(storage);

// One fixed 12 MHz span is 336 us. Keep a partially transferred front
// page pinned between visits and account every failed admission.
static void burst(unsigned dense, unsigned recovery, unsigned service) {
  unsigned seq = 0;
  std::size_t offset = 0;
  auto drain = [&](std::size_t budget) {
    while (budget) {
      const auto frame = pipeline.frontFrame();
      if (!frame.size) break;
      if (!offset) {
        assert(pipeline.prepareFrontFrame());
        pipeline.markFrontFrameStarted();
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
    const auto ticks = std::uint64_t{seq} * 2688U;
    pipeline.setDeferredClock(ticks);
    const auto fill = pipeline.beginFill(packet::Stream::kGpio);
    if (fill.ok()) {
      auto data = pipeline.writablePayload(fill.handle);
      assert(data.size == 4032U && seq == fill.handle.sequence);
      for (unsigned i = 0; i < data.size; ++i)
        data.data[i] = alternating ? (i & 1U) * 255U : 0x5aU;
      packet::FrameCompletion done{};
      done.first_sample_ticks = std::uint64_t{seq} * data.size;
      done.flags = seq ? 1U : 5U;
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
  std::cout << gpio.wire_bytes_transmitted << ' ' << gpio.items_dropped << ' '
            << deferred_codec::counters[1].resource_drops << ' ' << board::kPacketBufferCount << '\n';
}

int main(int argc, char **argv) {
  using namespace protocol_v3;
  settings::Record tuple{};
  if (!std::cin.read(reinterpret_cast<char *>(tuple.data()), tuple.size())) return 1;
  const auto selected = stream_layout::publicV3(tuple);
  assert(selected.ok() && selected.layout.gpio8Trial() && tuple[kSettingsSourceOffset] == 1U);
  const auto hz = board_profile::rateFor(static_cast<RateProfile>(selected.layout.rate_profile)).gpio_hz;
  assert(pipeline.startRun(131U, protocol_v1::kDefaultChecksumAlgorithm,
                           packet::kGpioStreamMask, selected.layout) == packet::OperationStatus::kOk);
  if (argc == 4) {
    assert(hz == 12000000U && selected.layout.gpio_policy == GpioPolicy::kRleAuto);
    burst(std::stoul(argv[1]), std::stoul(argv[2]), std::stoul(argv[3]));
    return 0;
  }
  std::uint64_t position = 0U;
  std::uint32_t count;
  while (std::cin >> count && count) {
    assert(std::cin.get() == '\n');
    const auto ticks = position * 8000000U / hz;
    pipeline.setDeferredClock(ticks);
    auto fill = pipeline.beginFill(packet::Stream::kGpio, count);
    assert(fill.ok());
    auto data = pipeline.writablePayload(fill.handle);
    assert(data.size == count);
    if (!std::cin.read(reinterpret_cast<char *>(data.data), count)) return 2;
    packet::FrameCompletion done{};
    done.first_sample_ticks = position;
    done.flags = position ? 1U : 5U;
    done.payload_bytes_written = count;
    auto a = Clock::now();
    assert(pipeline.finishFill(fill.handle, done).ok());
    auto b = Clock::now();
    pipeline.serviceDeferred(ticks);
    auto c = Clock::now();
    pipeline.serviceReadyFrames();
    assert(pipeline.prepareFrontFrame());
    pipeline.markFrontFrameStarted();
    const auto frame = pipeline.frontFrame();
    auto d = Clock::now();
    const auto ns = [](auto interval) {
      return std::chrono::duration_cast<std::chrono::nanoseconds>(interval).count();
    };
    assert(frame.size && frame.size <= 4092);
    std::cout << frame.size << ' ' << ns(b-a) << ' ' << ns(c-b) << ' ' << ns(d-c)
              << ' ' << pipeline.snapshot().buffers_owned_high_water << '\n';
    std::cout.write(reinterpret_cast<const char *>(frame.data), frame.size).flush();
    pipeline.releaseFrontFrame();
    position += count;
  }
  pipeline.stopProduction();
  const auto stats = pipeline.sourceCounters(packet::Stream::kGpio);
  const auto codec = deferred_codec::counters[1];
  assert(pipeline.quiescent() && !stats.frames_dropped && stats.items_transmitted == position);
  std::cout << position << ' ' << codec.completed << ' ' << codec.raw << ' '
            << codec.deadline_drops << ' ' << codec.resource_drops << '\n';
}
