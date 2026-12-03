#include "input_experiment_profile.h"

#include "adc_trigger_teensy.h"

#if defined(ARDUINO_TEENSY40) && defined(__IMXRT1062__)

#include <array>
#include <cstdint>

#include <core_pins.h>
#include <imxrt.h>

#include "board_config.h"
#include "gpio_dma_route_teensy.h"
#include "interrupt_guard_teensy.h"
#include "variable_rate_scheduler_teensy.h"

#define THINGDAQ_ADC_TRIGGER_TARGET_COLD_CODE(section_name) \
  __attribute__((section(section_name), noinline, noipa, used))
#define THINGDAQ_ADC_TRIGGER_TARGET_HOT_CODE \
  __attribute__((optimize("Os"), noinline, noipa, used))

namespace thingdaq::adc_trigger {
namespace {

constexpr std::uint32_t kTriggerEnableMask =
    (std::uint32_t{1U} << protocol_v1::kAdcTriggerQueues[0]) |
    (std::uint32_t{1U} << protocol_v1::kAdcTriggerQueues[1]);
constexpr std::uint32_t kAdcHardwareTriggerChannel = ADC_HC_ADCH(16U);
constexpr std::uint32_t kDone0Mask =
    ADC_ETC_DONE0_1_IRQ_TRIG_DONE0(protocol_v1::kAdcTriggerQueues[0]);
constexpr std::uint32_t kDone1Mask =
    ADC_ETC_DONE0_1_IRQ_TRIG_DONE1(protocol_v1::kAdcTriggerQueues[1]);
constexpr std::uint32_t kTriggerErrorMask =
    ADC_ETC_DONE2_ERR_IRQ_TRIG_ERR(protocol_v1::kAdcTriggerQueues[0]) |
    ADC_ETC_DONE2_ERR_IRQ_TRIG_ERR(protocol_v1::kAdcTriggerQueues[1]);
constexpr std::uint32_t kAdcClockGateMask =
    CCM_CCGR1_ADC1(CCM_CCGR_ON) | CCM_CCGR1_ADC2(CCM_CCGR_ON);

volatile std::uint32_t g_completion_counts[kConverterCount]{};
volatile std::uint32_t g_first_completion_cycles[kConverterCount]{};
volatile std::uint32_t g_trigger_error_flags = 0U;
volatile std::uint32_t g_trigger_error_count = 0U;
std::uint32_t g_done0_1_irq_final = 0U;
std::uint32_t g_done2_err_irq_final = 0U;

void barrier() { gpio_dma_route::barrier(); }

volatile std::uint16_t *xbarSelectRegister(std::uint8_t output) {
  return &XBARA1_SEL0 + output / 2U;
}

std::uint16_t xbarSelectionMask(std::uint8_t output) {
  return (output & 1U) != 0U ? 0xFF00U : 0x00FFU;
}

std::uint8_t xbarSelectionShift(std::uint8_t output) {
  return (output & 1U) != 0U ? 8U : 0U;
}

void connectXbar(std::uint8_t input, std::uint8_t output) {
  volatile std::uint16_t *const selection = xbarSelectRegister(output);
  const std::uint16_t mask = xbarSelectionMask(output);
  const std::uint8_t shift = xbarSelectionShift(output);
  *selection = static_cast<std::uint16_t>(
      (*selection & static_cast<std::uint16_t>(~mask)) |
      (static_cast<std::uint16_t>(input) << shift));
}

std::uint8_t selectedXbarInput(std::uint8_t output) {
  return static_cast<std::uint8_t>(
      (*xbarSelectRegister(output) & xbarSelectionMask(output)) >>
      xbarSelectionShift(output));
}

IMXRT_PIT_CHANNEL_t &masterPit() {
  return IMXRT_PIT_CHANNELS[protocol_v1::kAdcTriggerGpioMasterPitChannel];
}

IMXRT_PIT_CHANNEL_t &pairPit() {
  return IMXRT_PIT_CHANNELS[protocol_v1::kAdcTriggerPairPitChannel];
}

auto &triggerQueue(std::size_t converter) {
  return IMXRT_ADC_ETC.TRIG[protocol_v1::kAdcTriggerQueues[converter]];
}

std::uint32_t chainConfiguration(std::size_t converter) {
  const std::uint32_t interrupt =
      converter == 0U ? ADC_ETC_TRIG_CHAIN_IE0(1U)
                      : ADC_ETC_TRIG_CHAIN_IE0(2U);
  return interrupt | ADC_ETC_TRIG_CHAIN_HWTS0(1U) |
         ADC_ETC_TRIG_CHAIN_CSEL0(protocol_v1::kAdcChannels[converter]);
}

THINGDAQ_ADC_TRIGGER_TARGET_COLD_CODE(
    ".flashmem.adc_trigger.target_capture_evidence")
HardwareEvidence captureEvidence() {
  HardwareEvidence evidence{};
  evidence.ccm_cscmr1_configured = CCM_CSCMR1;
  evidence.ccm_ccgr1_configured = CCM_CCGR1;
  evidence.ccm_ccgr2_configured = CCM_CCGR2;
  evidence.pit_mcr_configured = PIT_MCR;
  evidence.gpio_master_tctrl_configured = masterPit().TCTRL;
  evidence.pair_tctrl_configured = pairPit().TCTRL;
  evidence.adc_etc_ctrl_configured = ADC_ETC_CTRL;
  for (std::size_t index = 0U; index < kConverterCount; ++index) {
    evidence.trigger_ctrl_configured[index] = triggerQueue(index).CTRL;
    evidence.trigger_counter_configured[index] = triggerQueue(index).COUNTER;
    evidence.chain_configured[index] = triggerQueue(index).CHAIN_1_0;
    evidence.xbar_sel_configured[index] =
        *xbarSelectRegister(protocol_v1::kAdcTriggerXbarOutputs[index]);
  }
  evidence.done0_1_irq_final = g_done0_1_irq_final;
  evidence.done2_err_irq_final = g_done2_err_irq_final;
  return evidence;
}

bool resourcesBusy() {
  return (masterPit().TCTRL & PIT_TCTRL_TEN) != 0U ||
         (pairPit().TCTRL & PIT_TCTRL_TEN) != 0U ||
         (ADC_ETC_CTRL & ADC_ETC_CTRL_TRIG_ENABLE(0xFFU)) != 0U ||
         (IMXRT_ADC1.GS & ADC_GS_ADACT) != 0U ||
         (IMXRT_ADC2.GS & ADC_GS_ADACT) != 0U;
}

bool clocksValid() {
  const variable_rate::Schedule &schedule =
      variable_rate::teensySelectedSchedule();
  return F_BUS_ACTUAL == schedule.clocks.ipg_hz &&
         F_CPU_ACTUAL == schedule.clocks.dwt_hz &&
         (CCM_CSCMR1 & gpio_dma_route::kPerclkMask) ==
             gpio_dma_route::kPerclk24M &&
         (CCM_CCGR1 & (gpio_dma_route::kPitGateMask |
                       kAdcClockGateMask)) ==
             (gpio_dma_route::kPitGateMask | kAdcClockGateMask) &&
         (CCM_CCGR2 & gpio_dma_route::kXbarGateMask) ==
             gpio_dma_route::kXbarGateMask;
}

bool xbarValid() {
  return selectedXbarInput(protocol_v1::kAdcTriggerXbarOutputs[0]) ==
             protocol_v1::kAdcTriggerXbarInputs[0] &&
         selectedXbarInput(protocol_v1::kAdcTriggerXbarOutputs[1]) ==
             protocol_v1::kAdcTriggerXbarInputs[1];
}

THINGDAQ_ADC_TRIGGER_TARGET_COLD_CODE(
    ".flashmem.adc_trigger.target_queues_valid")
bool queuesValid() {
  const variable_rate::Schedule &schedule =
      variable_rate::teensySelectedSchedule();
  if (ADC_ETC_CTRL !=
          ADC_ETC_CTRL_PRE_DIVIDER(schedule.adc_etc_predivider) ||
      masterPit().LDVAL != schedule.gpio_master_pit_load ||
      pairPit().LDVAL != schedule.adc_pair_pit_load ||
      masterPit().TCTRL != 0U || pairPit().TCTRL != PIT_TCTRL_CHN) {
    return false;
  }
  for (std::size_t index = 0U; index < kConverterCount; ++index) {
    if (triggerQueue(index).CTRL != ADC_ETC_TRIG_CTRL_TRIG_CHAIN(0U) ||
        triggerQueue(index).COUNTER != variable_rate::adcEtcInitialDelay(
                                           index == 0U
                                               ? schedule.adc0_initial_delay
                                               : schedule.adc1_initial_delay) ||
        triggerQueue(index).CHAIN_1_0 != chainConfiguration(index)) {
      return false;
    }
  }
  return true;
}

bool convertersHardwareTriggered() {
  return (IMXRT_ADC1.CFG & ADC_CFG_ADTRG) != 0U &&
         (IMXRT_ADC2.CFG & ADC_CFG_ADTRG) != 0U &&
         IMXRT_ADC1.HC0 == kAdcHardwareTriggerChannel &&
         IMXRT_ADC2.HC0 == kAdcHardwareTriggerChannel;
}

void resetDiagnosticState() {
  const interrupts::Guard interrupt_guard;
  for (std::size_t index = 0U; index < kConverterCount; ++index) {
    g_completion_counts[index] = 0U;
    g_first_completion_cycles[index] = 0U;
  }
  g_trigger_error_flags = 0U;
  g_trigger_error_count = 0U;
  g_done0_1_irq_final = 0U;
  g_done2_err_irq_final = 0U;
}

THINGDAQ_ADC_TRIGGER_TARGET_COLD_CODE(
    ".flashmem.adc_trigger.target_record_diagnostic_error")
void recordDiagnosticError(std::uint32_t pending) {
  g_trigger_error_flags |= pending;
  g_trigger_error_count = 1U;
  ADC_ETC_DONE2_ERR_IRQ = pending;
}

// Keep the polling loop in ITCM even though its caller is deliberately cold.
// Masking interrupts for this bounded BOOT-only window makes each DWT timestamp
// describe when the hardware DONE bit becomes visible, rather than when NVIC
// happens to dispatch two already-pending equal-priority handlers.
THINGDAQ_ADC_TRIGGER_TARGET_HOT_CODE
void captureCompletionStatusTransitions() {
  const std::uint32_t started = ARM_DWT_CYCCNT;
  std::uint32_t captured = 0U;
  for (std::uint32_t poll = 0U;
       poll < protocol_v1::kAdcTriggerDiagnosticPollLimit; ++poll) {
#if defined(THINGDAQ_ADC_TRIGGER_DIAGNOSTIC_POLL_HOOK)
    THINGDAQ_ADC_TRIGGER_DIAGNOSTIC_POLL_HOOK();
#endif
    const std::uint32_t done_pending =
        ADC_ETC_DONE0_1_IRQ & (kDone0Mask | kDone1Mask);
    const std::uint32_t error_pending =
        ADC_ETC_DONE2_ERR_IRQ & kTriggerErrorMask;
    const std::uint32_t observed = ARM_DWT_CYCCNT;
    const std::uint32_t first_pending = done_pending & ~captured;

    if ((first_pending & kDone0Mask) != 0U) {
      g_first_completion_cycles[0] = observed;
      g_completion_counts[0] = 1U;
      captured |= kDone0Mask;
    }
    if ((first_pending & kDone1Mask) != 0U) {
      g_first_completion_cycles[1] = observed;
      g_completion_counts[1] = 1U;
      captured |= kDone1Mask;
    }
    if (first_pending != 0U) {
      ADC_ETC_DONE0_1_IRQ = first_pending;
    }
    if (error_pending != 0U) {
      recordDiagnosticError(error_pending);
      return;
    }
    if (captured == (kDone0Mask | kDone1Mask) ||
        observed - started >= kDiagnosticDeadlineCycles) {
      return;
    }
  }
}

// Enter ITCM before enabling the first trigger. A cold flash readback path
// between timer start and the polling function can let both DONE bits latch
// before the first observation, producing a false zero phase difference.
THINGDAQ_ADC_TRIGGER_TARGET_HOT_CODE
bool armTimersAndObserve(bool completion_diagnostic) {
#if THINGDAQ_EXPERIMENTAL_COMPOSITE_RATES
  // RT1060 RM 53.4.1.1: LDVAL written while enabled takes effect on
  // reload. Start PIT1 on the first GPIO edge, then divide subsequent edges.
  const std::uint32_t reload = pairPit().LDVAL;
  const bool prime_epoch = !completion_diagnostic && reload != 0U;
  if (prime_epoch) pairPit().LDVAL = 0U;
#endif
  pairPit().TCTRL = PIT_TCTRL_CHN | PIT_TCTRL_TEN;
#if THINGDAQ_EXPERIMENTAL_COMPOSITE_RATES
  if (prime_epoch) {
    barrier();
    pairPit().LDVAL = reload;
    barrier();
    if (pairPit().LDVAL != reload || pairPit().CVAL != 0U) return false;
  }
#endif
  masterPit().TCTRL = PIT_TCTRL_TEN;
  barrier();
  const bool armed =
      (ADC_ETC_CTRL & ADC_ETC_CTRL_TRIG_ENABLE(kTriggerEnableMask)) ==
          ADC_ETC_CTRL_TRIG_ENABLE(kTriggerEnableMask) &&
      (pairPit().TCTRL & PIT_TCTRL_TEN) != 0U &&
      (masterPit().TCTRL & PIT_TCTRL_TEN) != 0U;
  if (completion_diagnostic && armed) {
    captureCompletionStatusTransitions();
  }
  return armed;
}

class TeensyPlatform final : public Platform {
 public:
  THINGDAQ_ADC_TRIGGER_TARGET_COLD_CODE(
      ".flashmem.adc_trigger.target_configure")
  ConfigureResult configureStopped() override {
    ConfigureResult result{};
    if (resourcesBusy()) {
      result.error_flags |=
          triggerError(protocol_v1::AdcTriggerError::kResourceBusy);
      result.evidence = captureEvidence();
      return result;
    }

    const variable_rate::Schedule &schedule =
        variable_rate::teensySelectedSchedule();
    gpio_dma_route::enableClockGates();
    CCM_CCGR1 |= kAdcClockGateMask;
    gpio_dma_route::configureStoppedPit(
        schedule.gpio_master_pit_load);
    pairPit().TCTRL = 0U;
    pairPit().TFLG = PIT_TFLG_TIF;
    pairPit().LDVAL = schedule.adc_pair_pit_load;
    pairPit().TCTRL = PIT_TCTRL_CHN;

    for (std::size_t index = 0U; index < kConverterCount; ++index) {
      connectXbar(protocol_v1::kAdcTriggerXbarInputs[index],
                  protocol_v1::kAdcTriggerXbarOutputs[index]);
    }

    // CTRL resets with both SOFTRST and TSC_BYPASS set.  On i.MX RT1062 the
    // first write clears SOFTRST only; a second write is required to clear
    // TSC_BYPASS so ADC_ETC channel 1 can control ADC2.  PJRC's target ADC
    // setup uses the same two-write sequence.
    const std::uint32_t adc_etc_control =
        ADC_ETC_CTRL_PRE_DIVIDER(schedule.adc_etc_predivider);
    ADC_ETC_CTRL = adc_etc_control;
    ADC_ETC_CTRL = adc_etc_control;
    ADC_ETC_DMA_CTRL = 0U;
    for (std::size_t index = 0U; index < kConverterCount; ++index) {
      triggerQueue(index).CTRL = ADC_ETC_TRIG_CTRL_TRIG_CHAIN(0U);
      triggerQueue(index).COUNTER = variable_rate::adcEtcInitialDelay(
          index == 0U ? schedule.adc0_initial_delay
                      : schedule.adc1_initial_delay);
      triggerQueue(index).CHAIN_1_0 = chainConfiguration(index);
    }
    IMXRT_ADC1.CFG |= ADC_CFG_ADTRG;
    IMXRT_ADC2.CFG |= ADC_CFG_ADTRG;
    IMXRT_ADC1.HC0 = kAdcHardwareTriggerChannel;
    IMXRT_ADC2.HC0 = kAdcHardwareTriggerChannel;
    barrier();

    if (masterPit().TCTRL == 0U && pairPit().TCTRL == PIT_TCTRL_CHN &&
        (ADC_ETC_CTRL & ADC_ETC_CTRL_TRIG_ENABLE(0xFFU)) == 0U) {
      result.configuration_flags |= configurationFlag(
          protocol_v1::AdcTriggerConfigurationFlag::kConfiguredStopped);
    }
    if (clocksValid()) {
      result.configuration_flags |= configurationFlag(
          protocol_v1::AdcTriggerConfigurationFlag::kClocksValid);
    } else {
      if ((CCM_CSCMR1 & gpio_dma_route::kPerclkMask) !=
          gpio_dma_route::kPerclk24M) {
        result.error_flags |=
            triggerError(protocol_v1::AdcTriggerError::kPerclkMismatch);
      }
      if (F_BUS_ACTUAL != schedule.clocks.ipg_hz ||
          F_CPU_ACTUAL != schedule.clocks.dwt_hz) {
        result.error_flags |=
            triggerError(protocol_v1::AdcTriggerError::kIpgClockMismatch);
      }
      if ((CCM_CCGR1 & gpio_dma_route::kPitGateMask) !=
          gpio_dma_route::kPitGateMask) {
        result.error_flags |=
            triggerError(protocol_v1::AdcTriggerError::kPitConfigMismatch);
      }
      if ((CCM_CCGR2 & gpio_dma_route::kXbarGateMask) !=
          gpio_dma_route::kXbarGateMask) {
        result.error_flags |=
            triggerError(protocol_v1::AdcTriggerError::kXbarConfigMismatch);
      }
      if ((CCM_CCGR1 & kAdcClockGateMask) != kAdcClockGateMask) {
        result.error_flags |= triggerError(
            protocol_v1::AdcTriggerError::kAdcHardwareTriggerMismatch);
      }
    }
    if (xbarValid()) {
      result.configuration_flags |= configurationFlag(
          protocol_v1::AdcTriggerConfigurationFlag::kXbarRoutesValid);
    } else {
      result.error_flags |=
          triggerError(protocol_v1::AdcTriggerError::kXbarConfigMismatch);
    }
    if (queuesValid()) {
      result.configuration_flags |= configurationFlag(
          protocol_v1::AdcTriggerConfigurationFlag::kQueuesValid);
    } else {
      result.error_flags |= triggerError(
          protocol_v1::AdcTriggerError::kAdcEtcConfigMismatch);
      if (masterPit().LDVAL !=
              schedule.gpio_master_pit_load ||
          pairPit().LDVAL != schedule.adc_pair_pit_load) {
        result.error_flags |=
            triggerError(protocol_v1::AdcTriggerError::kPitConfigMismatch);
      }
    }
    if (convertersHardwareTriggered()) {
      result.configuration_flags |= configurationFlag(
          protocol_v1::AdcTriggerConfigurationFlag::
              kAdcHardwareTriggerValid);
    } else {
      result.error_flags |= triggerError(
          protocol_v1::AdcTriggerError::kAdcHardwareTriggerMismatch);
    }
    result.evidence = captureEvidence();
    return result;
  }

