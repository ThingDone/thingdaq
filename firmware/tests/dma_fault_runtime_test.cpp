// Run the target capture adapters with the runtime's portable USB and clock fakes.
#define ARDUINO_TEENSY40 1
#define __IMXRT1062__ 1
#define THINGDAQ_HOST_REGISTER_TEST 1
#define THINGDAQ_ADC_DMA_FAULT_DIAGNOSTIC 1
#if THINGDAQ_EXPERIMENTAL_COMPOSITE_RATES
#define USB_THINGDAQ_COMPOSITE 1
#endif
#include "dma_capture.h"
// Model eDMA dropping ERQ at standalone GPIO8's DREQ boundary, as for ADC below.
static std::uint32_t gpioRequests() {
  if (IMXRT_DMA_TCD[2].CSR & DMA_TCD_CSR_DREQ) DMA_ERQ &= ~4U;
  return DMA_ERQ;
}
#undef DMA_ERQ
#define DMA_ERQ gpioRequests()
#include "gpio_capture.h"
#undef DMA_ERQ
#define DMA_ERQ fake_imxrt::dma_erq
constexpr unsigned DMA_ES = 0U;
// A peer can fault during teardown, after the last pair service.
static bool inject_peer_on_clear;
struct AdcClearError {
  void operator=(std::uint8_t channel) {
    DMA_CERR = channel;
    if (inject_peer_on_clear && channel == 0U) DMA_ERR |= 2U;
  }
} adc_clear_error;
#undef DMA_CERR
#define DMA_CERR adc_clear_error
// The register fake has no advancing PIT. Model the paired request disable
// when standalone ADC STOP arms both descriptors with DREQ.
static bool latch_boundary_pulse;
static unsigned pending_transfers;
static unsigned stale_acks;
static std::uint32_t adcRequests() {
  if ((IMXRT_DMA_TCD[0].CSR & IMXRT_DMA_TCD[1].CSR & DMA_TCD_CSR_DREQ) != 0U) {
    if (latch_boundary_pulse && (DMA_ERQ & 3U) == 3U) pending_transfers = 1U;
    DMA_ERQ &= ~3U;
  }
  return DMA_ERQ;
}
// ACK the last pulse when the selected ADC_ETC channel is enabled.
struct AdcEnable {
  void operator=(std::uint8_t channel) {
    DMA_SERQ = channel;
    if (pending_transfers == 0U ||
        (&DMAMUX_CHCFG0)[channel] != (DMAMUX_CHCFG_ENBL | DMAMUX_SOURCE_ADC_ETC)) return;
    auto &tcd = IMXRT_DMA_TCD[channel];
    while (pending_transfers) {
      --pending_transfers;
      ++stale_acks;
      --tcd.CITER_ELINKNO;
      const auto bytes = tcd.NBYTES_MLNO & 0x3FFU;
      tcd.DADDR = static_cast<volatile std::uint8_t *>(tcd.DADDR) +
                  static_cast<int>(bytes / sizeof(std::uint16_t)) * tcd.DOFF;
    }
  }
} adc_enable;
#undef DMA_SERQ
#define DMA_SERQ adc_enable
#undef DMA_ERQ
#define DMA_ERQ adcRequests()
#include "../src/adc_dma_capture_teensy.cpp"
#undef DMA_SERQ
#define DMA_SERQ fake_imxrt::set_request
#undef DMA_ERQ
#define DMA_ERQ fake_imxrt::dma_erq
#undef DMA_CERR
#define DMA_CERR fake_imxrt::clear_error
#include "../src/variable_rate_scheduler_teensy.cpp"
#include "../src/adc_trigger_teensy.cpp"
#undef ARDUINO_TEENSY40
#undef __IMXRT1062__
#define main existing_runtime_tests
#include "firmware_runtime_test.cpp"
#undef main
#include "capture_fixtures.h"
#include "raw_run_settings.h"
#include <cassert>

namespace dual = thingdaq::gpio_join;
namespace carrier = thingdaq::carrier;
namespace v3 = thingdaq::protocol_v3;
using Owner = gpio_capture::RawStorageOwner;
using Kind = v3::CommandKind;
using Rate = thingdaq::protocol_v2::RateProfile;

