#include <array>
#include <cstddef>
#include <cstdint>
#include <iostream>
#include <string>

#define ARDUINO_TEENSY40 1
#define __IMXRT1062__ 1
#define THINGDAQ_HOST_REGISTER_TEST 1

#include "gpio_capture.h"
#include "gpio_dma_route_teensy.h"
#include "gpio_dual_bank_capture.h"
#include "gpio_raw_capture.h"
#include "interrupt_vectors_teensy.h"

#if THINGDAQ_FLEXIO4
// Model one 1 MHz PIT event per DWT poll during the clock diagnostic.
namespace fake_imxrt {
std::uint32_t diagnosticCycles() {
  if (!(pit_channels[0].TCTRL & PIT_TCTRL_TEN)) return ++arm_dwt_cyccnt;
  auto &tcd = thingdaq::gpio_dma_route::edmaTcd();
  if (dma_erq & thingdaq::gpio_dma_route::kEdmaChannelMask) {
    *static_cast<volatile std::uint32_t *>(tcd.DADDR) =
        *static_cast<const volatile std::uint32_t *>(tcd.SADDR);
    --tcd.CITER_ELINKNO;
  }
  return arm_dwt_cyccnt += F_CPU / 1000000U;
}
}  // namespace fake_imxrt

#undef ARM_DWT_CYCCNT
#define ARM_DWT_CYCCNT fake_imxrt::diagnosticCycles()
#define DMA_CR 0U
#define DMA_ES 0U
#include "gpio_clock_diagnostic_teensy.cpp"
#undef DMA_ES
#undef DMA_CR
#undef ARM_DWT_CYCCNT
#define ARM_DWT_CYCCNT fake_imxrt::arm_dwt_cyccnt
#endif

