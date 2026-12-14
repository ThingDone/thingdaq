// Run the target capture adapters with the runtime's portable USB and clock fakes.
#define ARDUINO_TEENSY40 1
#define __IMXRT1062__ 1
#define THINGDAQ_HOST_REGISTER_TEST 1
#include "gpio_capture.h"
#include "../src/adc_dma_capture_teensy.cpp"
#undef ARDUINO_TEENSY40
#undef __IMXRT1062__
#define main existing_runtime_tests
#include "firmware_runtime_test.cpp"
#undef main
#include "capture_fixtures.h"
#include "raw_run_settings.h"
#include <cassert>

void runFault(unsigned channel, bool wide) {
  const bool analog = channel < 2U;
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
  trigger.trigger_hook = [](bool armed) {
    auto &pit = IMXRT_PIT_CHANNELS[board::kGpioPitChannel];
    pit.TCTRL = armed ? PIT_TCTRL_TEN : 0U;
  };
  adc_trigger::Scheduler triggers{trigger};
  thingdaq::test::FakeSchedulePlatform platform;
  thingdaq::variable_rate::Scheduler rates{platform};
  auto &capture = adc_capture::teensyAdcDmaCapture();
  adc_packer::AdcFramePacker adc_frames{capture};
  auto &gpio8 = gpio_capture::teensyRawCapture();
  auto &gpio16 = thingdaq::gpio_join::teensyDualBankCapture();
  gpio_packer::PackedBufferStorage packed{};
  gpio_packer::GpioBatchPacker gpio_frames{gpio8, packed};
  thingdaq::gpio_aux_packer::AuxiliaryBatchPacker paired_frames{gpio16};
  app::FirmwareRuntime firmware{
      stream, storage, clock, synthetic::Mode::kRealtime, nullptr, nullptr,
      &gpio8, &gpio_frames, nullptr, &initializer, &triggers, &capture,
      &adc_frames, &rates, &gpio16, &paired_frames};
  assert(firmware.begin(12345678U));
  std::uint32_t id = 0U;
  auto send = [&](Kind kind, wire::ByteView payload = {}) {
    stream.appendInput(v3Request(kind, ++id, payload));
    assert(drain(firmware, stream).quiescent);
  };
  const auto settings = thingdaq::test::rawRunSettings(
      analog ? packet::kAdcStreamMask : packet::kGpioStreamMask, wide ? 16U : 8U);
  send(Kind::kConfigure, {settings.data(), settings.size()});
  send(Kind::kStart);
  assert(firmware.state() == constants::DeviceState::kRunning);
  DMA_ERR = 1U << 7U;
  assert(!firmware.service().internal_error);
  assert(firmware.state() == constants::DeviceState::kRunning);
  DMA_ERR = 1U << channel;
  assert(DMA_INT == 0U && stream.inputEmpty());
  const auto report = firmware.service();
  assert(report.physical_fault_detected && report.recovered_to_idle &&
         report.packet_production_stopped && !report.physical_drain_pending);
  assert(firmware.state() == constants::DeviceState::kIdle);
  if (analog) {
    assert(report.adc_capture_stopped && capture.rawSnapshot().faulted &&
           capture.rawSnapshot().quiescent);
  } else if (wide) {
    assert(report.aux_gpio_capture_stopped && gpio16.rawSnapshot().faulted &&
           gpio16.rawSnapshot().quiescent);
  } else {
    assert(report.gpio_capture_stopped && gpio8.rawSnapshot().faulted &&
           gpio8.rawSnapshot().quiescent);
  }
  assert(DMA_ERR == 0U && DMA_ERQ == 0U);
  auto verifyStopped = [&](bool fault) {
    send(Kind::kGetStatus);
    const auto frames = decodeOutput(stream.output);
    assert(frames.size() == id);
    const auto status = frames.back().payload;
    assert(status.size == v3::kStatusResponsePayloadSize);
    std::uint64_t count{};
    std::uint32_t pending{};
    assert(status.data[v3::kStatusResponseStateOffset] ==
           static_cast<unsigned>(v3::DeviceState::kStopped));
    assert(wire::loadU32(status, v3::kStatusResponsePendingFramesOffset, pending) &&
           pending == 0U);
    assert(wire::loadU64(status, v3::kStatusResponseAdcDmaErrorEventsOffset, count) &&
           count == unsigned(analog && fault));
    assert(wire::loadU64(status, v3::kStatusResponseGpioHardwareErrorsOffset, count) &&
           count == unsigned(!analog && fault));
  };
  verifyStopped(true);
  verifyStopped(true);

  // Restart with both paths using the common scheduler, then stop cleanly.
  const auto combined = thingdaq::test::rawRunSettings(
      packet::kAdcStreamMask | packet::kGpioStreamMask, wide ? 16U : 8U);
  send(Kind::kConfigure, {combined.data(), combined.size()});
  send(Kind::kStart);
  assert(firmware.state() == constants::DeviceState::kRunning && firmware.runId() == 2U);
  assert(!firmware.service().physical_fault_detected);
  send(Kind::kStop);
  verifyStopped(false);

  // A STOP command can reach the controller before its next fault poll.
  send(Kind::kStart);
  assert(firmware.state() == constants::DeviceState::kRunning && DMA_INT == 0U);
  DMA_ERR |= 1U << channel;
  send(Kind::kStop);
  assert(DMA_ERR == 0U && DMA_ERQ == 0U);
  verifyStopped(true);
  if (!analog) {
    // Reject after PIT enable. OE must go high even if STOP cannot yet
    // quiesce the common source and all DMA channels remain assigned.
    trigger.arm_ok = trigger.stop_ok = false;
    stream.appendInput(v3Request(Kind::kStart, ++id));
    const auto failed = firmware.service();
    assert(failed.internal_error && firmware.physicalDrainPending());
    assert(IMXRT_PIT_CHANNELS[board::kGpioPitChannel].TCTRL == PIT_TCTRL_TEN);
    assert(capture.rawSnapshot().hardware_prepared &&
           (wide ? gpio16.rawSnapshot().hardware_prepared
                 : gpio8.rawSnapshot().hardware_prepared));
    assert((GPIO9_PSR & thingdaq::carrier::kControlMask) == CORE_PIN4_BITMASK);
    trigger.stop_ok = true;
    assert(firmware.service().packet_production_stopped);
    assert(!firmware.physicalDrainPending() && DMA_ERQ == 0U);
    assert((GPIO9_PSR & thingdaq::carrier::kControlMask) == CORE_PIN4_BITMASK);
    trigger.arm_ok = true;
    send(Kind::kStart);
    assert(firmware.state() == constants::DeviceState::kRunning);
    send(Kind::kStop);
    return;
  }

  // Direct teardown with neither an ISR nor an intervening poll.
  DMA_ERR = 1U << 7U;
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
}

int main() {
  ARM_DWT_CTRL = ARM_DWT_CTRL_CYCCNTENA;
  fake_imxrt::gpio9_inputs = CORE_PIN4_BITMASK;
  thingdaq::gpio_join::initializeCarrier();
  runFault(1U, false);
  runFault(board::kGpioEdmaChannel, false);
  runFault(board::kGpioEdmaChannel, true);
  runFault(board::kAuxGpioEdmaChannel, true);
  return failures == 0 ? 0 : 1;
}
