// Portable PSR-to-wire comparison. Input bytes represent D6 through D13.
#include <cassert>
#include <chrono>
#include <iostream>
#include "gpio_batch_packer.h"
#include "flexio4_receive.h"

using namespace thingdaq;
static packet::OwnedPacketBufferStorage storage;
static packet::PacketBufferPipeline pipeline(storage);

int main(int argc, char **) {
  settings::Record tuple{};
  if (!std::cin.read(reinterpret_cast<char *>(tuple.data()), tuple.size())) return 1;
  const auto selected = stream_layout::publicV3(tuple);
  assert(selected.ok() && tuple[protocol_v3::kSettingsSourceOffset] == 1U);
  assert(pipeline.startRun(131U, protocol_v1::kDefaultChecksumAlgorithm,
                           packet::kGpioStreamMask, selected.layout) == packet::OperationStatus::kOk);
  constexpr auto count = stream_layout::kV3Gpio8Samples;
  std::uint8_t source[count];
  std::uint32_t words[count];
  std::uint64_t position = 0;
  constexpr unsigned bits[] = {10, 17, 16, 11, 0, 2, 1, 3};
  while (true) {
    unsigned samples = count;
    if (argc == 2) {
      // Little-endian count and raw PSR or SHIFTBUF words, including a short tail.
      const int lo = std::cin.get();
      if (lo < 0) break;
      const int hi = std::cin.get();
      if (hi < 0) return 2;
      samples = static_cast<unsigned>(lo | (hi << 8));
      if (!selected.layout.gpio4() || !samples || samples > count) return 3;
      const unsigned transfers = THINGDAQ_FLEXIO4 ? (samples + 7U) / 8U : samples;
      for (unsigned i = 0; i < transfers; ++i) {
        words[i] = 0;
        for (unsigned j = 0; j < 4U; ++j) {
          const int octet = std::cin.get();
          if (octet < 0) return 4;
          words[i] |= static_cast<unsigned>(octet) << (8U * j);
        }
      }
    } else if (!std::cin.read(reinterpret_cast<char *>(source), count)) break;
    else for (unsigned i = 0; i < count; ++i) {
      words[i] = 0xfffffff0U & ~board::kGpio2PsrCaptureMask;
      for (unsigned b = 0; b < 8; ++b)
        words[i] |= ((source[i] >> b) & 1U) << bits[b];
    }
    auto fill = pipeline.beginFill(packet::Stream::kGpio, samples);
    assert(fill.ok());
    auto data = pipeline.writablePayload(fill.handle);
    const auto start = std::chrono::steady_clock::now();
#if THINGDAQ_FLEXIO4
    flexio4::expand(words, samples);
#endif
    const auto n = selected.layout.gpio4()
        ? gpio_packer::packGpio4Batch(words, samples, data.data, data.size)
        : gpio_packer::packGpio2Batch(words, samples, data.data, data.size);
    const auto cost = std::chrono::steady_clock::now() - start;
    assert(n == samples);
    packet::FrameCompletion done{};
    done.first_sample_ticks = position;
    done.flags = position ? 1U : 5U;
    done.payload_bytes_written = data.size;
    assert(pipeline.finishFill(fill.handle, done).ok());
    pipeline.serviceReadyFrames();
    assert(pipeline.prepareFrontFrame());
    pipeline.markFrontFrameStarted();
    const auto frame = pipeline.frontFrame();
    std::cout.write(reinterpret_cast<const char *>(frame.data), frame.size);
    std::cerr << std::chrono::duration_cast<std::chrono::nanoseconds>(cost).count()
              << ' ' << pipeline.snapshot().buffers_owned_high_water << '\n';
    pipeline.releaseFrontFrame();
    position += samples;
  }
  pipeline.stopProduction();
  const auto stats = pipeline.sourceCounters(packet::Stream::kGpio);
  assert((argc == 2 || !std::cin.gcount()) && pipeline.quiescent() && !stats.frames_dropped &&
         stats.items_transmitted == position);
}