namespace {

namespace board = thingdaq::board;
namespace capture = thingdaq::gpio_capture;
namespace dual = thingdaq::gpio_join;
namespace route = thingdaq::gpio_dma_route;

int failures = 0;

void expect(bool condition, const std::string &message) {
  if (!condition) {
    std::cerr << "FAIL: " << message << '\n';
    ++failures;
  }
}

void testCarrierControl() {
  namespace carrier = thingdaq::carrier;
  using namespace fake_imxrt;
  using namespace thingdaq::protocol_v3;
  const auto observe = [](CarrierPath path, CarrierProbe probe,
                          CarrierFault fault = CarrierFault::kNone) {
    constexpr auto mode = !THINGDAQ_CARRIER_REV_C ? CarrierMode::kBare
                          : THINGDAQ_REQUIRE_REV_C ? CarrierMode::kStrict
                                                   : CarrierMode::kAuto;
    const auto writes = register_write_count;
    const auto reads = gpio9_reads;
    const bool saved = interrupts_enabled;
    for (bool enabled : {true, false}) {
      interrupts_enabled = enabled;
      const auto value = carrier::snapshot();
      expect(value.mode == mode && value.path == path &&
                 value.probe == probe && value.fault == fault,
             "snapshot reports build mode, boot observation and first fault");
      expect(interrupts_enabled == enabled && register_write_count == writes &&
                 gpio9_reads == reads, "snapshot preserves IRQ mask and never touches pins");
    }
    interrupts_enabled = saved;
  };
  clearRegisterWrites();
#if THINGDAQ_CARRIER_REV_C
  static_assert(board::countOf(board::kPinAllocations) == 20U);
  constexpr std::uint32_t unrelated = 1U << 31U;
  ARM_DWT_CTRL = ARM_DWT_CTRL_CYCCNTENA;
  gpio9_dr = unrelated;
  for (const auto pins : {0U, CORE_PIN5_BITMASK, carrier::kControlMask,
                          CORE_PIN4_BITMASK}) {
    clearRegisterWrites();
    pin4_config.reset(5U);
    pin5_config.reset(5U);
    pin4_padconfig.reset(0x10B0U);
    pin5_padconfig.reset(0x10B0U);
    gpio9_gdir.reset(unrelated | carrier::kControlMask);
    gpio9_reads = 0U;
    gpio9_unstable_at = (pins == CORE_PIN4_BITMASK) ? 48U : 0U;
    gpio9_inputs = pins;
    expect(!carrier::initializeControls() && GPIO9_GDIR == unrelated &&
               CORE_PIN4_CONFIG == 5U && CORE_PIN5_CONFIG == 5U &&
               CORE_PIN4_PADCONFIG == 0x10B0U && CORE_PIN5_PADCONFIG == 0x10B0U,
           "absent, mixed or unstable pulls restore the original passive pads");
    observe(THINGDAQ_REQUIRE_REV_C ? CarrierPath::kUnavailable : CarrierPath::kDirect,
            pins == CORE_PIN4_BITMASK ? CarrierProbe::kUnstable : CarrierProbe::kNoMatch);
    for (unsigned i = 0U; i < register_write_count; ++i) {
      const auto &write = register_writes[i];
      expect(write.address != &gpio9_gdir ||
                 (write.value & carrier::kControlMask) == 0U,
             "unmatched probe never drives D4 or D5");
    }
    clearRegisterWrites();
    const unsigned reads = gpio9_reads;
    expect(carrier::enableInputs() == !THINGDAQ_REQUIRE_REV_C &&
               carrier::inputsEnabled() == !THINGDAQ_REQUIRE_REV_C,
           "only the strict override blocks direct GPIO when Rev C is absent");
    carrier::disableInputs();
    expect(register_write_count == 0U && gpio9_reads == reads,
           "direct capture and teardown leave both control pins untouched");
  }
  gpio9_unstable_at = 0U;
  gpio9_reads = 0U;
  clearRegisterWrites();
  expect(carrier::initializeControls(), "stable Rev C pulls select buffered inputs");
  observe(CarrierPath::kBuffered, CarrierProbe::kMatch);
  expect(gpio9_reads == 48U && register_writes[0].address == &gpio9_gdir &&
             register_writes[0].value == unrelated &&
             register_writes[1].value == 0x13000U &&
             register_writes[2].value == 0x1B000U &&
             register_writes[7].address == &gpio9_set &&
             register_writes[7].value == CORE_PIN4_BITMASK &&
             register_writes[9].address == &gpio9_gdir,
         "sample against weak pulls with drivers off and preload OE high");
  expect(GPIO9_GDIR == (unrelated | CORE_PIN4_BITMASK) &&
             GPIO9_PSR == (unrelated | CORE_PIN4_BITMASK) &&
             CORE_PIN4_CONFIG == 0x15U && CORE_PIN5_CONFIG == 0x15U &&
             CORE_PIN4_PADCONFIG == 0x10010U &&
             CORE_PIN5_PADCONFIG == IOMUXC_PAD_HYS,
         "boot disables the buffers and preserves unrelated GPIO9 bits");
  for (auto *reg : {&GPIO1_GDIR, &GPIO2_GDIR, &GPIO6_GDIR, &GPIO7_GDIR}) {
    const auto mask = (reg == &GPIO1_GDIR || reg == &GPIO6_GDIR)
                          ? board::kGpio1PsrCaptureMask
                          : board::kGpio2PsrCaptureMask;
    *reg = mask;
    clearRegisterWrites();
    expect(!carrier::enableInputs() && register_write_count == 1U &&
               register_writes[0].address == &gpio9_set,
           "refuse OE with either capture bank driving on either alias");
    *reg = 0U;
  }
  const auto locked = [&](CarrierFault cause) {
    observe(CarrierPath::kBuffered, CarrierProbe::kMatch, cause);
    gpio9_stuck_high = 0U;
    carrier::disableInputs();  // STOP after the external mismatch has cleared.
    for (unsigned retry = 0; retry < 2U; ++retry) {
      expect(!carrier::enableInputs() && !carrier::inputsEnabled() &&
                 GPIO9_GDIR == unrelated && CORE_PIN4_PADCONFIG == IOMUXC_PAD_HYS,
             "latched buffer fault keeps OE released and rejects START");
      observe(CarrierPath::kBuffered, CarrierProbe::kMatch, cause);
    }
  };
  gpio9_stuck_high = CORE_PIN5_BITMASK;
  expect(!carrier::enableInputs() && GPIO9_GDIR == unrelated,
         "refuse capture and release OE with DIR high");
  locked(CarrierFault::kDir);
  carrier::initializeControls();
  gpio9_unstable_at = gpio9_reads + 1U;
  expect(!carrier::enableInputs() && GPIO9_GDIR == unrelated,
         "release OE when it reads low before START");
  locked(CarrierFault::kOe);
  gpio9_unstable_at = 0U;
  carrier::initializeControls();
  gpio9_stuck_high = CORE_PIN4_BITMASK;
  expect(!carrier::enableInputs() && GPIO9_GDIR == unrelated,
         "failed OE readback releases the driver");
  locked(CarrierFault::kOe);
  expect(!carrier::enableInputs(), "no retry after a failed drive until reset");
  carrier::initializeControls();
  for (unsigned run = 0; run < 2U; ++run) {
    clearRegisterWrites();
    expect(carrier::enableInputs() && GPIO9_PSR == unrelated &&
               register_writes[0].value == 0x10008U &&
               register_writes[1].address == &gpio9_clear &&
               register_writes[1].value == CORE_PIN4_BITMASK &&
               register_writes[2].value == 0x10010U,
           "capture asserts OE with DIR low");
    carrier::disableInputs();
    expect(GPIO9_PSR == (unrelated | CORE_PIN4_BITMASK),
           "teardown drives OE high and leaves DIR low");
  }
  expect(carrier::enableInputs(), "start before mid-capture fault");
  gpio9_stuck_high = CORE_PIN4_BITMASK;
  expect(!carrier::inputsEnabled() && GPIO9_GDIR == unrelated &&
             !carrier::enableInputs(), "unexpected OE high locks out the driver");
  locked(CarrierFault::kOe);
  carrier::initializeControls();
  expect(carrier::enableInputs(), "start before direction fault");
  gpio9_stuck_high = CORE_PIN5_BITMASK;
  expect(!carrier::inputsEnabled() && GPIO9_GDIR == unrelated,
         "unexpected DIR high releases OE");
  locked(CarrierFault::kDir);
  expect(!carrier::enableInputs(), "direction fault cannot fall back to bare inputs");
  carrier::initializeControls();
  expect(carrier::enableInputs(), "reset clears previous latch");
  gpio9_stuck_high = carrier::kControlMask;
  expect(!carrier::inputsEnabled(), "both controls mismatched together");
  locked(CarrierFault::kOeAndDir);
  ARM_DWT_CTRL = 0U;
  carrier::initializeControls();
  observe(CarrierPath::kUnavailable, CarrierProbe::kClockUnavailable);
  expect(GPIO9_GDIR == unrelated && !carrier::enableInputs(),
         "refuse GPIO capture without the probe delay clock");
#else
  static_assert(board::countOf(board::kPinAllocations) == 18U);
  const auto reads = gpio9_reads;
  dual::initializeCarrier();
  observe(CarrierPath::kDirect, CarrierProbe::kSkipped);
  expect(carrier::enableInputs() && carrier::inputsEnabled(), "bare Teensy needs no carrier");
  carrier::disableInputs();
  expect(register_write_count == 0U && gpio9_reads == reads, "bare capture leaves D4 and D5 alone");
#endif
}

void resetFakeRegisters() {
  fake_imxrt::ccm_cscmr1 = 0U;
  fake_imxrt::ccm_ccgr1 = 0U;
  fake_imxrt::ccm_ccgr2 = 0U;
  fake_imxrt::ccm_ccgr5 = 0U;
  fake_imxrt::pit_mcr = 0U;
  fake_imxrt::dma_erq = 0U;
  fake_imxrt::dma_cerq = 0xFFU;
  fake_imxrt::dma_cerr = 0xFFU;
  fake_imxrt::dma_ceei = 0xFFU;
  fake_imxrt::dma_cint = 0xFFU;
  fake_imxrt::dma_cdne = 0xFFU;
  fake_imxrt::dma_serq = 0xFFU;
  for (std::size_t index = 0U; index < 4U; ++index) {
    fake_imxrt::pit_channels[index].LDVAL =
        static_cast<std::uint32_t>(0x1000U + index);
    fake_imxrt::pit_channels[index].CVAL =
        static_cast<std::uint32_t>(0x2000U + index);
    fake_imxrt::pit_channels[index].TCTRL =
        static_cast<std::uint32_t>(0x3000U + index);
    fake_imxrt::pit_channels[index].TFLG =
        static_cast<std::uint32_t>(0x4000U + index);
  }
  for (std::size_t index = 0U; index < 66U; ++index) {
    fake_imxrt::xbara1_sel[index] =
        static_cast<std::uint16_t>(0x5000U + index);
    fake_imxrt::xbara1_ctrl[index] =
        static_cast<std::uint16_t>(0x6000U + index);
  }
  for (std::size_t index = 0U; index < 32U; ++index) {
    fake_imxrt::dmamux_chcfg[index] =
        static_cast<std::uint32_t>(0x7000U + index);
    fake_imxrt::dma_tcd[index].marker =
        static_cast<std::uint32_t>(0x8000U + index);
    fake_imxrt::dma_dchpri[index] =
        static_cast<std::uint8_t>(0x40U + index);
  }
}

void testGpioAliasAndDirectionIsolation() {
  volatile std::uint32_t gpr27 = 0xF5A55A5FU;
  volatile std::uint32_t gdir = 0xA55AA55AU;
  const std::uint32_t gpr27_before = gpr27;
  const std::uint32_t gdir_before = gdir;

  capture::selectStandardGpioInputs(gpr27, gdir);

  expect(gpr27 ==
                 (gpr27_before & ~board::kGpio7ToGpio2Gpr27ClearMask) &&
             gdir == (gdir_before & ~board::kGpio2PsrCaptureMask),
         "GPR27 and GDIR clear exactly the eight D6-D13 GPIO2 bits");
  expect(((gpr27 ^ gpr27_before) &
          ~board::kGpio7ToGpio2Gpr27ClearMask) == 0U &&
             ((gdir ^ gdir_before) & ~board::kGpio2PsrCaptureMask) == 0U,
         "GPR27 and GDIR preserve every unrelated bit");
}

void testAuxiliaryAliasAndDirectionIsolation() {
  volatile std::uint32_t gpr26 = 0xD37AC5E9U;
  volatile std::uint32_t gdir = 0x96E75ABDU;
  const std::uint32_t gpr26_before = gpr26;
  const std::uint32_t gdir_before = gdir;

  dual::selectAuxiliaryStandardInputs(gpr26, gdir);

  expect(board::kGpio1PsrCaptureMask == 0x0FC30000U &&
             board::kGpio6ToGpio1Gpr26ClearMask == 0x0FC30000U,
         "D16-D23 use the exact GPIO1/GPR26 mask");
  expect(gpr26 ==
                 (gpr26_before & ~board::kGpio6ToGpio1Gpr26ClearMask) &&
             gdir == (gdir_before & ~board::kGpio1PsrCaptureMask),
         "GPR26 and GPIO1 GDIR clear exactly the D16-D23 bits");
  expect(((gpr26 ^ gpr26_before) &
          ~board::kGpio6ToGpio1Gpr26ClearMask) == 0U &&
             ((gdir ^ gdir_before) & ~board::kGpio1PsrCaptureMask) == 0U,
         "auxiliary alias selection preserves every unrelated bit");
  constexpr std::array<std::uint8_t, 8U> expected_bits{
      23U, 22U, 17U, 16U, 26U, 27U, 24U, 25U};
  bool mapping_matches = true;
  for (std::size_t index = 0U; index < expected_bits.size(); ++index) {
    mapping_matches = mapping_matches &&
                      board::kAuxGpioPinsByBit[index] == 16U + index &&
                      board::kAuxGpioMappingsByPackedBit[index].teensy_pin ==
                          16U + index &&
                      board::kAuxGpioMappingsByPackedBit[index].gpio2_bit ==
                          expected_bits[index];
  }
  expect(mapping_matches,
         "the target registry retains exact D16-D23 wire order and GPIO bits");
}

void testOnlyReservedPitAndClockGatesChange() {
  resetFakeRegisters();
  fake_imxrt::ccm_cscmr1 = 0xA5A5F0F0U;
  fake_imxrt::ccm_ccgr1 = 0x01010101U;
  fake_imxrt::ccm_ccgr2 = 0x02020202U;
  fake_imxrt::ccm_ccgr5 = 0x04040404U;
  fake_imxrt::pit_mcr = 0xFFFFFFFFU;
  const std::uint32_t cscmr1_before = fake_imxrt::ccm_cscmr1;
  const std::uint32_t ccgr1_before = fake_imxrt::ccm_ccgr1;
  const std::uint32_t ccgr2_before = fake_imxrt::ccm_ccgr2;
  const std::uint32_t ccgr5_before = fake_imxrt::ccm_ccgr5;
  const std::uint32_t pit_mcr_before = fake_imxrt::pit_mcr;
  std::array<std::array<std::uint32_t, 4U>, 4U> pit_before{};
  for (std::size_t channel = 0U; channel < pit_before.size(); ++channel) {
    pit_before[channel] = {
        fake_imxrt::pit_channels[channel].LDVAL,
        fake_imxrt::pit_channels[channel].CVAL,
        fake_imxrt::pit_channels[channel].TCTRL,
        fake_imxrt::pit_channels[channel].TFLG,
    };
  }

  route::enableClockGates();
  route::configureStoppedPit(5U);

  expect(fake_imxrt::ccm_ccgr1 == (ccgr1_before | route::kPitGateMask) &&
             fake_imxrt::ccm_ccgr2 ==
                 (ccgr2_before | route::kXbarGateMask) &&
             fake_imxrt::ccm_ccgr5 ==
                 (ccgr5_before | route::kDmaGateMask),
         "clock setup is enable-only for the reserved PIT, XBAR, and DMA gates");
  expect((fake_imxrt::ccm_cscmr1 & ~route::kPerclkMask) ==
                 (cscmr1_before & ~route::kPerclkMask) &&
             (fake_imxrt::ccm_cscmr1 & route::kPerclkMask) ==
                 route::kPerclk24M &&
             fake_imxrt::pit_mcr ==
                 (pit_mcr_before & ~PIT_MCR_MDIS),
         "PIT setup preserves unrelated clock and module-control bits");

  const IMXRT_PIT_CHANNEL_t &selected =
      fake_imxrt::pit_channels[board::kGpioPitChannel];
  expect(selected.LDVAL == 5U && selected.TCTRL == 0U &&
             selected.TFLG == PIT_TFLG_TIF &&
             selected.CVAL == pit_before[board::kGpioPitChannel][1],
         "PIT setup changes only the stopped configuration of reserved PIT0");
  for (std::size_t channel = 1U; channel < pit_before.size(); ++channel) {
    const IMXRT_PIT_CHANNEL_t &pit = fake_imxrt::pit_channels[channel];
    expect(pit.LDVAL == pit_before[channel][0] &&
               pit.CVAL == pit_before[channel][1] &&
               pit.TCTRL == pit_before[channel][2] &&
               pit.TFLG == pit_before[channel][3],
           "PIT setup leaves every unreserved channel untouched");
  }
}

void testOnlyReservedXbarOutputChanges() {
  resetFakeRegisters();
  const std::size_t selected_index = board::kGpioXbarOutput / 2U;
  fake_imxrt::xbara1_sel[selected_index] = 0xA5D3U;
  fake_imxrt::xbara1_ctrl[selected_index] = 0xFFFFU;
  std::array<std::uint16_t, 66U> select_before{};
  std::array<std::uint16_t, 66U> control_before{};
  for (std::size_t index = 0U; index < select_before.size(); ++index) {
    select_before[index] = fake_imxrt::xbara1_sel[index];
    control_before[index] = fake_imxrt::xbara1_ctrl[index];
  }

  route::configureXbarRequest();

  const std::uint16_t selected_route = static_cast<std::uint16_t>(
      static_cast<std::uint16_t>(board::kGpioXbarInput)
      << route::kXbarSelectionShift);
  expect((fake_imxrt::xbara1_sel[selected_index] &
          route::kXbarSelectionMask) == selected_route &&
             ((fake_imxrt::xbara1_sel[selected_index] ^
               select_before[selected_index]) &
              static_cast<std::uint16_t>(~route::kXbarSelectionMask)) == 0U,
         "XBAR setup selects the reserved PIT input without changing its peer byte");
  expect((fake_imxrt::xbara1_ctrl[selected_index] &
          route::kXbarSelectedConfigurationMask) ==
                 route::kXbarSelectedConfiguration &&
             route::selectedOutputBusy(),
         "XBAR setup enables exactly the reserved DMA output edge request");
  for (std::size_t index = 0U; index < select_before.size(); ++index) {
    if (index == selected_index) {
      continue;
    }
    expect(fake_imxrt::xbara1_sel[index] == select_before[index] &&
               fake_imxrt::xbara1_ctrl[index] == control_before[index],
           "XBAR setup leaves all other route registers untouched");
  }

  const std::uint16_t selection_configured =
      fake_imxrt::xbara1_sel[selected_index];
  route::disableXbarRequest();
  expect(fake_imxrt::xbara1_sel[selected_index] == selection_configured &&
             (fake_imxrt::xbara1_ctrl[selected_index] &
              route::kXbarSelectedConfigurationMask) ==
                 route::kXbarSelectedStatus &&
             !route::selectedOutputBusy(),
         "XBAR shutdown disables only the reserved output request");
}

void testPairedXbarSharedRegisterRmwAndTeardown() {
  resetFakeRegisters();
  const std::size_t selected_index = board::kGpioXbarOutput / 2U;
  fake_imxrt::xbara1_sel[selected_index] = 0xA55AU;
  fake_imxrt::xbara1_ctrl[selected_index] = 0xA5A5U;
  const std::uint16_t control_before =
      fake_imxrt::xbara1_ctrl[selected_index];

  route::configurePairedXbarRequests();

  const std::uint16_t exact_selection = static_cast<std::uint16_t>(
      board::kGpioXbarInput |
      static_cast<std::uint16_t>(board::kAuxGpioXbarInput << 8U));
  expect(board::kGpioXbarOutput == 0U &&
             board::kAuxGpioXbarOutput == 1U &&
             board::kGpioXbarSelectionMask == 0x00FFU &&
             board::kAuxGpioXbarSelectionMask == 0xFF00U &&
             fake_imxrt::xbara1_sel[selected_index] == exact_selection,
         "paired XBAR RMW assigns the two bytes of their shared selector exactly");
  expect((fake_imxrt::xbara1_ctrl[selected_index] &
          route::kPairedXbarConfigurationMask) ==
                 route::kPairedXbarConfiguration &&
             ((fake_imxrt::xbara1_ctrl[selected_index] ^ control_before) &
              static_cast<std::uint16_t>(
                  ~route::kPairedXbarConfigurationMask)) == 0U,
         "paired XBAR setup preserves unrelated shared-control bits");

  route::disablePairedXbarRequests();
  expect((fake_imxrt::xbara1_ctrl[selected_index] &
          route::kPairedXbarConfigurationMask) ==
                 route::kPairedXbarStatusMask &&
             !route::pairedOutputsBusy(),
         "paired XBAR teardown disables both DMA edges without touching peers");
}

void testOnlyReservedEdmaChannelChanges() {
  resetFakeRegisters();
  std::array<std::uint32_t, 32U> dmamux_before{};
  std::array<std::uint32_t, 32U> tcd_before{};
  std::array<std::uint8_t, 32U> priority_before{};
  for (std::size_t channel = 0U; channel < dmamux_before.size(); ++channel) {
    dmamux_before[channel] = fake_imxrt::dmamux_chcfg[channel];
    tcd_before[channel] = fake_imxrt::dma_tcd[channel].marker;
    priority_before[channel] = fake_imxrt::dma_dchpri[channel];
  }

  auto &mux = fake_imxrt::dmamux_chcfg[board::kGpioEdmaChannel];
  mux = 0x80000041U;
  expect(route::edmaRequestBusy(),
         "FlexIO2 source 65 reserves channel 2 even before ERQ is set");
  mux = 0x41U;
  expect(!route::edmaRequestBusy(),
         "a disabled DMAMUX source does not own the channel");
  mux = dmamux_before[board::kGpioEdmaChannel];

  fake_imxrt::dma_erq = std::uint32_t{1U} << 7U;
  expect(!route::edmaRequestBusy(),
         "an unrelated active eDMA channel is not a GPIO resource conflict");
  fake_imxrt::dma_erq |= route::kEdmaChannelMask;
  expect(route::edmaRequestBusy(),
         "the reserved eDMA channel is detected as busy");
  fake_imxrt::dma_erq = 0U;

  route::clearEdmaChannelState();
  route::configureEdmaPriority();
  route::edmaTcd().marker = 0xDEADBEEFU;
  route::enableEdmaRequest();

  expect(fake_imxrt::dma_cerq == board::kGpioEdmaChannel &&
             fake_imxrt::dma_cerr == board::kGpioEdmaChannel &&
             fake_imxrt::dma_ceei == board::kGpioEdmaChannel &&
             fake_imxrt::dma_cint == board::kGpioEdmaChannel &&
             fake_imxrt::dma_cdne == board::kGpioEdmaChannel &&
             fake_imxrt::dma_serq == board::kGpioEdmaChannel,
         "all eDMA command writes name only reserved channel 2");
  // IMXRT1060RM Table 4-3 and section 5.6.1.2.4, independent of fake masks.
  expect(fake_imxrt::dmamux_chcfg[board::kGpioEdmaChannel] == 0x8000001EU,
         "GPIO control must enable source 30 with TRIG and A_ON clear");
  expect(route::edmaPriority() == board::kGpioEdmaPriority &&
             fake_imxrt::dma_tcd[board::kGpioEdmaChannel].marker ==
                 0xDEADBEEFU,
         "priority and TCD access resolve to reserved channel 2");
  for (std::size_t channel = 0U; channel < dmamux_before.size(); ++channel) {
    if (channel == board::kGpioEdmaChannel) {
      continue;
    }
    expect(fake_imxrt::dmamux_chcfg[channel] == dmamux_before[channel] &&
               fake_imxrt::dma_tcd[channel].marker == tcd_before[channel] &&
               (channel < 4U || fake_imxrt::dma_dchpri[channel] == priority_before[channel]),
           "eDMA setup leaves every unreserved channel register untouched");
  }

  route::disableEdmaRequest();
  expect(fake_imxrt::dma_cerq == board::kGpioEdmaChannel &&
             fake_imxrt::dmamux_chcfg[board::kGpioEdmaChannel] == 0U,
         "eDMA shutdown clears only the reserved channel request");
}

void testPairedEdmaSetupRateChangesAndRepeatedTeardown() {
  resetFakeRegisters();
  std::array<std::uint32_t, 32U> dmamux_before{};
  std::array<std::uint32_t, 32U> tcd_before{};
  std::array<std::uint8_t, 32U> priority_before{};
  for (std::size_t channel = 0U; channel < dmamux_before.size(); ++channel) {
    dmamux_before[channel] = fake_imxrt::dmamux_chcfg[channel];
    tcd_before[channel] = fake_imxrt::dma_tcd[channel].marker;
    priority_before[channel] = fake_imxrt::dma_dchpri[channel];
  }

  constexpr std::array<std::uint32_t, 4U> pit_loads{5U, 11U, 23U, 47U};
  for (const std::uint32_t load : pit_loads) {
    route::configureStoppedPit(load, false);
    route::clearEdmaChannelState();
    route::clearAuxEdmaChannelState();
    route::configurePairedEdmaPriorities();
    route::configurePairedXbarRequests();
    route::edmaTcd().marker = 0x22000000U | load;
    route::auxEdmaTcd().marker = 0x33000000U | load;
    route::enablePairedEdmaRequests();

    expect(fake_imxrt::pit_channels[board::kGpioPitChannel].LDVAL == load &&
               fake_imxrt::dmamux_chcfg[board::kGpioEdmaChannel] ==
                   route::kDmamuxConfiguration &&
               fake_imxrt::dmamux_chcfg[board::kAuxGpioEdmaChannel] ==
                   route::kAuxDmamuxConfiguration &&
               route::edmaPriority() ==
                   board::kPrimaryGpioInputEdmaPriority &&
               route::auxEdmaPriority() == board::kAuxGpioEdmaPriority &&
               fake_imxrt::dma_tcd[board::kGpioEdmaChannel].marker ==
                   (0x22000000U | load) &&
               fake_imxrt::dma_tcd[board::kAuxGpioEdmaChannel].marker ==
                   (0x33000000U | load),
           "every rate configures the exact paired channels, TCDs, and priorities");

    route::disablePairedEdmaRequests();
    route::disablePairedXbarRequests();
    route::clearEdmaChannelState();
    route::clearAuxEdmaChannelState();
    expect(!route::pairedEdmaRequestBusy() && !route::pairedOutputsBusy() &&
               fake_imxrt::dmamux_chcfg[board::kGpioEdmaChannel] == 0U &&
               fake_imxrt::dmamux_chcfg[board::kAuxGpioEdmaChannel] == 0U,
           "rollback/STOP leaves both routes reusable for the next profile");
  }

  for (std::size_t channel = 0U; channel < dmamux_before.size(); ++channel) {
    if (channel == board::kGpioEdmaChannel ||
        channel == board::kAuxGpioEdmaChannel) {
      continue;
    }
    expect(fake_imxrt::dmamux_chcfg[channel] == dmamux_before[channel] &&
               fake_imxrt::dma_tcd[channel].marker == tcd_before[channel] &&
               (channel < 4U || fake_imxrt::dma_dchpri[channel] == priority_before[channel]),
           "paired lifecycle leaves every unreserved DMA resource unchanged");
  }
}

}  // namespace