struct DmaRuntime {
  bool wide;
  static constexpr auto previous = Rate::kAdc500khzGpio2mhz;
  FakeCdcStream stream;
  packet::OwnedPacketBufferStorage storage;
  FakeTickClock clock;
  std::vector<std::string> operations;
  ReadyAdcPlatform converters;
  adc::Initializer initializer{converters};
  LifecycleTriggerPlatform trigger{operations};
  adc_trigger::Scheduler triggers{trigger};
  thingdaq::test::FakeSchedulePlatform platform;
  thingdaq::variable_rate::Scheduler rates;
  adc_capture::TeensyAdcDmaCapture &capture = adc_capture::teensyAdcDmaCapture();
  adc_packer::AdcFramePacker adc_frames{capture};
  gpio_capture::TeensyRawCapture &gpio8 = gpio_capture::teensyRawCapture();
  dual::TeensyDualBankCapture &gpio16 = dual::teensyDualBankCapture();
  gpio_packer::PackedBufferStorage packed{};
  gpio_packer::GpioBatchPacker gpio_frames{gpio8, packed};
  thingdaq::gpio_aux_packer::AuxiliaryBatchPacker paired_frames{gpio16};
  app::FirmwareRuntime firmware{
      stream, storage, clock, synthetic::Mode::kRealtime, nullptr, nullptr,
      &gpio8, &gpio_frames, nullptr, &initializer, &triggers, &capture,
      &adc_frames, &rates, &gpio16, &paired_frames};
  std::uint32_t id = 0U;

  explicit DmaRuntime(bool paired, thingdaq::variable_rate::Platform *target = nullptr)
      : wide(paired), rates(target ? *target : platform) {
    stream.max_read_size = 128U;
    stream.max_write_size = constants::kDataFrameBytes;
    trigger.trigger_hook = [](bool armed) {
      auto &pit = IMXRT_PIT_CHANNELS[board::kGpioPitChannel];
      pit.TCTRL = armed ? PIT_TCTRL_TEN : 0U;
    };
    assert(firmware.begin(12345678U, &carrier::snapshot));
  }

  void send(Kind kind, wire::ByteView payload = {}) {
    stream.appendInput(v3Request(kind, ++id, payload));
    assert(drain(firmware, stream).quiescent);
  }

  void runFault(unsigned channel);

  void invariantStatus() {
    configureCombined();
    send(Kind::kStart);
    assert(firmware.state() == constants::DeviceState::kRunning);
    if (wide) {
      const auto error = dual::g_ring->onMajorLoopComplete(
          static_cast<dual::Bank>(2), firmware.runId(), 0U, 0U, 0U, 2016U);
      assert(error.status == dual::OperationStatus::kInvalidBank);
      assert(gpio16.rawSnapshot().progress.invariant_errors == 1U);
    } else {
      auto &ring = gpio_capture::g_ring;
      assert(ring.stop(ring.samplesPerBlock() + 1U).ok());
      assert(gpio8.rawSnapshot().invariant_errors == 1U);
    }
    WireVisit visit{firmware, stream, id};
    auto check = [&](unsigned expected) {
      const auto status = visit.send(Kind::kGetStatus, firmware.runId()).payload;
      constexpr auto offset = v3::kStatusResponseGpioRawInvariantErrorsOffset;
      constexpr auto bit = (offset - v3::kStatusResponseAdcCodecCompletedOffset) / 8U;
      std::uint64_t count{}, valid{};
      assert(wire::loadU64(status, offset, count) &&
             wire::loadU64(status, v3::kStatusResponseDiagnosticValidityOffset, valid) &&
             (valid & (std::uint64_t{1} << bit)));
      expect(count == expected, std::string(wide ? "GPIO16" : "GPIO8") +
             " invariant STATUS " + std::to_string(id) + " reported " +
             std::to_string(count) + ", expected " + std::to_string(expected));
    };
    check(1U);
    check(1U);
    send(Kind::kStop);
    restart();
    check(0U);
  }

  bool prepared() {
    return wide ? gpio16.rawSnapshot().hardware_prepared
                : gpio8.rawSnapshot().hardware_prepared;
  }

  void configureCombined() {
    const auto settings = thingdaq::test::rawRunSettings(packet::kAllStreamMask,
                                                         wide ? 16U : 8U);
    send(Kind::kConfigure, {settings.data(), settings.size()});
  }

  void rejectStart() {
    configureCombined();
    assert(rates.configure(previous).ok());
    stream.output.clear();
    trigger.arm_ok = trigger.stop_ok = false;
    stream.appendInput(v3Request(Kind::kStart, ++id));
    const auto failed = firmware.service();
    assert(failed.internal_error && firmware.physicalDrainPending());
    assert(IMXRT_PIT_CHANNELS[board::kGpioPitChannel].TCTRL == PIT_TCTRL_TEN);
    assert(capture.rawSnapshot().hardware_prepared && prepared());
    assert((GPIO9_PSR & thingdaq::carrier::kControlMask) == CORE_PIN4_BITMASK);
    assert(!firmware.packetSnapshot().ready_for_start && stream.inputEmpty());
    const auto responses = decodeOutput(stream.output);
    assert(responses.size() == 1U &&
           responseError(responses.back()) == constants::ErrorCode::kInternalError);
  }

  void restart() {
    assert((GPIO9_PSR & carrier::kControlMask) == CORE_PIN4_BITMASK);
    trigger.arm_ok = true;
    const auto run = firmware.runId();
    send(Kind::kStart);
    assert(firmware.state() == constants::DeviceState::kRunning &&
           firmware.runId() == run + 1U && !firmware.service().physical_fault_detected);
    send(Kind::kStop);
    assert(firmware.packetSnapshot().ready_for_start && DMA_ERQ == 0U);
  }

