// Exercise real runtime dispatch/packet/codec/USB code with the existing fakes.
#define main existing_runtime_regressions_main
#include "firmware_runtime_test.cpp"
#undef main
#include <cassert>

#include "raw_run_settings.h"
#include "v3_ring_capture.h"

namespace {

int runStoppedCapture(const std::string &source) {
  using Kind = thingdaq::protocol_v3::CommandKind;
  const bool analog = source == "adc";
  const bool paired = source == "gpio16";
  const bool rle = source == "rle";
  const bool indexed = source == "indexed" || source == "flexio4" || rle;
  const bool trial = indexed || (THINGDAQ_GPIO8_TRIAL && source == "gpio8");
  const std::uint8_t page = source == "flexio4" ? 10U : 7U;
  auto settings = thingdaq::test::rawRunSettings(
      analog ? packet::kAdcStreamMask : packet::kGpioStreamMask,
      paired ? 16U : 8U, source == "gpio8");
  if (page == 10U) {
    settings = thingdaq::settings::record(thingdaq::protocol_v3::kFlexio4Configurations[4]);
    assert(!thingdaq::variable_rate::derive(settings).ok());
  } else if (indexed) {
    settings = thingdaq::settings::record(thingdaq::protocol_v3::kIndexedConfigurations[0]);
    if (rle) settings[thingdaq::protocol_v3::kSettingsGpioPolicyOffset] = 1U;
    const auto timing = thingdaq::variable_rate::derive(settings);
    assert(timing.ok() && timing.schedule.gpio_master_pit_divider == 2U &&
           timing.schedule.gpio_master_pit_load == 1U &&
           timing.schedule.gpio_sample_period_ticks == 0U);
    auto bad = settings;
    bad[thingdaq::protocol_v3::kSettingsStreamMaskOffset] = 3U;
    assert(!thingdaq::variable_rate::derive(bad).ok());
    auto clocks = thingdaq::variable_rate::kContractClocks;
    --clocks.pit_hz;
    assert(!thingdaq::variable_rate::derive(timing.schedule.profile, clocks).ok());
  }
  assert(thingdaq::settings::boardSupports(settings));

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
  thingdaq::test::RuntimeAdc adc_ring;
  thingdaq::test::RuntimeGpio8 gpio8;
  thingdaq::test::RuntimeGpio16 gpio16;
  adc_packer::AdcFramePacker adc_frames{adc_ring};
  gpio_packer::PackedBufferStorage packed{};
  gpio_packer::GpioBatchPacker gpio_frames{gpio8, packed};
  thingdaq::gpio_aux_packer::AuxiliaryBatchPacker paired_frames{gpio16};
  app::FirmwareRuntime firmware{
      stream, storage, clock, synthetic::Mode::kRealtime, nullptr, nullptr,
      &gpio8, &gpio_frames, nullptr, &initializer, &triggers, &adc_ring,
      &adc_frames, &rates, &gpio16, &paired_frames};
  assert(firmware.begin(12345678U));

  std::uint32_t id = 0U;
  auto send = [&](Kind kind, wire::ByteView payload = {}) {
    stream.appendInput(v3Request(kind, ++id, payload));
    assert(drain(firmware, stream).quiescent);
  };
  auto complete = [&]() {
    if (analog) adc_ring.complete();
    else if (paired) gpio16.complete();
    else gpio8.complete();
  };
  if (indexed) {
    send(Kind::kConfigure, {settings.data(), settings.size()}); // page absent
    send(Kind::kGetCapabilities, {&page, 1U});
    if (page == 10) send(Kind::kGetGpioCapture);
  }
  send(Kind::kConfigure, {settings.data(), settings.size()});
  for (unsigned run : {1U, 2U}) {
    if (indexed) {
      send(Kind::kStart); // no settings readback
      assert(firmware.runId() == run - 1U);
      send(Kind::kGetCapabilities, {&page, 1U});
    if (page == 10) send(Kind::kGetGpioCapture);
      send(Kind::kGetSettings);
    }
    send(Kind::kStart);
    assert(firmware.runId() == run && firmware.state() == constants::DeviceState::kRunning);
    send(Kind::kGetStatus);
    if (run == 2U) {
      // Fill the packet pool under USB backpressure before starving the ring.
      stream.available_write_size = 0U;
      for (std::size_t i = 0U; i < board::kPacketBufferCount; ++i) {
        complete();
        assert(!firmware.service().internal_error);
      }
      const auto pending = firmware.packetSnapshot().pending_frames;
      assert(pending == board::kPacketBufferCount || (rle && pending == board::kPacketBufferCount - 1U));
      adc_ring.partial = gpio8.partial = gpio16.partial = 17U;
    }
    const auto retained = analog ? board::kAdcDmaRingDepth : board::kGpioRawDmaRingDepth;
    for (std::size_t i = 0U; i < retained + 2U; ++i) complete();
    stream.available_write_size = board::kUsbTxMaxWriteBytes;
    send(Kind::kStop);
    // A drained USB response can precede promotion of deferred STOP pages.
    for (unsigned i = 0U; i < 512U && firmware.packetSnapshot().pending_frames; ++i)
      assert(!firmware.service().internal_error);
    send(Kind::kGetStatus);
    send(Kind::kGetStatus);

    if (page == 10) send(Kind::kGetGpioCapture);
    const auto packet = firmware.packetSnapshot();
    const auto &counters = packet.sources[analog ? 0U : 1U];
    assert(packet.pending_frames == 0U);
    assert(counters.frames_evicted == (run == 2U && !trial ? retained : 0U));
    const auto legacy = firmware.statistics().wireStatus(firmware.state(), {});
    assert((analog ? legacy.adc_items_dropped : legacy.gpio_items_dropped) ==
           counters.items_dropped + (run == 2U ? 17U : 0U));
  }
  std::cout.write(reinterpret_cast<const char *>(stream.output.data()),
                  static_cast<std::streamsize>(stream.output.size()));
  return failures == 0 ? 0 : 1;
}

}  // namespace