void testReservedPrioritiesAreUniqueAcrossModeChanges() {
  resetFakeRegisters();
  for (const bool auxiliary : {false, true, false, true}) {
    if (auxiliary) { route::configurePairedEdmaPriorities(); }
    else { route::configureEdmaPriority(); }
    std::array<bool, 16U> seen{};
    for (std::size_t channel = 0U; channel < 16U; ++channel) {
      const auto priority = fake_imxrt::dma_dchpri[channel] & 15U;
      expect(!seen[priority], "all priorities are unique, including inactive ADC/aux channels");
      seen[priority] = true;
    }
    expect((DMA_DCHPRI0 & 15U) == (auxiliary ? 3U : 2U) &&
               (DMA_DCHPRI1 & 15U) == (auxiliary ? 2U : 1U) &&
               (DMA_DCHPRI2 & 15U) == (auxiliary ? 1U : 0U) &&
               (DMA_DCHPRI3 & 15U) == (auxiliary ? 0U : 3U),
           "reserved channel priorities match the selected input mode");
  }
}

void previousVectorHandler() {}
void legacyVectorHandler() {}
void pairedVectorHandler() {}

void testInterruptVectorOwnershipAndRollback() {
  using thingdaq::interrupts::VectorLease;
  VectorLease legacy{IRQ_DMA_CH2};
  VectorLease paired{IRQ_DMA_CH2};
  VectorLease auxiliary{IRQ_DMA_CH3};
  VectorLease invalid{static_cast<IRQ_NUMBER_t>(4U)};
  fake_imxrt::interrupts_enabled = true;
  fake_imxrt::interrupt_vectors[IRQ_DMA_CH2] = previousVectorHandler;
  fake_imxrt::interrupt_pending[IRQ_DMA_CH2] = true;
  fake_imxrt::interrupt_enabled[IRQ_DMA_CH2] = true;
  expect(legacy.available() && legacy.claim(legacyVectorHandler),
         "legacy capture claims the reserved vector");
  expect(legacy.owned() && !paired.available() &&
             !paired.claim(pairedVectorHandler) &&
             !legacy.claim(legacyVectorHandler),
         "the competing facade and repeated claims cannot replace an owner");
  expect(!fake_imxrt::interrupt_pending[IRQ_DMA_CH2] &&
             !fake_imxrt::interrupt_enabled[IRQ_DMA_CH2] &&
             fake_imxrt::interrupt_vectors[IRQ_DMA_CH2] == legacyVectorHandler &&
             fake_imxrt::interrupts_enabled,
         "claim installs with a disabled clean IRQ and restores caller PRIMASK");
  paired.release();
  expect(fake_imxrt::interrupt_vectors[IRQ_DMA_CH2] == legacyVectorHandler,
         "a failed claimant cannot detach another facade's vector");
  legacy.release();
  expect(paired.available() &&
             fake_imxrt::interrupt_vectors[IRQ_DMA_CH2] == previousVectorHandler,
         "STOP or rollback restores the previous vector and frees its slot");
  fake_imxrt::interrupts_enabled = false;
  expect(paired.claim(pairedVectorHandler) &&
             auxiliary.claim(pairedVectorHandler),
         "paired capture can claim both released channels");
  fake_imxrt::interrupt_pending[IRQ_DMA_CH2] = true;
  fake_imxrt::interrupt_enabled[IRQ_DMA_CH2] = true;
  paired.release();
  paired.release();
  auxiliary.release();
  expect(!fake_imxrt::interrupts_enabled &&
             !fake_imxrt::interrupt_pending[IRQ_DMA_CH2] &&
             !fake_imxrt::interrupt_enabled[IRQ_DMA_CH2] &&
             fake_imxrt::interrupt_vectors[IRQ_DMA_CH2] == previousVectorHandler &&
             legacy.available() && auxiliary.available(),
         "repeated teardown preserves a masked caller and clears pending IRQs");
  expect(!invalid.available() && !invalid.claim(legacyVectorHandler) &&
             !legacy.claim(nullptr) && legacy.available(),
         "unreserved vectors and null handlers fail without acquiring resources");
  fake_imxrt::interrupts_enabled = true;
}