  void stuckRequest(unsigned channel) {
    const auto owner = wide ? Owner::kPaired : Owner::kLegacy;
    // Ignore only the selected channel's CERQ after common-trigger shutdown.
    configureCombined();
    send(Kind::kStart);
    completeGpio(false);
    send(Kind::kStop);
    WireVisit visit{firmware, stream, id};
    const auto prior = visit.stopped(1U);
    std::uint64_t produced{};
    assert(wire::loadU64({prior.data(), prior.size()}, v3::kStatusResponseGpioFramesProducedOffset,
                         produced) && produced != 0U);
    const auto generation = firmware.statistics().generation();
    rejectStart();
    trigger.stop_ok = true;
    completeGpio(true);  // Remains pending across the failed readbacks.
    auto &cerq = fake_imxrt::clear_request;
    const auto stuck = 1U << channel;
    const unsigned peer = wide ? 7U : board::kAuxGpioEdmaChannel;
    const auto peer_bit = 1U << peer;
    const auto peer_writes = cerq.writes[peer];
    const auto commits = platform.commit_calls;
    assert((DMA_ERQ & stuck) != 0U);
    DMA_ERQ |= peer_bit;
    DMA_ERR |= peer_bit;
    DMA_INT |= peer_bit;
    cerq.ignored_mask = stuck;
    for (unsigned attempt = 1U; attempt <= 3U; ++attempt) {
      assert(stream.inputEmpty());
      if (attempt == 3U) stream.appendInput(v3Request(Kind::kStop, ++id));
      const auto writes = cerq.writes[channel];
      const auto retry = firmware.service();
      const auto step = "GPIO" + std::to_string(wide ? 16 : 8) + " channel " +
                        std::to_string(channel) + " retry " + std::to_string(attempt);
      assert(IMXRT_PIT_CHANNELS[board::kGpioPitChannel].TCTRL == 0U);
      assert((DMA_ERQ & stuck) != 0U);
      expect(cerq.writes[channel] == writes + 1U, step + " issues one CERQ");
      expect(prepared() && gpio_capture::rawStorageOwned(owner) &&
                 (wide ? dual::g_workspace_claimed && dual::g_primary_vector.owned() &&
                             dual::g_auxiliary_vector.owned()
                       : gpio_capture::g_dma_vector.owned()),
             step + " retains hardware, vectors and storage");
      expect(!retry.gpio_capture_stopped && !retry.aux_gpio_capture_stopped &&
                 !retry.packet_production_stopped && firmware.physicalDrainPending() &&
                 capture.rawSnapshot().hardware_prepared && !adc_frames.readyForStart() &&
                 !firmware.packetSnapshot().ready_for_start &&
                 rates.selected().profile == Rate::kAdc1mhzGpio1mhz &&
                 platform.commit_calls == commits,
             step + " retains the rejected epoch");
      if (wide) {
        expect(retry.aux_gpio_capture_stop.status == dual::OperationStatus::kInvalidStopProgress,
               step + " rejects unverified STOP even after the ring stops");
      }
      assert(firmware.packetSnapshot().pending_frames == 0U);
      const auto responses = decodeOutput(stream.output);
      assert(responses.size() == (attempt == 3U ? 2U : 1U));
      if (attempt == 3U) {
        expect(retry.internal_error &&
                   responseError(responses.back()) == constants::ErrorCode::kInternalError,
               step + " refuses explicit STOP");
      }
    }
    const auto blocked_writes = cerq.writes[channel];
    visit.blocked(1U, thingdaq::test::rawRunSettings(packet::kAllStreamMask, wide ? 16U : 8U));
    expect(cerq.writes[channel] == blocked_writes + 5U && prepared(),
           "one owned CERQ per blocked command");
    cerq.ignored_mask = 0U;
    const auto writes = cerq.writes[channel];
    const auto cleaned = firmware.service();
    assert(cerq.writes[channel] == writes + 1U && DMA_ERQ == peer_bit);
    assert(DMA_ERR == peer_bit && DMA_INT == peer_bit && cerq.writes[peer] == peer_writes);
    assert(carrier::snapshot().fault == carrier::Fault::kNone);
    DMA_ERQ = DMA_ERR = DMA_INT = 0U;
    assert(cleaned.packet_production_stopped && cleaned.adc_capture_stopped &&
           (wide ? cleaned.aux_gpio_capture_stopped : cleaned.gpio_capture_stopped) &&
           cleaned.rate_restored && rates.selected().profile == previous &&
           !firmware.physicalDrainPending() && firmware.packetSnapshot().ready_for_start &&
           !prepared() && !gpio_capture::rawStorageOwned(owner) &&
           !dual::g_workspace_claimed && gpio_capture::g_dma_vector.available() &&
           dual::g_auxiliary_vector.available() && decodeOutput(stream.output).size() == 1U);
    expect(visit.stopped(1U) == prior && firmware.statistics().generation() == generation,
           "register retry preserves the completed GPIO epoch");
    assert(!firmware.service().packet_production_stopped);
    send(Kind::kStop);
    assert(platform.commit_calls == commits + 1U && cerq.writes[channel] == writes + 1U);
    restart();
  }