  THINGDAQ_ADC_TRIGGER_TARGET_COLD_CODE(
      ".flashmem.adc_trigger.target_counter_begin")
  bool beginCycleCounter(std::uint32_t &frequency_hz) override {
    if (F_CPU_ACTUAL != input_experiment::kCpuHz) {
      frequency_hz = 0U;
      return false;
    }
    ARM_DEMCR |= ARM_DEMCR_TRCENA;
    ARM_DWT_CTRL |= ARM_DWT_CTRL_CYCCNTENA;
    barrier();
    const std::uint32_t begin = ARM_DWT_CYCCNT;
    __asm__ volatile("nop\n\tnop\n\tnop\n\tnop" : : : "memory");
    frequency_hz = F_CPU_ACTUAL;
    return ARM_DWT_CYCCNT != begin;
  }

  THINGDAQ_ADC_TRIGGER_TARGET_COLD_CODE(
      ".flashmem.adc_trigger.target_counter_read")
  std::uint32_t readCycles() override { return ARM_DWT_CYCCNT; }

  THINGDAQ_ADC_TRIGGER_TARGET_COLD_CODE(
      ".flashmem.adc_trigger.target_arm")
  bool armFromStopped(bool completion_diagnostic) override {
    if (!queuesValid() || !xbarValid() || !convertersHardwareTriggered() ||
        (IMXRT_ADC1.GS & ADC_GS_ADACT) != 0U ||
        (IMXRT_ADC2.GS & ADC_GS_ADACT) != 0U) {
      return false;
    }
    // Every run begins from freshly loaded stopped counters. Neither a stale
    // PIT flag nor the terminal counter state from BOOT diagnostics or a
    // previous acquisition defines the new run epoch.
    masterPit().TCTRL = 0U;
    pairPit().TCTRL = PIT_TCTRL_CHN;
    masterPit().TFLG = PIT_TFLG_TIF;
    pairPit().TFLG = PIT_TFLG_TIF;
    const variable_rate::Schedule &schedule =
        variable_rate::teensySelectedSchedule();
    masterPit().LDVAL = schedule.gpio_master_pit_load;
    pairPit().LDVAL = schedule.adc_pair_pit_load;
    ADC_ETC_DONE0_1_IRQ = kDone0Mask | kDone1Mask;
    ADC_ETC_DONE2_ERR_IRQ = kTriggerErrorMask;
    if (completion_diagnostic) {
      resetDiagnosticState();
      NVIC_DISABLE_IRQ(IRQ_ADC_ETC0);
      NVIC_DISABLE_IRQ(IRQ_ADC_ETC1);
      NVIC_DISABLE_IRQ(IRQ_ADC_ETC_ERR);
      NVIC_CLEAR_PENDING(IRQ_ADC_ETC0);
      NVIC_CLEAR_PENDING(IRQ_ADC_ETC1);
      NVIC_CLEAR_PENDING(IRQ_ADC_ETC_ERR);
    } else {
      // The production ADC DMA adapter already owns IRQ_ADC_ETC_ERR. The
      // completion vectors are diagnostic-only and must not race DMA buffer
      // generations or overwrite the production error observer.
      NVIC_DISABLE_IRQ(IRQ_ADC_ETC0);
      NVIC_DISABLE_IRQ(IRQ_ADC_ETC1);
      NVIC_CLEAR_PENDING(IRQ_ADC_ETC0);
      NVIC_CLEAR_PENDING(IRQ_ADC_ETC1);
    }
    const interrupts::Guard diagnostic_guard(completion_diagnostic);
    ADC_ETC_CTRL = ADC_ETC_CTRL_PRE_DIVIDER(schedule.adc_etc_predivider) |
                   ADC_ETC_CTRL_TRIG_ENABLE(kTriggerEnableMask);
    // Pulse mode means the ETC request clears on DMA acknowledgement, unlike
    // the ADC COCO request automatically cleared by ETC phase completion.
    if ((ADC_ETC_DMA_CTRL & ADC_ETC_DMA_CTRL_TRIQ_ENABLE(4U)) != 0U)
      ADC_ETC_CTRL |= ADC_ETC_CTRL_DMA_MODE_SEL;
    barrier();
    return armTimersAndObserve(completion_diagnostic);
  }