// Model the hardware ESG reload that precedes a major-loop interrupt.
void queueGpioCompletion(dual::Bank bank, bool wide) {
  const auto next = wide ? dual::g_queued_destinations[dual::bankIndex(bank)]
                         : capture::g_ring.queuedDestination();
  dual::hardwareTcd(bank) = dual::descriptorBank(bank)[next];
  DMA_INT |= dual::channelMask(bank);
}

void testCaptureDmaFaults() {
  auto &raw = capture::teensyRawCapture();
  auto &paired = dual::teensyDualBankCapture();
  auto &pit = IMXRT_PIT_CHANNELS[board::kGpioPitChannel];
  constexpr auto profile = thingdaq::protocol_v2::kDefaultRateProfile;
  constexpr auto primary = route::kEdmaChannelMask;
  constexpr auto auxiliary = route::kAuxEdmaChannelMask;
  constexpr auto unrelated = 1U << 7U;
  ARM_DWT_CTRL = ARM_DWT_CTRL_CYCCNTENA;
  fake_imxrt::gpio9_inputs = CORE_PIN4_BITMASK;
  dual::initializeCarrier();
  DMA_ERR = primary | auxiliary;
  expect(!raw.rawSnapshot().faulted && !paired.rawSnapshot().faulted &&
             DMA_ERR == (primary | auxiliary), "idle facades ignore channel errors");

  enum class Mode { kDirect, kStandalone, kPoll, kInterrupt, kHealthy };
  unsigned epoch = 0U;
  for (const bool wide : {false, true}) {
    for (const auto bit : {primary, auxiliary}) {
      if (!wide && bit == auxiliary) continue;
      const auto foreign = unrelated | (wide ? 1U : auxiliary);
      for (const auto mode : {Mode::kDirect, Mode::kStandalone, Mode::kPoll,
                              Mode::kInterrupt, Mode::kHealthy}) {
        const bool standalone = mode == Mode::kStandalone;
        const bool healthy = mode == Mode::kHealthy;
        DMA_ERR = foreign;
        DMA_INT = unrelated;
        auto &pair_pit =
            IMXRT_PIT_CHANNELS[thingdaq::protocol_v1::kAdcTriggerPairPitChannel];
        if (standalone) {
          pair_pit.TCTRL = PIT_TCTRL_TEN;
          ADC_ETC_CTRL = 1U;
          expect(wide ? paired.start(++epoch, profile) == dual::StartStatus::kOk
                      : raw.start() == capture::StartStatus::kOk,
                 "start an independent GPIO epoch");
        } else {
          expect(wide ? paired.prepare(++epoch, profile) == dual::StartStatus::kOk
                      : raw.prepare() == capture::StartStatus::kOk,
                 "prepare a fresh GPIO epoch");
          pit.TCTRL = PIT_TCTRL_TEN;  // Armed by the common trigger owner.
        }
        expect(thingdaq::carrier::inputsEnabled() &&
                   !(wide ? paired.rawSnapshot().faulted : raw.rawSnapshot().faulted),
               "foreign ERR does not fault an active epoch");
        // Reload the actual queued descriptor before signaling INT. A bad
        // destination would otherwise hide a missed error on the other bank.
        auto complete = [&](dual::Bank bank) {
          const auto irq = bank == dual::Bank::kPrimary ? IRQ_DMA_CH2 : IRQ_DMA_CH3;
          queueGpioCompletion(bank, wide);
          expect(NVIC_IS_ENABLED(irq), "live DMA vector enabled");
          if (NVIC_IS_ENABLED(irq)) fake_imxrt::interrupt_vectors[irq]();
        };
        if (!healthy) DMA_ERR |= bit;
        if (mode == Mode::kInterrupt) {
          complete(wide && bit == primary ? dual::Bank::kAuxiliary : dual::Bank::kPrimary);
        } else if (healthy) {
          complete(dual::Bank::kPrimary);
          if (wide) {
            complete(dual::Bank::kAuxiliary);
            const auto block = paired.acquireReady();
            expect(block.ok() && paired.release(block.handle) == dual::OperationStatus::kOk,
                   "healthy GPIO16 epoch delivers a joined block");
          } else {
            const auto block = raw.acquireReady();
            expect(block.ok() && raw.release(block.handle) == capture::OperationStatus::kOk,
                   "healthy GPIO8 epoch delivers a block");
          }
        }
        if (mode == Mode::kPoll || mode == Mode::kInterrupt) {
          expect(wide ? paired.rawSnapshot().faulted : raw.rawSnapshot().faulted,
                 "owned ERR latches before STOP");
          expect(pit.TCTRL == PIT_TCTRL_TEN, "GPIO fault leaves shared PIT to its owner");
        }
        if (!standalone) pit.TCTRL = 0U;
        if (wide) {
          const auto report = standalone ? paired.stop() : paired.stopAfterTriggers();
          const auto stopped = paired.rawSnapshot();
          expect(report.ok() && report.reason == (healthy ? dual::StopReason::kStop
                                                          : dual::StopReason::kFault) &&
                     stopped.faulted == !healthy && stopped.quiescent &&
                     stopped.progress.hardware_errors == unsigned(!healthy) &&
                     stopped.progress.bank_major_loops[0] == unsigned(healthy) &&
                     stopped.progress.bank_major_loops[1] == unsigned(healthy),
                 "GPIO16 retains one fault through workspace release");
        } else {
          const auto report = standalone ? raw.stop() : raw.stopAfterTriggers();
          const auto stopped = raw.rawSnapshot();
          expect(report.ok() && stopped.faulted == !healthy && stopped.quiescent &&
                     stopped.progress.hardware_errors == unsigned(!healthy) &&
                     stopped.progress.major_loops_completed == unsigned(healthy),
                 "GPIO8 retains one fault without a phantom completion");
        }
        if (standalone) {
          expect(pair_pit.TCTRL == PIT_TCTRL_TEN && ADC_ETC_CTRL == 1U,
                 "GPIO-only STOP preserves ADC triggers");
          pair_pit.TCTRL = 0U;
          ADC_ETC_CTRL = 0U;
        }
        expect(pit.TCTRL == 0U && DMA_ERR == foreign && DMA_INT == unrelated && DMA_ERQ == 0U &&
                   fake_imxrt::interrupts_enabled, "only owned channels are cleared");
#if THINGDAQ_CARRIER_REV_C
        expect((GPIO9_PSR & thingdaq::carrier::kControlMask) == CORE_PIN4_BITMASK &&
                   (GPIO9_GDIR & CORE_PIN5_BITMASK) == 0U,
               "STOP leaves OE high and DIR passive");
#endif
      }
    }
  }
}