  void completeAdc() {
    for (unsigned i = 0; i < 2U; ++i) {
      if (!(DMA_ERQ & (1U << i))) continue;
      adc_capture::hardwareTcd(i) = adc_capture::g_adc_dma_descriptors.descriptors[i][1];
      DMA_INT |= 1U << i;
    }
    fake_imxrt::interrupt_vectors[IRQ_DMA_CH1]();
  }

#if THINGDAQ_EXPERIMENTAL_COMPOSITE_RATES
  static void setGpioRate(thingdaq::settings::Record &settings, v3::RateProfile page,
                          std::uint32_t hz) {
    settings[v3::kSettingsRateProfileOffset] = static_cast<std::uint8_t>(page);
    assert(wire::storeU32({settings.data(), settings.size()},
                          v3::kSettingsGpioSampleRateHzOffset, hz));
  }

  void refuseCombinedGpio8(WireVisit &visit, thingdaq::settings::Record settings) {
    using Error = constants::ErrorCode;
    setGpioRate(settings, v3::RateProfile::kAdc1mhzGpio4mhz, 4000000U);
    const auto run = firmware.runId();
    const auto generation = firmware.statistics().generation();
    const auto enables = fake_imxrt::set_request.writes;
    visit.send(Kind::kConfigure, run, Error::kUnsupportedConfiguration,
               {settings.data(), settings.size()});
    expect(!visit.report.internal_error && !visit.report.packet_run_started &&
               !visit.report.events.has(control::Event::kStartEpoch) &&
               firmware.runId() == run && firmware.statistics().generation() == generation &&
               firmware.packetSnapshot().ready_for_start,
           "refused CONFIGURE preserves the stopped epoch");
    expect(!visit.report.rate_configured && !DMA_ERQ &&
               fake_imxrt::set_request.writes == enables &&
               !capture.rawSnapshot().hardware_prepared && !gpio8.rawSnapshot().hardware_prepared,
           "refused CONFIGURE leaves the scheduler and DMA untouched");
    visit.stopped(run);

    // Internal callers can supply a complete configuration without a wire request.
    CombinedControllerFixture fixture;
    const auto audit = fixture.controller.inspect(wire::publicConfiguration(settings), run + 1U);
    expect(audit.has(acquisition::Conflict::kInvalidConfiguration) &&
               !audit.adc_inspected && !audit.gpio_inspected,
           "combined GPIO8 at 4 MS/s must fail before either capture is inspected");
  }

  void compositeGpio8Starts(WireVisit &visit) {
    using Page = v3::RateProfile;
    const auto check = [&](thingdaq::settings::Record settings, Page page, std::uint32_t hz) {
      const bool combined = settings[v3::kSettingsStreamMaskOffset] == packet::kAllStreamMask;
      setGpioRate(settings, page, hz);
      const auto run = firmware.runId();
      visit.send(Kind::kConfigure, run, constants::ErrorCode::kOk,
                 {settings.data(), settings.size()});
      visit.send(Kind::kStart, run + 1U);
      assert(firmware.runId() == run + 1U && rates.selected().gpio_sample_rate_hz == hz);
      assert(DMA_ERQ == (combined ? 7U : 4U) && visit.report.gpio_capture_started &&
             visit.report.adc_trigger_armed == combined);
      visit.send(Kind::kStop, run + 1U);
      visit.stopped(run + 1U);
      assert(!DMA_ERQ && firmware.packetSnapshot().ready_for_start);
    };
    const auto standalone = thingdaq::test::rawRunSettings(packet::kGpioStreamMask);
    check(standalone, Page::kAdc1mhzGpio4mhz, 4000000U);
    check(standalone, Page::kAdc1mhzGpio8mhz, 8000000U);
    auto combined = thingdaq::test::rawRunSettings(packet::kAllStreamMask);
    for (auto gpio : {v3::GpioPolicy::kRaw, v3::GpioPolicy::kRleAuto}) {
      for (auto adc : {v3::AdcPolicy::kRaw, v3::AdcPolicy::kPack12}) {
        combined[v3::kSettingsGpioPolicyOffset] = static_cast<std::uint8_t>(gpio);
        combined[v3::kSettingsAdcPolicyOffset] = static_cast<std::uint8_t>(adc);
        refuseCombinedGpio8(visit, combined);
        check(combined, Page::kAdc1mhzGpio2mhz, 2000000U);
      }
    }
  }
#endif