int main(int argc, char **argv) {
  if (argc == 2) return runStoppedCapture(argv[1]);
  assert(argc == 4);
  namespace v3 = thingdaq::protocol_v3;
  const bool auxiliary = std::string(argv[1]) == "16";
  const bool compressed = std::string(argv[2]) == "1";
  FakeCdcStream stream;
  stream.max_read_size = 3U;
  stream.max_write_size = 7U;
  packet::OwnedPacketBufferStorage storage;
  FakeTickClock clock;
  app::FirmwareRuntime firmware{stream, storage, clock};
  assert(firmware.begin(12345678U));
  auto settings = thingdaq::settings::kBuildDefaults;
  const unsigned multiplier = static_cast<unsigned>(std::stoul(argv[3]));
  if (multiplier != 1U) {
    settings[v3::kSettingsRateProfileOffset] = static_cast<std::uint8_t>(
        multiplier == 2U ? v3::RateProfile::kAdc1mhzGpio2mhz : v3::RateProfile::kAdc1mhzGpio4mhz);
    assert(wire::storeU32({settings.data(), settings.size()}, v3::kSettingsGpioSampleRateHzOffset,
                          1000000U * multiplier));
  }
  settings[v3::kSettingsSourceOffset] = 1U;
  settings[v3::kSettingsAuxBankModeOffset] = auxiliary ? 1U : 0U;
  settings[v3::kSettingsGpioWidthBitsOffset] = auxiliary ? 16U : 8U;
  settings[v3::kSettingsGpioPolicyOffset] = compressed ? 1U : 0U;
  settings[v3::kSettingsAdcPolicyOffset] = compressed ? 1U : 0U;
  std::uint32_t id = 0U;
  auto send = [&](std::uint8_t kind, std::uint8_t version = 3U) {
    wire::FrameFields fields;
    fields.version = version;
    fields.kind = static_cast<constants::FrameKind>(kind);
    fields.request_id = ++id;
    wire::CommandFrame frame;
    wire::ByteView payload{};
    if (kind == 17U) payload = {settings.data(), settings.size()};
    assert(wire::encodeFrame(fields, payload, frame).ok());
    stream.appendInput(frame);
  };
  auto pump = [&]() {
    for (unsigned i = 0; i < 6000U; ++i) {
      const auto report = firmware.service();
      assert(!report.internal_error);
      const auto transport = firmware.transportSnapshot();
      assert(transport.io_errors == 0U);
      if (stream.inputEmpty() && transport.pending_rx_bytes == 0U &&
          transport.command_queue_depth == 0U && transport.response_queue_depth == 0U &&
          !transport.command_awaiting_response && !firmware.hasPendingTransmission() &&
          firmware.packetSnapshot().pending_frames == 0U) return;
    }
    assert(false && "bounded drain failed");
  };
  send(17U); pump();
  send(18U); pump();
  assert(firmware.runId() == 1U && firmware.state() == constants::DeviceState::kRunning);
  // Queries cannot reset a run or change mode.
  send(16U); send(29U); pump();
  for (unsigned i = 0U; i < 4U; ++i) { clock.ticks += 8064U; pump(); }
  send(19U); pump();
  clock.ticks += 32256U;
  for (unsigned i = 0; i < 12U; ++i) assert(!firmware.service().internal_error);
  assert(firmware.hasPendingTransmission());
  send(20U); send(17U); pump(); // CONFIGURE is busy while old wire bytes drain.
  send(19U); pump();
  send(20U); pump(); // idempotent STOP preserves settings/counters
  send(18U); pump(); // no repeated CONFIGURE required
  assert(firmware.runId() == 2U);
  clock.ticks += 32256U; pump();
  send(20U); pump();
  send(19U); pump();
  // The constant-time guard rejects malformed envelopes/prefixes before USB
  // takes ownership, even when a damaged view happens to have a legacy size.
  std::size_t at = 0U;
  while (at < stream.output.size()) {
    wire::ByteView remaining{stream.output.data() + at, stream.output.size() - at};
    std::uint32_t size = 0U;
    assert(wire::loadU32(remaining, 12U, size));
    assert(size <= remaining.size);
    if (remaining.data[5] == 1U || remaining.data[5] == 2U) {
      const wire::ByteView valid{remaining.data, size};
      assert(wire::validV3DataView(valid));
      for (const auto offset : {0U, 5U, 8U, 10U, 11U, 12U, 16U, 28U, 40U, 45U, 46U, 48U, 52U}) {
        std::vector<std::uint8_t> bad(valid.data, valid.data + valid.size);
        bad[offset] ^= 0x80U;
        assert(!wire::validV3DataView({bad.data(), bad.size()}));
      }
    }
    at += size;
  }
  std::cout.write(reinterpret_cast<const char *>(stream.output.data()),
                  static_cast<std::streamsize>(stream.output.size()));
  return failures == 0 ? 0 : 1;
}