  THINGDAQ_ADC_TRIGGER_TARGET_COLD_CODE(
      ".flashmem.adc_trigger.target_completion_counts")
  std::array<std::uint32_t, kConverterCount> completionCounts() override {
    const interrupts::Guard interrupt_guard;
    const std::array<std::uint32_t, kConverterCount> result{
        g_completion_counts[0], g_completion_counts[1]};
    return result;
  }

  std::array<std::uint32_t, kConverterCount>
  THINGDAQ_ADC_TRIGGER_TARGET_COLD_CODE(
      ".flashmem.adc_trigger.target_completion_cycles")
  firstCompletionCycles() override {
    const interrupts::Guard interrupt_guard;
    const std::array<std::uint32_t, kConverterCount> result{
        g_first_completion_cycles[0], g_first_completion_cycles[1]};
    return result;
  }

  THINGDAQ_ADC_TRIGGER_TARGET_COLD_CODE(
      ".flashmem.adc_trigger.target_error_flags")
  std::uint32_t triggerErrorFlags() override {
    return g_trigger_error_flags;
  }

  THINGDAQ_ADC_TRIGGER_TARGET_COLD_CODE(
      ".flashmem.adc_trigger.target_error_count")
  std::uint32_t triggerErrorCount() override {
    return g_trigger_error_count;
  }