  void transitions() {
    WireVisit visit{firmware, stream, id};
    adc_trigger::TeensyPlatform timers;
    trigger.trigger_hook = [&](bool armed) {
      assert(armed ? timers.armFromStopped(false) : timers.stop());
    };
    latch_boundary_pulse = true;
    transitionMatrix(visit, "register", [&](bool analog, unsigned width) {
      wide = width == 16;
      std::cerr << " ERQ=" << DMA_ERQ;
      assert(DMA_ERQ == ((analog ? 3U : 0U) | (wide ? 12U : width ? 4U : 0U)));
      if (analog) {
        const auto &tcd = IMXRT_DMA_TCD[1];
        assert(tcd.CITER_ELINKNO == tcd.BITER_ELINKNO);
        assert(tcd.DADDR == adc_capture::g_adc_dma_descriptors.descriptors[1][0].DADDR);
        completeAdc();
      }
      if (width) completeGpio(false);
    });
    latch_boundary_pulse = false;
    assert(!DMA_ERQ && stale_acks > 0U && pending_transfers == 0U);
#if THINGDAQ_EXPERIMENTAL_COMPOSITE_RATES
    compositeGpio8Starts(visit);
    // Keep paired DMA coverage on the unaffected GPIO16 page-0 tuples.
    // Exercise pre-existing and temporary EMLM, then return to independent DMA.
    wide = false;
    for (const auto initial : {2U, 2U | DMA_CR_EMLM, 0U}) {
      const bool fast = initial != 0U;
      DMA_CR = initial;
      auto settings = thingdaq::test::rawRunSettings(packet::kAllStreamMask, fast ? 16U : 8U);
      if (fast) {
        setGpioRate(settings, v3::RateProfile::kAdc1mhzGpio4mhz, 4000000U);
        adc_capture::g_boundary_request_possible = true;
        pending_transfers = 1U;
      }
      send(Kind::kConfigure, {settings.data(), settings.size()});
      if (fast && !(initial & DMA_CR_EMLM)) {
        // An unrelated armed DMA channel forbids changing global mapping.
        DMA_ERQ = 1U << 7;
        const auto prior = firmware.runId();
        stream.appendInput(v3Request(Kind::kStart, ++id));
        assert(firmware.service().internal_error && firmware.runId() == prior);
        assert(drain(firmware, stream).quiescent);
        assert(!capture.rawSnapshot().hardware_prepared && DMA_CR == initial);
        assert(DMA_ERQ == (1U << 7) && pending_transfers == 1U);
        DMA_ERQ = 0U;
      }
      send(Kind::kStart);
      assert(firmware.state() == constants::DeviceState::kRunning && !pending_transfers);
      assert((ADC_ETC_DMA_CTRL & 0xFFU) == ADC_ETC_DMA_CTRL_TRIQ_ENABLE(4U));
      assert(ADC_ETC_CTRL & ADC_ETC_CTRL_DMA_MODE_SEL);
      assert(DMA_ERQ == (fast ? 14U : 7U));
      assert(DMAMUX_CHCFG0 == (fast ? 0U : DMAMUX_CHCFG_ENBL | DMAMUX_SOURCE_ADC1));
      assert((&DMAMUX_CHCFG0)[1] == (DMAMUX_CHCFG_ENBL | DMAMUX_SOURCE_ADC_ETC));
      const auto &tcd = IMXRT_DMA_TCD[1];
      assert(tcd.SADDR == (fast ? &ADC1_R0 : &ADC2_R0));
      assert(tcd.SOFF == (fast ? 0x4000 : 0));
      assert(tcd.NBYTES_MLNO == (fast ? 0xBE000004U : 2U));
      assert(tcd.DOFF == (fast ? 2 : 4));
      assert(tcd.CITER_ELINKNO == tcd.BITER_ELINKNO);
      assert(tcd.DADDR == adc_capture::g_adc_dma_descriptors.descriptors[fast ? 0 : 1][0].DADDR);
      assert(DMA_CR == (fast ? initial | DMA_CR_EMLM : initial));
      completeAdc();
      assert(capture.rawSnapshot().hardware_prepared && !capture.rawSnapshot().faulted);
      send(Kind::kStop);
      assert(!DMA_ERQ && !(ADC_ETC_DMA_CTRL & 0xFFU) && DMA_CR == initial);
    }
#endif
    // Two unsolicited samples are a fault, even after an ADC-only stop.
    configureCombined();
    adc_capture::g_boundary_request_possible = true;
    pending_transfers = 2U;
    const auto previous_run = firmware.runId();
    stream.appendInput(v3Request(Kind::kStart, ++id));
    const auto failed = firmware.service();
    assert(failed.internal_error && !DMA_ERQ && firmware.runId() == previous_run);
    assert(drain(firmware, stream).quiescent);
    restart();
  }

