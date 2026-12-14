// Run the target capture adapters with the runtime's portable USB and clock fakes.
#define ARDUINO_TEENSY40 1
#define __IMXRT1062__ 1
#define THINGDAQ_HOST_REGISTER_TEST 1
#include "dma_capture.h"
#include "../src/adc_dma_capture_teensy.cpp"
#undef ARDUINO_TEENSY40
#undef __IMXRT1062__
#define main existing_runtime_tests
#include "firmware_runtime_test.cpp"
#undef main
#include "capture_fixtures.h"
#include "raw_run_settings.h"
#include <cassert>

int main() {
  namespace v3 = thingdaq::protocol_v3;
  using Kind = v3::CommandKind;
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
  auto &capture = adc_capture::teensyAdcDmaCapture();
  adc_packer::AdcFramePacker adc_frames{capture};
  app::FirmwareRuntime firmware{
      stream, storage, clock, synthetic::Mode::kRealtime, nullptr, nullptr,
      nullptr, nullptr, nullptr, &initializer, &triggers, &capture,
      &adc_frames, &rates};
  assert(firmware.begin(12345678U));
  std::uint32_t id = 0U;
  auto send = [&](Kind kind, wire::ByteView payload = {}) {
    stream.appendInput(v3Request(kind, ++id, payload));
    assert(drain(firmware, stream).quiescent);
  };
  const auto settings = thingdaq::test::rawRunSettings(packet::kAdcStreamMask);
  send(Kind::kConfigure, {settings.data(), settings.size()});
  send(Kind::kStart);
  assert(firmware.state() == constants::DeviceState::kRunning);
  DMA_ERR = 1U << 7U;
  assert(!firmware.service().internal_error);
  assert(firmware.state() == constants::DeviceState::kRunning);
  DMA_ERR |= 2U;
  assert(DMA_INT == 0U && stream.inputEmpty());
  const auto report = firmware.service();
  assert(report.physical_fault_detected && report.adc_capture_stopped &&
         report.packet_production_stopped && !report.physical_drain_pending);
  assert(firmware.state() == constants::DeviceState::kIdle);
  assert(capture.rawSnapshot().faulted && capture.rawSnapshot().quiescent);
  assert(DMA_ERR == (1U << 7U) && DMA_ERQ == 0U);
  send(Kind::kGetStatus);
  const auto frames = decodeOutput(stream.output);
  assert(frames.size() == 3U);
  const auto status = frames.back().payload;
  std::uint64_t count{};
  assert(status.data[v3::kStatusResponseStateOffset] ==
         static_cast<unsigned>(v3::DeviceState::kStopped));
  assert(wire::loadU64(status, v3::kStatusResponseAdcDmaErrorEventsOffset, count) &&
         count == 1U);
  // Direct teardown with neither an ISR nor an intervening poll.
  for (const auto bit : {1U, 2U}) {
    assert(capture.prepare(2U) == adc_capture::StartStatus::kOk);
    assert(!capture.rawSnapshot().faulted);
    DMA_ERR |= bit;
    assert(capture.stopAfterTriggers().ok());
    const auto stopped = capture.rawSnapshot();
    assert(stopped.faulted && stopped.quiescent &&
           stopped.progress.dma_error_events == 1U &&
           stopped.progress.adc_etc_error_events == 0U &&
           stopped.progress.paired_major_loops == 0U);
    assert(DMA_ERR == (1U << 7U));
  }
  return failures == 0 ? 0 : 1;
}