  THINGDAQ_ADC_TRIGGER_TARGET_COLD_CODE(
      ".flashmem.adc_trigger.target_stop")
  bool stop() override {
    masterPit().TCTRL = 0U;
    pairPit().TCTRL = PIT_TCTRL_CHN;
    ADC_ETC_CTRL = ADC_ETC_CTRL_PRE_DIVIDER(
        variable_rate::teensySelectedSchedule().adc_etc_predivider)
        // Preserve request handshake mode until the last conversion drains.
        // The ADC DMA owner's teardown clears this after triggers stop.
        | (ADC_ETC_CTRL & ADC_ETC_CTRL_DMA_MODE_SEL);
    barrier();
    const std::uint32_t started = ARM_DWT_CYCCNT;
    std::uint32_t polls = 0U;
    while (((IMXRT_ADC1.GS | IMXRT_ADC2.GS) & ADC_GS_ADACT) != 0U &&
           ARM_DWT_CYCCNT - started < kDiagnosticDeadlineCycles &&
           polls < protocol_v1::kAdcTriggerDiagnosticPollLimit) {
      ++polls;
    }
    NVIC_DISABLE_IRQ(IRQ_ADC_ETC0);
    NVIC_DISABLE_IRQ(IRQ_ADC_ETC1);
    NVIC_DISABLE_IRQ(IRQ_ADC_ETC_ERR);
    barrier();
    g_done0_1_irq_final = ADC_ETC_DONE0_1_IRQ;
    g_done2_err_irq_final = ADC_ETC_DONE2_ERR_IRQ;
    ADC_ETC_DONE0_1_IRQ = kDone0Mask | kDone1Mask;
    ADC_ETC_DONE2_ERR_IRQ = kTriggerErrorMask;
    NVIC_CLEAR_PENDING(IRQ_ADC_ETC0);
    NVIC_CLEAR_PENDING(IRQ_ADC_ETC1);
    NVIC_CLEAR_PENDING(IRQ_ADC_ETC_ERR);
    return masterPit().TCTRL == 0U && pairPit().TCTRL == PIT_TCTRL_CHN &&
           (ADC_ETC_CTRL & ADC_ETC_CTRL_TRIG_ENABLE(0xFFU)) == 0U &&
           ((IMXRT_ADC1.GS | IMXRT_ADC2.GS) & ADC_GS_ADACT) == 0U;
  }