#if THINGDAQ_GPIO8_INDEX
void testIndexedCapture() {
  auto &raw = capture::teensyRawCapture();
  auto &pit = IMXRT_PIT_CHANNELS[board::kGpioPitChannel];
  auto &tcd = route::edmaTcd();
  const auto profile = static_cast<thingdaq::protocol_v2::RateProfile>(7U);
  for (bool delayed : {false, true, false}) {
    expect(raw.start(profile) == capture::StartStatus::kOk, "indexed restart");
    expect(pit.LDVAL == 1U && tcd.BITER_ELINKNO == 4032U &&
           (GPIO2_GDIR & board::kGpio2PsrCaptureMask) == 0U, "minimum load and input mask");
    for (unsigned batch = 0U; batch < 9U; ++batch) {
      // Model one accepted rising edge per nonzero reload + zero.
      const auto events = 8064U / (pit.LDVAL + 1U);
      expect(events == tcd.CITER_ELINKNO, "one trigger per word");
      tcd = capture::g_gpio_raw_dma_descriptors.descriptors[capture::g_ring.queuedDestination()];
      if (delayed) tcd = capture::deadline_stop_descriptor;
      DMA_INT |= route::kEdmaChannelMask;
      fake_imxrt::interrupt_vectors[IRQ_DMA_CH2]();
      if (delayed) break;
      const auto block = raw.acquireReady();
      expect(block.ok() && block.handle.first_sample == 4032ULL * batch &&
             raw.release(block.handle) == capture::OperationStatus::kOk, "ring wrap and position");
    }
    pit.TCTRL = 0U;
    if (!delayed) {
      tcd.CITER_ELINKNO = 4015U;
      tcd.CSR |= DMA_TCD_CSR_ACTIVE;
      expect(!raw.stopAfterTriggers().ok(), "retain active DMA ownership");
      tcd.CSR = 0U;
    }
    const auto stopped = raw.stopAfterTriggers();
    expect(stopped.ok() && raw.rawSnapshot().faulted == delayed &&
           (delayed || stopped.active_samples_discarded == 17U), "fault retained or exact tail");
  }
}
#endif