  void lockout(bool unavailable) {
    if (unavailable) {
      ARM_DWT_CTRL = 0U;
      dual::initializeCarrier();
      ARM_DWT_CTRL = ARM_DWT_CTRL_CYCCNTENA;
    } else {
      fake_imxrt::gpio9_stuck_high = CORE_PIN5_BITMASK;
      assert(!carrier::enableInputs());
      fake_imxrt::gpio9_stuck_high = 0U;
    }
    const auto path = unavailable ? carrier::Path::kUnavailable : carrier::Path::kBuffered;
    const auto fault = unavailable ? carrier::Fault::kNone : carrier::Fault::kDir;
    WireVisit visit{firmware, stream, id};
    const auto configure = [&](std::uint8_t streams) {
      const auto settings = thingdaq::test::rawRunSettings(streams, wide ? 16U : 8U);
      visit.send(Kind::kConfigure, firmware.runId(), constants::ErrorCode::kOk,
                 {settings.data(), settings.size()});
    };
    configure(packet::kAdcStreamMask);
    visit.send(Kind::kStart, 1U);
    completeAdc();
    assert(drain(firmware, stream).quiescent);
    visit.send(Kind::kStop, 1U);
    const auto prior = visit.stopped(1U);
    std::uint64_t count{};
    assert(wire::loadU64({prior.data(), prior.size()}, v3::kStatusResponseAdcFramesProducedOffset,
                         count) && count == 1U);
    const auto generation = firmware.statistics().generation();
    const auto attempts = platform.begin_calls;
    for (auto streams : {packet::kGpioStreamMask, packet::kAllStreamMask}) {
      configure(streams);
      visit.send(Kind::kStart, 1U, constants::ErrorCode::kBusy);
      expect(!visit.report.packet_run_started && !prepared() && DMA_ERQ == 0U &&
                 platform.begin_calls == attempts && firmware.statistics().generation() == generation,
             "known GPIO lockout rejects before packet, schedule or DMA admission");
      visit.send(Kind::kStop, 1U);
      const auto state = visit.send(Kind::kGetCarrier, 1U).payload;
      expect(state.size == v3::kCarrierResponsePayloadSize &&
                 state.data[v3::kCarrierResponsePathOffset] == static_cast<unsigned>(path) &&
                 state.data[v3::kCarrierResponseFaultOffset] == static_cast<unsigned>(fault),
             "STOP preserves carrier lockout");
      expect(visit.stopped(1U) == prior, "GPIO lockout preserves ADC counters");
    }
    configure(packet::kAdcStreamMask);
    visit.send(Kind::kStart, 2U);
    visit.send(Kind::kStop, 2U);
    // A fresh boot with a matching probe restores GPIO eligibility.
    dual::initializeCarrier();
    assert(carrier::snapshot().fault == carrier::Fault::kNone);
    configureCombined();
    restart();
  }

  void liveStopRetry() {
    configureCombined();
    send(Kind::kStart);
    assert(firmware.state() == constants::DeviceState::kRunning);
    completeGpio(true);
    fake_imxrt::clear_request.ignored_mask = dual::channelMask(dual::Bank::kPrimary);
    stream.appendInput(v3Request(Kind::kStop, ++id));
    assert(firmware.service().internal_error && firmware.physicalDrainPending() && prepared());
    assert(!firmware.packetSnapshot().ready_for_start && capture.rawSnapshot().hardware_prepared);
    fake_imxrt::clear_request.ignored_mask = 0U;
    assert(drain(firmware, stream).quiescent && !prepared() && !firmware.physicalDrainPending());
    assert(wide ? gpio16.rawSnapshot().progress.paired_major_loops == 1U
                : gpio8.rawSnapshot().progress.major_loops_completed == 1U);
  }

  void stoppedRing(unsigned channel) {
    rejectStart();
    trigger.stop_ok = true;
    DMA_HRS = 1U << channel;
    assert(firmware.service().physical_drain_pending && prepared());
    // Reproduce the old split state: software has stopped, DMA still owns
    // its destination. Even an ownership service must leave storage intact.
    if (wide) {
      assert(dual::g_ring->cancel(dual::g_epoch, dual::StopReason::kRollback).ok());
      gpio16.serviceOwnership();
      assert(dual::g_workspace_claimed);
    } else {
      assert(gpio_capture::g_ring.stop(0U).ok());
    }
    DMA_HRS = 0U;
    const auto csr = IMXRT_DMA_TCD[channel].CSR;
    IMXRT_DMA_TCD[channel].CSR = csr | DMA_TCD_CSR_ACTIVE;
    assert(firmware.service().physical_drain_pending && prepared());
    assert(!firmware.packetSnapshot().ready_for_start &&
           gpio_capture::rawStorageOwned(wide ? Owner::kPaired : Owner::kLegacy));
    IMXRT_DMA_TCD[channel].CSR = csr;
    assert(firmware.service().packet_production_stopped && !prepared());
    restart();
  }