  THINGDAQ_ADC_TRIGGER_TARGET_COLD_CODE(
      ".flashmem.adc_trigger.target_evidence")
  HardwareEvidence evidence() override { return captureEvidence(); }
};

TeensyPlatform g_platform{};
Scheduler g_scheduler{g_platform};

}  // namespace

THINGDAQ_ADC_TRIGGER_TARGET_COLD_CODE(
    ".flashmem.adc_trigger.target_singleton")
Scheduler &teensyScheduler() { return g_scheduler; }

static_assert(F_CPU == input_experiment::kCpuHz,
              "ADC trigger diagnostic requires the pinned 600 MHz target");
static_assert(XBARA1_IN_PIT_TRIGGER1 ==
              protocol_v1::kAdcTriggerXbarInputs[0]);
static_assert(XBARA1_OUT_ADC_ETC_TRIG00 ==
              protocol_v1::kAdcTriggerXbarOutputs[0]);
static_assert(XBARA1_OUT_ADC_ETC_TRIG10 ==
              protocol_v1::kAdcTriggerXbarOutputs[1]);

}  // namespace thingdaq::adc_trigger

#endif

#undef THINGDAQ_ADC_TRIGGER_TARGET_COLD_CODE
#undef THINGDAQ_ADC_TRIGGER_TARGET_HOT_CODE