#if THINGDAQ_GPIO4_PACKED
#if THINGDAQ_FLEXIO4
namespace fx = thingdaq::flexio4;
unsigned stopPhase = 0;
bool stallDma = false;

void finishCompare() {
  using namespace fake_imxrt;
  auto &t = route::edmaTcd();
  expect(flex.CTRL == 1 && flex.SHIFTSDEN == 8 && dma_erq == 4 &&
         !interrupt_enabled[2] && !interrupts_enabled, "gate before retiring DMA");
  const auto &plan = capture::g_route.image;
  fx::Receiver rx(plan);
  constexpr unsigned lanes[] = {1, 4, 2, 8, 0, 3, 5, 15};
  for (unsigned cycle = 0; cycle < 2 * plan.serviceCycles(); ++cycle) {
    if (cycle == stopPhase) {
      const auto shifted = (cycle + plan.halfPeriod()) / (2 * plan.halfPeriod());
      expect(rx.valid == shifted, "partial shifter count before final compare");
      rx.requestStop();
    }
    rx.tick(plan, lanes[rx.samples % 8]);
  }
  expect(rx.stopped && rx.samples == 8 && !rx.valid && !rx.shifterr,
         "exactly one terminal word at every stop phase");
  flex.TIMSTAT.reset(flex.TIMSTAT | 1U);
  flex.SHIFTSTAT.reset(flex.SHIFTSTAT | rx.shiftstat);
  if (stallDma) return;
  auto *out = static_cast<volatile std::uint32_t *>(t.DADDR);
  *out = rx.read();
  flex.SHIFTSTAT.reset(flex.SHIFTSTAT & ~8U);
  t.DADDR = out + 1;
  if (!--t.CITER_ELINKNO) {
    t = capture::g_gpio_raw_dma_descriptors.descriptors[capture::g_ring.queuedDestination()];
    DMA_INT |= 4;
    interrupt_pending[2] = true;
  }
}

void expectFlexioStart(const std::string &after) {
  auto &raw = capture::teensyRawCapture();
  constexpr auto page = static_cast<thingdaq::protocol_v2::RateProfile>(6U);
  static_assert(thingdaq::board_profile::packedPage(6U));
  const auto resources = fx::snapshot();
  expect(resources.channel_free && resources.irq_free && resources.source65_free,
         after + ": DMA requests, IRQ and source released");
  expect(resources.tcd_free, after + ": FlexIO4 requires free channel 2 and 18 TCDs");
  const auto status = raw.startGpio4(page);
  expect(status == capture::StartStatus::kOk, after + ": first FlexIO4 START succeeds");
  if (status != capture::StartStatus::kOk) return;
  expect(raw.stop().ok(), after + ": stop FlexIO4");
  const auto tail = raw.acquireReady();
  expect(tail.ok() && raw.release(tail.handle) == capture::OperationStatus::kOk &&
         raw.rawSnapshot().quiescent, after + ": drain final FlexIO4 word");
}

void testDualBankToFlexio() {
  using namespace fake_imxrt;
  auto &paired = dual::teensyDualBankCapture();
  constexpr auto profile = thingdaq::protocol_v2::RateProfile::kAdc1mhzGpio1mhz;
  constexpr auto samples = thingdaq::stream_layout::kV3Gpio16Samples;
  auto &pit = pit_channels[board::kGpioPitChannel];
  auto &pair_pit = pit_channels[thingdaq::protocol_v1::kAdcTriggerPairPitChannel];
  for (bool combined : {false, true}) {
    const std::string mode = combined ? "ADC+GPIO16" : "GPIO16";
    const auto started = combined ? paired.prepare(2U, profile, samples)
                                  : paired.start(1U, profile, samples);
    expect(started == dual::StartStatus::kOk, mode + ": start at 1 MS/s");
    if (started != dual::StartStatus::kOk) return;
    if (combined) {
      // Model the shared trigger scheduler arming and stopping both streams.
      ADC_ETC_CTRL = dual::kAdcTriggerEnableMask;
      pair_pit.TCTRL = PIT_TCTRL_TEN;
      pit.TCTRL = PIT_TCTRL_TEN;
    }
    queueGpioCompletion(dual::Bank::kPrimary, true);
    queueGpioCompletion(dual::Bank::kAuxiliary, true);
    if (combined) {
      pit.TCTRL = 0U;
      pair_pit.TCTRL = 0U;
      ADC_ETC_CTRL = 0U;
    }
    const auto stopped = combined ? paired.stopAfterTriggers() : paired.stop();
    const auto block = paired.acquireReady();
    expect(stopped.ok() && stopped.ready_buffers_to_drain == 1U &&
           block.ok() && block.handle.sample_count == samples &&
           paired.release(block.handle) == dual::OperationStatus::kOk &&
           paired.rawSnapshot().quiescent, mode + ": drain joined block after STOP");
    expect(fx::tcdFree(board::kAuxGpioEdmaChannel), mode + ": retire channel 3 TCD");
    expectFlexioStart(mode);
  }

  // SERQ is written after both TCDs are installed. Fail the route readback.
  const auto writes = set_request.writes[board::kAuxGpioEdmaChannel];
  set_request.ignored_mask = route::kAuxEdmaChannelMask;
  const auto failed = paired.start(3U, profile, samples);
  set_request.ignored_mask = 0U;
  expect(failed == dual::StartStatus::kHardwareError &&
         set_request.writes[board::kAuxGpioEdmaChannel] == writes + 1U &&
         !paired.rawSnapshot().hardware_prepared && paired.rawSnapshot().quiescent,
         "GPIO16 rolls back failed ERQ readback");
  expect(fx::tcdFree(board::kAuxGpioEdmaChannel), "GPIO16 rollback retires channel 3 TCD");
  expectFlexioStart("GPIO16 rollback");

  expect(paired.start(4U, profile, samples) == dual::StartStatus::kOk,
         "restart GPIO16 after rollback");
  auto &aux = route::auxEdmaTcd();
  aux.CSR |= DMA_TCD_CSR_ACTIVE;
  expect(!paired.stop().ok() && dual::g_primary_vector.owned() &&
         dual::g_auxiliary_vector.owned() && route::edmaTcd().SADDR == &GPIO2_PSR &&
         aux.SADDR == &GPIO1_PSR, "active auxiliary DMA retains both leases and TCDs");
  aux.CSR = static_cast<std::uint16_t>(aux.CSR & ~DMA_TCD_CSR_ACTIVE);
  expect(paired.stop().ok() && fx::tcdFree(board::kAuxGpioEdmaChannel),
         "retry GPIO16 STOP after both banks idle");
  expectFlexioStart("GPIO16 STOP retry");
}

void testClockDiagnosticToFlexio() {
  auto &runner = thingdaq::gpio_clock::teensyRunner();
  constexpr thingdaq::protocol::GpioClockDiagnosticRequest request{1000000U, 32U};
  constexpr auto channel_error = thingdaq::gpio_clock::errorBit(
      thingdaq::protocol_v1::GpioClockError::kEdmaChannelError);
  fake_imxrt::clear_request.ignored_mask = route::kEdmaChannelMask;
  const auto stuck = runner.run(request);
  expect(stuck.ok() && (stuck.response.hardware_error_flags & channel_error) &&
         route::edmaRequestBusy() && route::edmaTcd().SADDR && route::edmaTcd().DADDR,
         "clock diagnostic reports stuck ERQ and retains the live TCD");
  fake_imxrt::clear_request.ignored_mask = 0U;
  route::disableEdmaRequest();

  const auto result = runner.run(request);
  const auto &response = result.response;
  expect(result.ok() && !response.hardware_error_flags &&
         response.dma_sample_count == 32U && response.tcd_saddr && response.tcd_daddr &&
         response.tcd_citer_final == response.tcd_biter - 32U,
         "1 MHz clock diagnostic preserves the measured TCD snapshot");
  expectFlexioStart("GPIO clock diagnostic");
}
#endif