  void completeGpio(bool pending) {
    for (auto bank : {dual::Bank::kPrimary, dual::Bank::kAuxiliary}) {
      if (bank == dual::Bank::kAuxiliary && !wide) break;
      const auto next = wide ? dual::g_queued_destinations[dual::bankIndex(bank)]
                             : gpio_capture::g_ring.queuedDestination();
      dual::hardwareTcd(bank) = dual::descriptorBank(bank)[next];
      DMA_INT |= dual::channelMask(bank);
      if (!pending) {
        const auto irq = bank == dual::Bank::kPrimary ? IRQ_DMA_CH2 : IRQ_DMA_CH3;
        assert(NVIC_IS_ENABLED(irq));
        fake_imxrt::interrupt_vectors[irq]();
        assert((DMA_INT & dual::channelMask(bank)) == 0U);
        if (carrier::snapshot().fault != carrier::Fault::kNone) break;
      }
    }
  }

  void rejectedCompletion(bool pending) {
    rejectStart();
    assert(carrier::snapshot().fault == carrier::Fault::kNone);
    constexpr auto unrelated = 1U << 7U;
    DMA_INT |= unrelated;
    completeGpio(pending);
    assert(((DMA_INT & dual::channelMask(dual::Bank::kPrimary)) != 0U) == pending);
    assert(carrier::snapshot().fault == carrier::Fault::kNone);
    trigger.stop_ok = true;
    assert(firmware.service().packet_production_stopped);
    assert(carrier::snapshot().fault == carrier::Fault::kNone);
    assert(DMA_INT == unrelated && DMA_ERQ == 0U);
    DMA_INT = 0U;
    assert(!firmware.physicalDrainPending() && firmware.packetSnapshot().ready_for_start &&
           firmware.packetSnapshot().pending_frames == 0U && decodeOutput(stream.output).size() == 1U);
    if (wide) {
      const auto state = gpio16.rawSnapshot();
      assert(!state.faulted && state.quiescent && state.progress.hardware_errors == 0U &&
             state.progress.bank_major_loops[0] == 0U && state.progress.bank_major_loops[1] == 0U);
    } else {
      const auto state = gpio8.rawSnapshot();
      assert(!state.faulted && state.quiescent && state.progress.hardware_errors == 0U &&
             state.progress.major_loops_completed == 0U);
    }
    restart();
    assert(decodeOutput(stream.output).size() == 3U);
  }

  void rollbackDmaError(unsigned channel) {
    rejectStart();
    DMA_ERR |= 1U << channel;
    completeGpio(true);
    trigger.stop_ok = true;
    assert(firmware.service().packet_production_stopped);
    assert(wide ? gpio16.rawSnapshot().faulted : gpio8.rawSnapshot().faulted);
    assert(DMA_ERR == 0U && carrier::snapshot().fault == carrier::Fault::kNone);
    restart();
  }

  void liveControls(std::uint32_t mismatch, carrier::Fault expected) {
    // Use the same descriptor and ISR on a live epoch, then reject the arm
    // with a genuine fault already latched before rollback disables OE.
    const auto pit = trigger.trigger_hook;
    trigger.trigger_hook = [&](bool armed) {
      pit(armed);
      if (!armed) return;
      assert((GPIO9_PSR & carrier::kControlMask) == 0U);
      fake_imxrt::gpio9_stuck_high = mismatch;
      completeGpio(false);
      fake_imxrt::gpio9_stuck_high = 0U;
      assert(carrier::snapshot().fault == expected);
    };
    rejectStart();
    trigger.stop_ok = true;
    assert(firmware.service().packet_production_stopped);
    assert(carrier::snapshot().fault == expected);
    if (mismatch == 0U) {
      assert(wide ? gpio16.rawSnapshot().progress.paired_major_loops == 1U
                  : gpio8.rawSnapshot().progress.major_loops_completed == 1U);
    } else {
      assert(!carrier::enableInputs() && (GPIO9_GDIR & CORE_PIN4_BITMASK) == 0U);
      dual::initializeCarrier();  // Simulate reset only between fault cases.
    }
  }
};