void testPackedBackend() {
  using namespace fake_imxrt;
  using Status = capture::StartStatus;
  using Profile = thingdaq::protocol_v2::RateProfile;
  auto &raw = capture::teensyRawCapture();
  auto &t = route::edmaTcd();
  const auto eight = static_cast<Profile>(6U);
  for (unsigned i = 6; i <= 13; ++i) {
    mux[i] = 5U;
    pad[i] = 0x10838U;
  }
  auto noPadWrites = [] {
    expect(register_write_count <= register_writes.size(), "pad trace complete");
    for (const auto &write : register_writes)
      for (unsigned i = 6; i <= 13; ++i)
        if (write.address == &mux[i] || write.address == &pad[i])
          expect(false, "unexpected pad write during rejected admission");
  };
  clearRegisterWrites();
  expect(raw.start(static_cast<Profile>(8U)) == Status::kHardwareError,
         "FlexIO-only page cannot select PSR");
  noPadWrites();
#if THINGDAQ_FLEXIO4
  static_assert(thingdaq::settings::boardSupports(
      thingdaq::settings::record(thingdaq::protocol_v3::kGpio4Trial[4])));
  flex.SHIFTSTAT.finish = finishCompare;
  flex.SHIFTSTAT.reset(0x80);
  flex.SHIFTERR.reset(0x40);
  flex.TIMSTAT.reset(0x10);
  flex.SHIFTCFG[0] = 0xF00;
  ccgr3 = 0x80;
  pll_usb1 = 0x80003040U;
  cscmr2 = 0x12;
  cs1cdr = 5;
  flex.PARAM = 0x02200808;
  pit_channels[0].TCTRL = 1;
  xbara1_ctrl[0] = 0x91;
  gpr27 = 0xDEADBEEF;
  const auto restored = [&] {
    expect(flex.TIMSTAT == 0x10 && flex.SHIFTERR == 0x40 && flex.SHIFTSTAT == 0x80 &&
           !flex.SHIFTCTL[0] && flex.SHIFTCFG[0] == 0xF00 && !interrupt_pending[2] &&
           !flex.CTRL && !flex.SHIFTSDEN && !flex.TIMCTL[0] && !flex.SHIFTCTL[3] &&
           !dma_erq && !dmamux_chcfg[2] && !interrupt_enabled[2] && !interrupt_vectors[2] &&
           !dma_channel_allocated_mask && !t.DADDR && !t.SADDR && !t.CSR &&
           !raw.rawSnapshot().hardware_prepared && raw.rawSnapshot().quiescent &&
           ccgr3 == 0x80 && !ccm_ccgr5 && cscmr2 == 0x12 && cs1cdr == 5 &&
           pit_channels[0].TCTRL == 1 && xbara1_ctrl[0] == 0x91 && gpr27 == 0xDEADBEEF,
           "release route, keep unrelated clocks, PIT, XBAR and GPIO aliases");
    for (unsigned i = 6; i <= 13; ++i)
      expect(mux[i] == 5 && pad[i] == 0x10838, "restore passive pads");
  };
  clearRegisterWrites();
  expect(raw.inspectGpio4(eight) == Status::kOk && !register_write_count,
         "read-only preflight ignores an unrelated running PIT");
  // Check the higher-rate hardware images before enabling requests.
  thingdaq::flexio4::Route trial{};
  fx::Request wrong{8000000};
  wrong.pins = {10, 11, 12, 13};
  expect(!trial.claim(wrong), "reject wire order as a physical lane map");
  noPadWrites();
  for (auto mhz : {16U, 20U, 24U}) {
    expect(trial.claim({mhz * 1000000U}) && trial.configureStopped() &&
           !flex.CTRL && !flex.SHIFTSDEN && flex.TIMCMP[0] == (mhz == 24 ? 0xF01U : 0xF02U) &&
           cs1cdr == (mhz == 20 ? 0x6000005U : 0x8000005U), "higher rate stopped image");
    trial.release();
    restored();
  }
  expect(!trial.claim({32000000}), "unattainable clock");
  restored();
  const auto reject = [&] {
    clearRegisterWrites();
    const auto writes = set_request.writes[2];
    expect(raw.startGpio4(eight) == Status::kResourceBusy &&
           set_request.writes[2] == writes && !flex.CTRL && !flex.SHIFTSDEN &&
           !raw.rawSnapshot().hardware_prepared && !capture::g_dma_vector.owned() &&
           ccgr3 == 0x80 && !ccm_ccgr5 && cs1cdr == 5 && mux[10] == 5,
           "reject before arm or pad mutation");
    noPadWrites();
  };
  expect(raw.startGpio4(static_cast<Profile>(4U)) == Status::kHardwareError,
         "no unnegotiated rate");
  mux[11] = 3; reject(); mux[11] = 5;
  GPIO7_GDIR = 8; reject(); GPIO7_GDIR = 0;
  flex.PARAM = 0; reject(); flex.PARAM = 0x02200808;
  flex.TIMCTL[7] = 1; reject(); flex.TIMCTL[7] = 0;
  flex.SHIFTSDEN.reset(4); expect(raw.startGpio4(eight) == Status::kResourceBusy &&
                               flex.SHIFTSDEN == 4, "preserve shifter 2 DMA");
  flex.SHIFTSDEN.reset();
  pll_usb1 |= 0x10000; reject(); pll_usb1 = 0x80003040U;
  ccgr7 = 1U << 12; reject(); ccgr7 = 0;
  dma_channel_allocated_mask = 4; reject(); dma_channel_allocated_mask = 0;
  interrupt_pending[2] = true; reject(); interrupt_pending[2] = false;
  interrupt_vectors[2] = [] {}; reject(); interrupt_vectors[2] = nullptr;
  dma_tcd[18].CSR = 2; reject();
  expect(dma_tcd[18].CSR == 2, "preserve foreign DMA18 descriptor");
  dma_tcd[18].CSR = 0;
  t.BITER_ELINKNO = 1; reject();
  expect(t.BITER_ELINKNO == 1, "preserve foreign DMA2 descriptor");
  t.BITER_ELINKNO = 0;
  dmamux_chcfg[31] = 0x80000041U; reject(); dmamux_chcfg[31] = 0;
  set_request.ignored_mask = 4;
  expect(raw.startGpio4(eight) == Status::kHardwareError && !flex.SHIFTSDEN.armed,
         "failed ERQ readback cannot start shifter");
  set_request.ignored_mask = 0;
  restored();
  constexpr unsigned compares[] = {0xF05, 0xF04, 0xF02, 0xF02, 0xF01};
  for (auto id : {6U, 7U, 8U, 9U, 10U}) {
    const bool fast = id == 7 || id == 9;
    clearRegisterWrites();
    flex.SHIFTSDEN.armed = false;
    const auto status = raw.startGpio4(static_cast<Profile>(id));
    expect(status == Status::kOk, "admitted FlexIO START");
    if (status != Status::kOk) return;
    expect(raw.startGpio4(eight) == Status::kAlreadyRunning &&
           flex.SHIFTSDEN.armed && flex.SHIFTSDEN == 8 && flex.CTRL == 1 &&
           register_writes[register_write_count - 1].address == &flex.CTRL &&
           flex.SHIFTCTL[3] == 1 && flex.SHIFTCFG[3] == 0x30000 &&
           flex.SHIFTCTL[0] == 0x01000002 && flex.TIMCTL[0] == 0x01400001 &&
           flex.TIMCFG[0] == 0x01003200 &&
           flex.TIMCMP[0] == compares[id - 6] && cscmr2 == 0x180012 &&
           cs1cdr == (fast ? 0x6000005U : 0x8000005U), "FLEXEN last, exact clock");
    expect(t.SADDR == &flex.SHIFTBUF[3] && t.DOFF == 4 && t.ATTR == 0x202 &&
           t.NBYTES_MLNO == 4 && t.BITER_ELINKNO == 504 && t.CITER_ELINKNO == 504 &&
           !(reinterpret_cast<std::uintptr_t>(t.DADDR) & 31U) &&
           raw.rawSnapshot().progress.cache_dma_discards == 5, "aligned cache-primed DMA");
    for (unsigned i = 6; i <= 13; ++i)
      expect(mux[i] == (i < 10 ? 5U : 0x14U) && pad[i] == (i < 10 ? 0x10838U : 0x10000U),
             "only ALT4 input pads D10-D13");
    auto *words = static_cast<volatile std::uint32_t *>(t.DADDR);
    words[0] = 0x76543210;
    words[503] = 0xFEDCBA98;
    t = capture::g_gpio_raw_dma_descriptors.descriptors[capture::g_ring.queuedDestination()];
    DMA_INT |= 4;
    interrupt_vectors[2]();
    const auto block = raw.acquireReady();
    expect(block.ok() && block.handle.sample_count == 4032 &&
           block.handle.words[1] == 1 && block.handle.words[4031] == 15 &&
           raw.release(block.handle) == capture::OperationStatus::kOk, "logical snapshot count");
    expect(raw.stop().ok(), "stop idle channel");
    const auto readback = raw.rawSnapshot().progress;
    expect(readback.capture_root_hz == (fast ? 120000000U : 96000000U) &&
           readback.capture_compare == compares[id-6] &&
           !readback.descriptor_errors && !readback.shifter_overflows,
           "retain exact clock after restore and reset errors on START");
    const auto last = raw.acquireReady();
    expect(last.ok() && last.handle.sample_count == 8 && last.handle.first_sample == 4032 &&
           last.handle.words[1] == 4 && last.handle.words[2] == 2 &&
           last.handle.words[7] == 15 && raw.rawSnapshot().completed_samples == 4040 &&
           raw.release(last.handle) == capture::OperationStatus::kOk, "verified final word");
    restored();
  }
  const auto start = [&] {
    clearRegisterWrites();
    expect(raw.startGpio4(eight) == Status::kOk, "restart after quiescence");
  };
  for (stopPhase = 0; stopPhase < 96; ++stopPhase) {
    start();
    interrupt_vectors[2]();  // no INT from this epoch
    expect(raw.rawSnapshot().stale_dma_completions == 1 && !raw.rawSnapshot().faulted,
           "ignore stale vector before first major");
    const unsigned words = stopPhase == 95 ? 503 : 2;
    t.DADDR = static_cast<volatile std::uint32_t *>(t.DADDR) + words;
    t.CITER_ELINKNO = static_cast<std::uint16_t>(504 - words);
    const auto report = raw.stop();
    expect(report.ok() && !report.active_samples_discarded && report.ready_buffers_to_drain == 1,
           "final compare including pending major");
    const auto block = raw.acquireReady();
    expect(block.ok() && block.handle.sample_count == 8 * (words + 1) &&
           block.handle.words[8 * words] == 1 && !raw.acquireReady().ok() &&
           raw.startGpio4(eight) == Status::kNotQuiescent &&
           raw.release(block.handle) == capture::OperationStatus::kOk, "single tail lease");
    restored();
  }
  stopPhase = 0;
  start();
  auto stale = interrupt_vectors[2];
  t = capture::g_gpio_raw_dma_descriptors.descriptors[capture::g_ring.queuedDestination()];
  DMA_INT |= 4;
  expect(raw.stop().ok() && raw.rawSnapshot().completed_samples == 4040,
         "pending major followed by the last word");
  auto first = raw.acquireReady();
  auto second = raw.acquireReady();
  expect(first.ok() && second.ok() && first.handle.first_sample == 0 &&
         second.handle.first_sample == 4032 && second.handle.sample_count == 8 &&
         raw.release(first.handle) == capture::OperationStatus::kOk &&
         raw.release(second.handle) == capture::OperationStatus::kOk, "ordered STOP drain");
  restored();
  DMA_INT |= 4;
  stale();
  expect(DMA_INT == 4, "retired ISR cannot acknowledge the next owner");
  DMA_INT = 0;
  start();
  t.CITER_ELINKNO = 502;
  expect(!raw.stop().ok() && raw.rawSnapshot().progress.descriptor_errors == 1 &&
         !raw.acquireReady().ok(), "reject CITER inconsistent with DADDR");
  restored();
  start();
  stallDma = true;
  t.CSR |= DMA_TCD_CSR_ACTIVE;
  expect(!raw.stop().ok() && raw.rawSnapshot().hardware_prepared && !flex.CTRL &&
         !dma_erq && dma_channel_allocated_mask == 4 && mux[10] == 0x14 &&
         raw.startGpio4(eight) == Status::kAlreadyRunning, "retain live descriptor");
  stallDma = false;
  t.CSR = static_cast<std::uint16_t>(t.CSR & ~DMA_TCD_CSR_ACTIVE);
  expect(!raw.stop().ok() && !raw.acquireReady().ok(), "timeout cannot publish a tail");
  restored();
  start();
  flex.SHIFTERR.reset(0x48);
  expect(raw.snapshot().shifter_overflows == 1 && raw.rawSnapshot().progress.shifter_overflows == 1 &&
         raw.rawSnapshot().faulted && !raw.stop().ok(), "latch overrun once");
  restored();
  start();
  t = capture::deadline_stop_descriptor;
  DMA_INT |= 4;
  interrupt_vectors[2]();
  expect(raw.snapshot().descriptor_errors == 1 && !raw.stop().ok() &&
         !raw.acquireReady().ok(), "missed ESG deadline");
  restored();
  start();
  for (unsigned i = 0; i < 3; ++i) {
    t = capture::g_gpio_raw_dma_descriptors.descriptors[capture::g_ring.queuedDestination()];
    DMA_INT |= 4;
    interrupt_vectors[2]();
  }
  expect(raw.snapshot().descriptor_errors == 1 && !raw.stop().ok() &&
         raw.rawSnapshot().ready_depth == 3, "stop on exhaustion without overwriting READY");
  for (unsigned i = 0; i < 3; ++i) {
    const auto ready = raw.acquireReady();
    expect(ready.ok() && ready.handle.first_sample == i * 4032 &&
           raw.release(ready.handle) == capture::OperationStatus::kOk, "drain older blocks");
  }
  restored();
  start();
  raw.disableInputs();
  expect(raw.stopAfterTriggers().ok() && !raw.acquireReady().ok(), "reject cancelled epoch");
  restored();
  pit_channels[0].TCTRL = 0;
  xbara1_ctrl[0] = 0;
  testDualBankToFlexio();
  testClockDiagnosticToFlexio();
#else
  static_assert(!thingdaq::settings::boardSupports(
      thingdaq::settings::record(thingdaq::protocol_v3::kFlexio4Configurations[0])));
  expect(raw.startGpio4(static_cast<Profile>(8U)) == Status::kHardwareError,
         "unavailable FlexIO page rejected");
  noPadWrites();
  expect(raw.startGpio4(eight) == Status::kOk && t.SADDR == &GPIO2_PSR &&
         t.BITER_ELINKNO == 4032 && dmamux_chcfg[2] == 0x8000001E &&
         pit_channels[0].LDVAL == 2, "packed GPIO2 remains default");
  pit_channels[0].TCTRL = 0;
  expect(raw.stopAfterTriggers().ok(), "stop GPIO2 control");
#endif
}
#endif

int main() {
#if THINGDAQ_GPIO4_PACKED
  testPackedBackend();
#endif
  testCaptureDmaFaults();
#if THINGDAQ_GPIO8_INDEX
  testIndexedCapture();
#endif
  testCarrierControl();
  testInterruptVectorOwnershipAndRollback();
  testReservedPrioritiesAreUniqueAcrossModeChanges();
  testGpioAliasAndDirectionIsolation();
  testAuxiliaryAliasAndDirectionIsolation();
  testOnlyReservedPitAndClockGatesChange();
  testOnlyReservedXbarOutputChanges();
  testPairedXbarSharedRegisterRmwAndTeardown();
  testOnlyReservedEdmaChannelChanges();
  testPairedEdmaSetupRateChangesAndRepeatedTeardown();
  if (failures != 0) {
    std::cerr << failures << " GPIO register assertion(s) failed\n";
    return 1;
  }
  std::cout << "GPIO register configuration tests passed\n";
  return 0;
}