void DmaRuntime::runFault(unsigned channel) {
  const bool analog = channel < 2U;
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
  if (!analog) return;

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

void testStickyAdcErrors() {
  auto &capture = adc_capture::teensyAdcDmaCapture();
  namespace trace = adc_capture::fault_trace;
  constexpr unsigned peer = 1U << 7U;
  DMA_ERR = peer;
  unsigned epoch = 0U;
  for (unsigned first : {1U, 2U, 3U}) {
    assert(capture.prepare(++epoch) == adc_capture::StartStatus::kOk);
    assert(!capture.rawSnapshot().faulted && trace::words[0] == 0U);
    DMA_ERR |= first;
    capture.serviceOwnership();
    const auto initial = capture.rawSnapshot().progress.dma_error_events;
    assert(initial == (first == 3U ? 2U : 1U));
    // STOP is the first observer of the second sticky bit.
    DMA_ERR |= 3U;
    assert(capture.stopAfterTriggers().ok());
    const auto stopped = capture.rawSnapshot();
    assert(stopped.faulted && stopped.quiescent && DMA_ERR == peer);
    assert(trace::words[0] == 2U && trace::detail[11] == (peer | first));
    expect(stopped.progress.dma_error_events == 2U,
           "ADC ERR " + std::to_string(first) + " -> 3, STOP reported " +
           std::to_string(stopped.progress.dma_error_events));
  }
  assert(capture.prepare(++epoch) == adc_capture::StartStatus::kOk);
  DMA_ERR |= 1U;
  DMA_INT = 2U;
  adc_capture::adcPairDmaIsr();
  assert(DMA_INT == 0U && capture.rawSnapshot().progress.dma_error_events == 1U);
  inject_peer_on_clear = true;
  assert(capture.stopAfterTriggers().ok());
  inject_peer_on_clear = false;
  expect(capture.rawSnapshot().progress.dma_error_events == 2U,
         "ADC STOP accounts for a late peer error before clearing its channel");
  assert(DMA_ERR == peer && trace::detail[11] == (peer | 1U));
  assert(capture.prepare(++epoch) == adc_capture::StartStatus::kOk);
  assert(capture.stopAfterTriggers().ok());
  const auto clean = capture.rawSnapshot();
  assert(!clean.faulted && clean.quiescent && clean.progress.dma_error_events == 0U);
  assert(DMA_ERR == peer && trace::words[0] == 0U);
  DMA_ERR = 0U;
}

void testIdleSnapshotCannotVerifyStop() {
  CombinedControllerFixture fixture;
  const auto config = combinedPhysicalConfiguration();
  auto &controller = fixture.controller;
  assert(controller.initialize().trigger.error_flags == 0U);
  const auto layout = controller.runLayout(config);
  assert(layout.ok());
  assert(fixture.packet_pipeline.startRun(1U, config.data_checksum_algorithm,
                                          config.stream_mask, layout.layout) ==
         packet::OperationStatus::kOk);
  fixture.trigger_platform.arm_ok = false;
  fixture.gpio_capture.refuse_stop = true;
  acquisition::Report failed{}, retry{};
  assert(!controller.start(config, 1U, 0U, failed) && controller.rollbackPending());
  // Model an adapter that dropped its prepared bit after a failed readback.
  assert(fixture.gpio_capture.stop().ok() && fixture.gpio_capture.rawSnapshot().quiescent);
  assert(!controller.stop(retry) && controller.rollbackPending() &&
         retry.gpio_capture_stop.status == gpio_capture::OperationStatus::kNotRunning &&
         !retry.adc_capture_stopped && !fixture.packet_pipeline.readyForStart());
}

int main() {
  ARM_DWT_CTRL = ARM_DWT_CTRL_CYCCNTENA;
  fake_imxrt::gpio9_inputs = CORE_PIN4_BITMASK;
  dual::initializeCarrier();
  thingdaq::variable_rate::TeensyRatePlatform target;
  DmaRuntime(false, &target).transitions();
  testIdleSnapshotCannotVerifyStop();
  testStickyAdcErrors();
  DmaRuntime(true).invariantStatus();
  DmaRuntime(false).invariantStatus();
  DmaRuntime(false).runFault(1U);
  for (const bool wide : {false, true}) {
    DmaRuntime(wide).runFault(board::kGpioEdmaChannel);
    DmaRuntime(wide).stuckRequest(board::kGpioEdmaChannel);
    DmaRuntime(wide).stoppedRing(board::kGpioEdmaChannel);
    DmaRuntime(wide).liveStopRetry();
    for (bool unavailable : {true, false}) DmaRuntime(wide).lockout(unavailable);
    DmaRuntime(wide).rollbackDmaError(board::kGpioEdmaChannel);
    for (const bool pending : {false, true}) {
      DmaRuntime(wide).rejectedCompletion(pending);
    }
    DmaRuntime(wide).liveControls(0U, carrier::Fault::kNone);
    DmaRuntime(wide).liveControls(CORE_PIN4_BITMASK, carrier::Fault::kOe);
    DmaRuntime(wide).liveControls(CORE_PIN5_BITMASK, carrier::Fault::kDir);
    DmaRuntime(wide).liveControls(carrier::kControlMask, carrier::Fault::kOeAndDir);
  }
  DmaRuntime(true).runFault(board::kAuxGpioEdmaChannel);
  DmaRuntime(true).stuckRequest(board::kAuxGpioEdmaChannel);
  DmaRuntime(true).stoppedRing(board::kAuxGpioEdmaChannel);
  DmaRuntime(true).rollbackDmaError(board::kAuxGpioEdmaChannel);
  return failures == 0 ? 0 : 1;
}
