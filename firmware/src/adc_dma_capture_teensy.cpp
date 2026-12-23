#include "input_experiment_profile.h"

#include "adc_dma_capture_teensy.h"
#include "adc_dma_fault.h"

#if defined(ARDUINO_TEENSY40) && defined(__IMXRT1062__)

#include <array>
#include <cstddef>
#include <cstdint>
#include <limits>

#include <core_pins.h>
#include <imxrt.h>

#include "board_config.h"
#if defined(THINGDAQ_ADC_DMA_FAULT_DIAGNOSTIC)
#include "checksum_benchmark_teensy.h"
#endif
#include "edma_priority_teensy.h"
#include "gpio_dma_route_teensy.h"
#include "interrupt_guard_teensy.h"
#include "interrupt_vectors_teensy.h"
#if THINGDAQ_EXPERIMENTAL_COMPOSITE_RATES
#include "variable_rate_scheduler_teensy.h"
#endif

#define THINGDAQ_ADC_DMA_TARGET_COLD_CODE(section_name) \
  __attribute__((section(section_name), noinline, noipa, used))

namespace thingdaq::adc_capture {
#if defined(THINGDAQ_ADC_DMA_FAULT_DIAGNOSTIC)
THINGDAQ_ADC_DMA_TARGET_COLD_CODE(".flashmem.adc_dma.diagnostic_bytes")
std::uint8_t *fault_trace::diagnosticBytes() {
  static_assert(fault_trace::kDetailWords * 4U <= benchmark::kBufferBytes);
  return benchmark::teensyOcramBuffer().bytes.data();
}
#endif

struct alignas(board::kCacheLineBytes) DescriptorBank {
  std::array<std::array<IMXRT_DMA_TCD_t, board::kAdcDmaDescriptorCount>,
             kConverterCount>
      descriptors{};
};

PairBufferStorage g_adc_dma_buffers
    __attribute__((section(".dmabuffers"), used));
PairOverflowSink g_adc_dma_overflow_sink
    __attribute__((section(".dmabuffers"), used));
DescriptorBank g_adc_dma_descriptors
    __attribute__((section(".dmabuffers"), used));

namespace {

THINGDAQ_ADC_DMA_TARGET_COLD_CODE(".flashmem.adc_dma.allocations")
void *retainDmaAllocations() {
  __asm__ volatile(""
                   :
                   : "r"(&g_adc_dma_buffers),
                     "r"(&g_adc_dma_overflow_sink),
                     "r"(&g_adc_dma_descriptors)
                   : "memory");
  return &g_adc_dma_buffers;
}

void *volatile g_dma_allocation_link_anchor = retainDmaAllocations();
interrupts::VectorLease g_pair_vector{IRQ_DMA_CH1};
interrupts::VectorLease g_error_vector{IRQ_ADC_ETC_ERR};

constexpr std::uint16_t kTcdAttributes =
    DMA_TCD_ATTR_SSIZE(1U) | DMA_TCD_ATTR_DSIZE(1U);
constexpr std::uint16_t kTcdControl =
    DMA_TCD_CSR_ESG | DMA_TCD_CSR_INTMAJOR;
constexpr std::uint32_t kStopBoundaryTimeoutCycles =
    input_experiment::kCpuHz / 100U;
constexpr std::uint32_t kDmaAlignmentWaitCycles =
    input_experiment::kCpuHz / 100000U;
constexpr std::size_t kDmaPipelineDepth = board::kAdcDmaActivePipelineDepth;
constexpr std::size_t kInvalidPipelineIndex = kDmaPipelineDepth;
constexpr std::size_t kPairDispatchConverter = 1U;
constexpr std::uint32_t kStopBoundaryPollLimit =
    protocol_v1::kAdcTriggerDiagnosticPollLimit;
constexpr std::uint16_t stopBoundaryArmMinimumPairs(
    std::uint16_t pairs_per_buffer) {
  return static_cast<std::uint16_t>(
      (static_cast<std::uint32_t>(pairs_per_buffer) * 3U) / 4U);
}
constexpr std::uint32_t kAdcDmaChannelMask =
    (std::uint32_t{1U} <<
     board::kAdcConverterConfigurations[0].edma_channel) |
    (std::uint32_t{1U} <<
     board::kAdcConverterConfigurations[1].edma_channel);
constexpr std::uint32_t kAdcTriggerEnableMask =
    (std::uint32_t{1U} <<
     board::kAdcConverterConfigurations[0].adc_etc_trigger) |
    (std::uint32_t{1U} <<
     board::kAdcConverterConfigurations[1].adc_etc_trigger);
constexpr std::array<std::uint32_t, kConverterCount> kAdcEtcErrorMasks{
    ADC_ETC_DONE2_ERR_IRQ_TRIG_ERR(
        board::kAdcConverterConfigurations[0].adc_etc_trigger),
    ADC_ETC_DONE2_ERR_IRQ_TRIG_ERR(
        board::kAdcConverterConfigurations[1].adc_etc_trigger)};
constexpr std::uint32_t kAdcEtcErrorMask =
    kAdcEtcErrorMasks[0] | kAdcEtcErrorMasks[1];

void barrier() { gpio_dma_route::barrier(); }

template <typename Integer>
void saturatingIncrement(Integer &value) {
  if (value != std::numeric_limits<Integer>::max()) {
    ++value;
  }
}

class TeensyCacheMaintenance final : public CacheMaintenance {
 public:
  THINGDAQ_ADC_DMA_TARGET_COLD_CODE(".flashmem.adc_dma.cache_discard")
  void discardBeforeDmaWrite(void *address, std::size_t bytes) override {
    arm_dcache_delete(address, static_cast<std::uint32_t>(bytes));
  }

  THINGDAQ_ADC_DMA_TARGET_COLD_CODE(".flashmem.adc_dma.cache_invalidate")
  void invalidateBeforeCpuRead(void *address, std::size_t bytes) override {
    arm_dcache_delete(address, static_cast<std::uint32_t>(bytes));
  }
};

class TeensyCriticalSection final : public CriticalSection {
 public:
  THINGDAQ_ADC_DMA_TARGET_COLD_CODE(".flashmem.adc_dma.critical_enter")
  std::uint32_t enter() override {
    return interrupts::saveAndDisable();
  }

  THINGDAQ_ADC_DMA_TARGET_COLD_CODE(".flashmem.adc_dma.critical_exit")
  void exit(std::uint32_t token) override { interrupts::restore(token); }
};

TeensyCacheMaintenance g_cache{};
TeensyCriticalSection g_critical{};
PairCaptureRing g_ring{g_adc_dma_buffers, g_adc_dma_overflow_sink,
                       g_cache, g_critical};
TeensyAdcDmaCapture g_facade{};

std::array<std::uint32_t, kConverterCount> g_current_generations{};
std::array<std::uint8_t, kConverterCount> g_current_destinations{
    kInvalidDestination, kInvalidDestination};
std::array<std::uint8_t, kConverterCount> g_next_destinations{
    kInvalidDestination, kInvalidDestination};
std::array<std::uint32_t, board::kAdcDmaPipelineDepth> g_pipeline_generations{};
std::array<std::uint8_t, board::kAdcDmaPipelineDepth> g_pipeline_destinations{
    kInvalidDestination, kInvalidDestination, kInvalidDestination,
    kInvalidDestination, kInvalidDestination, kInvalidDestination};
std::uint32_t g_epoch = 0U;
std::uint16_t g_pairs_per_buffer = static_cast<std::uint16_t>(
    protocol_v1::kAdcPairsPerFrame);
std::uint32_t g_adc_etc_error_flags = 0U;
std::uint32_t g_observed_dma_errors = 0U;
std::uint32_t g_adc_etc_error_interrupts = 0U;
std::uint32_t g_resource_conflicts = 0U;
std::uint32_t g_start_errors = 0U;
std::uint32_t g_stop_errors = 0U;
std::uint32_t g_stale_interrupts = 0U;
bool g_hardware_prepared = false;
bool g_legacy_v2 = false;
bool g_public_v3 = false;
// Read by main while completion/error ISRs can change it. Multi-field
// snapshots additionally hold interrupts::Guard for a coherent record.
volatile bool g_faulted = false;
#if defined(THINGDAQ_EXPERIMENT_ADC_ETC_PROBE)
// Same-image request-source A/B: odd epochs use ADC_ETC trigger 4's ACK-cleared
// request for ADC1; even epochs retain the original ADC2 COCO request.
bool g_adc_etc_request = false;
#else
constexpr bool g_adc_etc_request = input_experiment::kAdcEtcRequest;
#endif

bool adcEtcRequest() { return (g_public_v3 || g_adc_etc_request) && !g_legacy_v2; }
bool g_boundary_request_possible = false;

#if THINGDAQ_EXPERIMENTAL_COMPOSITE_RATES
// At 4 MS/s GPIO the first converter's short COCO request can be missed
// during a scatter/gather reload. Trigger 4 completes half a period later.
// Use its acknowledged request to read ADC1_R0 then ADC2_R0 in one minor
// loop, rewinding the source after the two halfword reads.
constexpr auto kResultStride = IMXRT_ADC2_ADDRESS - IMXRT_ADC1_ADDRESS;
static_assert(kResultStride > 0 &&
              kResultStride <= std::numeric_limits<std::int16_t>::max());
constexpr std::uint32_t kPairTransfer =
    DMA_TCD_NBYTES_SMLOE |
    DMA_TCD_NBYTES_MLOFFYES_MLOFF(static_cast<std::uint32_t>(-2 * kResultStride)) |
    DMA_TCD_NBYTES_MLOFFYES_NBYTES(sizeof(SamplePair));
bool g_paired = false;
bool g_restore_mapping = false;

bool preparePairTransfer() {
  g_paired = g_public_v3 && !g_legacy_v2 &&
      variable_rate::teensySelectedSchedule().profile ==
          protocol_v2::RateProfile::kAdc1mhzGpio4mhz;
  if (!g_paired || (DMA_CR & DMA_CR_EMLM)) return true;
  // EMLM affects the entire controller. Change it only while idle, before
  // GPIO is armed. Ordinary short NBYTES fields have identical encodings.
  if (DMA_ERQ || (DMA_CR & DMA_CR_ACTIVE)) return false;
  DMA_CR |= DMA_CR_EMLM;
  barrier();
  g_restore_mapping = (DMA_CR & DMA_CR_EMLM) != 0U;
  return g_restore_mapping;
}

void releasePairTransfer() {
  if (g_restore_mapping && !DMA_ERQ && !(DMA_CR & DMA_CR_ACTIVE)) {
    DMA_CR &= ~DMA_CR_EMLM;
    barrier();
    g_restore_mapping = false;
  }
  g_paired = false;
}
#else
constexpr bool g_paired = false;
constexpr std::int16_t kResultStride = 0;
constexpr std::uint32_t kPairTransfer = 0U;
constexpr bool preparePairTransfer() { return true; }
void releasePairTransfer() {}
#endif

bool readsPair(std::size_t converter) {
  return g_paired && converter == kPairDispatchConverter;
}

std::uint32_t address32(const volatile void *address) {
  return static_cast<std::uint32_t>(
      reinterpret_cast<std::uintptr_t>(address));
}

constexpr std::uint32_t channelMask(std::size_t converter) {
  return std::uint32_t{1U}
         << board::kAdcConverterConfigurations[converter].edma_channel;
}

volatile std::uint32_t *dmamuxRegister(std::size_t converter) {
  return &DMAMUX_CHCFG0 +
         board::kAdcConverterConfigurations[converter].edma_channel;
}

std::uint32_t dmamuxConfiguration(std::size_t converter) {
  if (g_paired && converter == 0U) return 0U;
  if (converter == 1U && g_legacy_v2)
    return DMAMUX_CHCFG_ENBL | DMAMUX_SOURCE_ADC2;
  if (converter == 1U && adcEtcRequest())
    return DMAMUX_CHCFG_ENBL | DMAMUX_SOURCE_ADC_ETC;

  return DMAMUX_CHCFG_ENBL |
         board::kAdcConverterConfigurations[converter].dmamux_source;
}

IMXRT_DMA_TCD_t &hardwareTcd(std::size_t converter) {
  return IMXRT_DMA_TCD[
      board::kAdcConverterConfigurations[converter].edma_channel];
}

volatile std::uint32_t &adcGc(std::size_t converter) {
  return converter == 0U ? ADC1_GC : ADC2_GC;
}

volatile const void *adcResultAddress(std::size_t converter) {
  return converter == 0U
             ? static_cast<volatile const void *>(&ADC1_R0)
             : static_cast<volatile const void *>(&ADC2_R0);
}

volatile std::uint8_t &priorityRegister(std::size_t converter) {
  return converter == 0U ? DMA_DCHPRI0 : DMA_DCHPRI1;
}

constexpr std::size_t descriptorSlot(std::uint32_t generation) {
  return generation % board::kAdcDmaDescriptorCount;
}

std::int32_t descriptorAddress(std::size_t converter,
                               std::size_t slot) {
  if (converter >= kConverterCount ||
      slot >= board::kAdcDmaDescriptorCount) {
    return 0;
  }
  return static_cast<std::int32_t>(address32(
      &g_adc_dma_descriptors.descriptors[converter][slot]));
}

bool triggersStopped() {
  const IMXRT_PIT_CHANNEL_t &master = IMXRT_PIT_CHANNELS[
      protocol_v1::kAdcTriggerGpioMasterPitChannel];
  const IMXRT_PIT_CHANNEL_t &pair =
      IMXRT_PIT_CHANNELS[protocol_v1::kAdcTriggerPairPitChannel];
  return (ADC_ETC_CTRL & ADC_ETC_CTRL_TRIG_ENABLE(kAdcTriggerEnableMask)) ==
             0U &&
         (master.TCTRL & PIT_TCTRL_TEN) == 0U &&
         (pair.TCTRL & PIT_TCTRL_TEN) == 0U &&
         ((IMXRT_ADC1.GS | IMXRT_ADC2.GS) & ADC_GS_ADACT) == 0U;
}

bool resourcesBusy() {
  if ((ADC_ETC_DMA_CTRL & 0xFFU) != 0U) return true;

  if ((DMA_ERQ & kAdcDmaChannelMask) != 0U ||
      (ADC1_GC & ADC_GC_DMAEN) != 0U ||
      (ADC2_GC & ADC_GC_DMAEN) != 0U) {
    return true;
  }
  for (std::size_t converter = 0U; converter < kConverterCount;
       ++converter) {
    if ((*dmamuxRegister(converter) & DMAMUX_CHCFG_ENBL) != 0U) {
      return true;
    }
  }
  return false;
}

void clearChannelState(std::size_t converter) {
  const std::uint8_t channel =
      board::kAdcConverterConfigurations[converter].edma_channel;
  *dmamuxRegister(converter) = 0U;
  DMA_CERQ = channel;
  DMA_CERR = channel;
  DMA_CEEI = channel;
  DMA_CINT = channel;
  DMA_CDNE = channel;
}

void disableRequests() {
  ADC1_GC &= ~ADC_GC_DMAEN;
  ADC2_GC &= ~ADC_GC_DMAEN;
  ADC_ETC_DMA_CTRL = ADC_ETC_DMA_CTRL_TRIQ_REQ(4U);
  ADC_ETC_CTRL &= ~ADC_ETC_CTRL_DMA_MODE_SEL;

  for (std::size_t converter = 0U; converter < kConverterCount;
       ++converter) {
    DMA_CERQ = board::kAdcConverterConfigurations[converter].edma_channel;
    *dmamuxRegister(converter) = 0U;
  }
  barrier();
}

void configureDescriptor(IMXRT_DMA_TCD_t &descriptor,
                         std::size_t converter,
                         std::uint8_t destination,
                         std::uint32_t next_generation) {
  const bool paired = readsPair(converter);
  const auto first = static_cast<std::uint8_t>(paired ? 0U : converter);
  descriptor.SADDR = adcResultAddress(first);
  descriptor.SOFF = paired ? kResultStride : 0;
  descriptor.ATTR = kTcdAttributes;
  descriptor.NBYTES_MLNO = paired ? kPairTransfer : sizeof(std::uint16_t);
  descriptor.SLAST = 0;
  descriptor.DADDR = g_ring.destinationHalfword(destination, first);
  descriptor.DOFF = destination == kOverflowDestination
                        ? 0
                        : paired ? sizeof(std::uint16_t) : sizeof(SamplePair);
  descriptor.CITER_ELINKNO = static_cast<std::uint16_t>(
      g_pairs_per_buffer);
  descriptor.DLASTSGA =
      descriptorAddress(converter, descriptorSlot(next_generation));
  descriptor.CSR = kTcdControl;
  descriptor.BITER_ELINKNO = static_cast<std::uint16_t>(
      g_pairs_per_buffer);
}

void copyDescriptorToHardware(std::size_t converter,
                              const IMXRT_DMA_TCD_t &source) {
  IMXRT_DMA_TCD_t &destination = hardwareTcd(converter);
  destination.SADDR = source.SADDR;
  destination.SOFF = source.SOFF;
  destination.ATTR = source.ATTR;
  destination.NBYTES_MLNO = source.NBYTES_MLNO;
  destination.SLAST = source.SLAST;
  destination.DADDR = source.DADDR;
  destination.DOFF = source.DOFF;
  destination.CITER_ELINKNO = source.CITER_ELINKNO;
  destination.DLASTSGA = source.DLASTSGA;
  destination.CSR = source.CSR;
  destination.BITER_ELINKNO = source.BITER_ELINKNO;
}

void configureDescriptors() {
  for (std::size_t converter = 0U; converter < kConverterCount;
       ++converter) {
    for (std::size_t slot = 0U;
         slot < board::kAdcDmaDescriptorCount; ++slot) {
      configureDescriptor(
          g_adc_dma_descriptors.descriptors[converter][slot], converter,
          kOverflowDestination, static_cast<std::uint32_t>(slot + 1U));
    }
    for (std::size_t index = 0U; index < kDmaPipelineDepth; ++index) {
      const std::uint32_t generation = g_pipeline_generations[index];
      configureDescriptor(
          g_adc_dma_descriptors
              .descriptors[converter][descriptorSlot(generation)],
          converter, g_pipeline_destinations[index], generation + 1U);
    }
  }
  arm_dcache_flush_delete(&g_adc_dma_descriptors,
                          sizeof(g_adc_dma_descriptors));
  for (std::size_t converter = 0U; converter < kConverterCount;
       ++converter) {
    copyDescriptorToHardware(
        converter,
        g_adc_dma_descriptors
            .descriptors[converter][descriptorSlot(
                g_pipeline_generations[0])]);
  }
}

bool g_aux_input_mode = false;

bool auxiliaryPriorities() {
  if (g_public_v3) return g_aux_input_mode;
#if defined(THINGDAQ_EXPERIMENT_LARGE_ADC_FRAME)
  return g_aux_input_mode;
#else
  return g_pairs_per_buffer == protocol_v2::kInputAdcPairsPerFrame;
#endif
}

void configurePriorities() {
  edma_priority::configureReservedChannels(
      auxiliaryPriorities());
}

bool hardwareDestinationMatches(std::size_t converter,
                                std::uint8_t destination) {
  const std::uint16_t *const begin = g_ring.destinationHalfword(
      destination, static_cast<std::uint8_t>(readsPair(converter) ? 0U : converter));
  if (begin == nullptr) {
    return false;
  }
  const std::uintptr_t current =
      reinterpret_cast<std::uintptr_t>(hardwareTcd(converter).DADDR);
  const std::uintptr_t first = reinterpret_cast<std::uintptr_t>(begin);
  const std::uintptr_t end =
      first + (destination == kOverflowDestination
                   ? sizeof(std::uint16_t)
                   : static_cast<std::size_t>(g_pairs_per_buffer) *
                         sizeof(SamplePair));
  return current >= first && current <= end;
}

std::size_t hardwarePipelineIndex(std::size_t converter) {
  const IMXRT_DMA_TCD_t &tcd = hardwareTcd(converter);
  for (std::size_t index = 0U; index < kDmaPipelineDepth; ++index) {
    const std::uint32_t generation = g_pipeline_generations[index];
    if (hardwareDestinationMatches(
            converter, g_pipeline_destinations[index]) &&
        tcd.DLASTSGA == descriptorAddress(
                             converter,
                             descriptorSlot(generation + 1U))) {
      return index;
    }
  }
  return kInvalidPipelineIndex;
}

void syncPublishedPipelineState() {
  g_current_generations = {g_pipeline_generations[0],
                           g_pipeline_generations[0]};
  g_current_destinations = {g_pipeline_destinations[0],
                            g_pipeline_destinations[0]};
  g_next_destinations = {g_pipeline_destinations[1],
                         g_pipeline_destinations[1]};
}

THINGDAQ_ADC_DMA_TARGET_COLD_CODE(
    ".flashmem.adc_dma.descriptor_flush")
void flushDescriptor(std::size_t converter, std::uint32_t generation) {
  IMXRT_DMA_TCD_t &descriptor =
      g_adc_dma_descriptors
          .descriptors[converter][descriptorSlot(generation)];
  arm_dcache_flush(&descriptor, sizeof(descriptor));
}

THINGDAQ_ADC_DMA_TARGET_COLD_CODE(
    ".flashmem.adc_dma.pipeline_append")
bool appendFutureGeneration() {
  const std::uint32_t latest_generation =
      g_pipeline_generations[kDmaPipelineDepth - 1U];
  const std::uint32_t future_generation = latest_generation + 1U;
  const ReservationResult reserved =
      g_ring.reserveGeneration(g_epoch, future_generation);
  if (!reserved.ok()) {
    return false;
  }

  for (std::size_t converter = 0U; converter < kConverterCount;
       ++converter) {
    IMXRT_DMA_TCD_t &future =
        g_adc_dma_descriptors
            .descriptors[converter][descriptorSlot(future_generation)];
    configureDescriptor(future, converter, reserved.destination,
                        future_generation + 1U);
    flushDescriptor(converter, future_generation);
  }
  barrier();

  for (std::size_t index = 0U; index + 1U < kDmaPipelineDepth;
       ++index) {
    g_pipeline_generations[index] = g_pipeline_generations[index + 1U];
    g_pipeline_destinations[index] =
        g_pipeline_destinations[index + 1U];
  }
  g_pipeline_generations[kDmaPipelineDepth - 1U] = future_generation;
  g_pipeline_destinations[kDmaPipelineDepth - 1U] =
      reserved.destination;
  syncPublishedPipelineState();
  return true;
}

// Standalone STOP uses DREQ before stopping PIT. A last trigger-4 pulse
// can outlive its W1C flag until eDMA acknowledges it (RT1060 RM 67.6.1.2).
// Before arming PIT, accept only one minor transfer into the first slot.
// The first real conversion will overwrite that entire slot.
THINGDAQ_ADC_DMA_TARGET_COLD_CODE(".flashmem.adc_dma.retire_request")
void retireBoundaryRequest() {
  if (!g_boundary_request_possible || !adcEtcRequest()) return;
  g_boundary_request_possible = false;
  constexpr std::size_t converter = kPairDispatchConverter;
  constexpr auto channel = board::kAdcConverterConfigurations[converter].edma_channel;
  constexpr auto mask = channelMask(converter);
  auto &tcd = hardwareTcd(converter);
  if (tcd.CITER_ELINKNO == g_pairs_per_buffer) return;
  DMA_CERQ = channel;
  barrier();
  const auto &first = g_adc_dma_descriptors.descriptors[converter][
      descriptorSlot(g_pipeline_generations[0])];
  if (!triggersStopped() || ((DMA_ERQ | DMA_INT | DMA_ERR) & mask) != 0U ||
      tcd.CSR != kTcdControl || tcd.CITER_ELINKNO + 1U != g_pairs_per_buffer ||
      tcd.DADDR != static_cast<volatile std::uint8_t *>(first.DADDR) + sizeof(SamplePair)) {
    return;  // Leave ERQ clear so the normal admission check fails closed.
  }
  tcd.DADDR = first.DADDR;
  tcd.CITER_ELINKNO = g_pairs_per_buffer;
  barrier();
  DMA_SERQ = channel;
  barrier();
}

bool configuredHardwareValid() {
  if ((ADC_ETC_DMA_CTRL & 0xFFU) !=
      (adcEtcRequest() ? ADC_ETC_DMA_CTRL_TRIQ_ENABLE(4U) : 0U)) return false;

#if THINGDAQ_EXPERIMENTAL_COMPOSITE_RATES
  if (g_paired && !(DMA_CR & DMA_CR_EMLM)) return false;
#endif
  const auto requests = g_paired ? channelMask(kPairDispatchConverter)
                                 : kAdcDmaChannelMask;
  if ((DMA_ERQ & kAdcDmaChannelMask) != requests ||
      (ADC1_GC & ADC_GC_DMAEN) != (g_paired ? 0U : ADC_GC_DMAEN) ||
      (ADC2_GC & ADC_GC_DMAEN) == 0U ||
      (DMA_ERR & kAdcDmaChannelMask) != 0U) {
    return false;
  }
  for (std::size_t converter = 0U; converter < kConverterCount;
       ++converter) {
    const IMXRT_DMA_TCD_t &tcd = hardwareTcd(converter);
    const std::uint8_t expected_priority =
        auxiliaryPriorities()
            ? board::kInputModeEdmaPriorities[converter]
            : board::kAdcEdmaPriorities[converter];
    const bool paired = readsPair(converter);
    if (*dmamuxRegister(converter) != dmamuxConfiguration(converter) ||
        tcd.SADDR != adcResultAddress(paired ? 0U : converter) ||
        tcd.SOFF != (paired ? kResultStride : 0) ||
        tcd.ATTR != kTcdAttributes ||
        tcd.NBYTES_MLNO != (paired ? kPairTransfer : sizeof(std::uint16_t)) ||
        tcd.DOFF != static_cast<std::int16_t>(
            paired ? sizeof(std::uint16_t) : sizeof(SamplePair)) ||
        tcd.CITER_ELINKNO != g_pairs_per_buffer ||
        tcd.BITER_ELINKNO != g_pairs_per_buffer ||
        tcd.CSR != kTcdControl ||
        tcd.DLASTSGA != descriptorAddress(
                             converter,
                             descriptorSlot(
                                 g_pipeline_generations[1])) ||
        (priorityRegister(converter) & 0x0FU) !=
            expected_priority ||
        !hardwareDestinationMatches(converter,
                                    g_current_destinations[converter])) {
      return false;
    }
  }
  return true;
}

bool dmaFaulted();

THINGDAQ_ADC_DMA_TARGET_COLD_CODE(
    ".flashmem.adc_dma.pipeline_complete")
bool processInferredPairCompletion() {
  const std::uint32_t completed_generation = g_pipeline_generations[0];
  const std::uint8_t completed_destination = g_pipeline_destinations[0];
  const std::uint8_t expected_future_destination =
      g_pipeline_destinations[2];
  for (std::size_t converter = 0U; converter < kConverterCount;
       ++converter) {
    if (dmaFaulted()) return false;
    const CompletionResult completed = g_ring.onMajorLoopComplete(
        static_cast<std::uint8_t>(converter), g_epoch,
        completed_generation, completed_destination);
    if (!completed.consumed || !completed.ok() ||
        completed.future_generation != completed_generation + 2U ||
        completed.future_destination != expected_future_destination) {
      if (!completed.consumed) {
        saturatingIncrement(g_stale_interrupts);
      }
      return false;
    }
  }
  return appendFutureGeneration();
}

THINGDAQ_ADC_DMA_TARGET_COLD_CODE(".flashmem.adc_dma.fault_trace")
void recordFaultTrace(std::uint32_t reason, std::uint32_t adc0 = 0U,
                      std::uint32_t adc1 = 0U, std::uint32_t elapsed = 0U,
                      std::uint32_t polls = 0U) {
#if defined(THINGDAQ_EXPERIMENT_GPIO_RLE) || defined(THINGDAQ_ADC_DMA_FAULT_DIAGNOSTIC)
  if (fault_trace::words[0] != 0U) return;
#if defined(THINGDAQ_ADC_DMA_FAULT_DIAGNOSTIC)
  fault_trace::detail[96] = fault_trace::stop_phase;
  fault_trace::detail[97] = g_pairs_per_buffer;
  fault_trace::detail[98] = DMA_ERQ;
  fault_trace::detail[99] = ARM_DWT_CYCCNT;
#endif
  fault_trace::detail[28] = ARM_DWT_CYCCNT;
  // Failure-only register reads: captured before automatic STOP clears TCDs.
  // DMA continues while these are sampled; this is not an atomic bus snapshot.
  std::size_t word = 0U;
  for (std::size_t converter = 0U; converter < kConverterCount; ++converter) {
    const IMXRT_DMA_TCD_t &tcd = hardwareTcd(converter);
    fault_trace::detail[word++] = address32(tcd.DADDR);
    fault_trace::detail[word++] = static_cast<std::uint32_t>(tcd.DLASTSGA);
    fault_trace::detail[word++] = tcd.CITER_ELINKNO;
    fault_trace::detail[word++] = tcd.CSR;
  }
  fault_trace::detail[word++] = g_pipeline_generations[0];
  std::uint32_t destinations = 0U;
  for (std::size_t i = 0U; i < kDmaPipelineDepth; ++i) {
    destinations |= (g_pipeline_destinations[i] & 0xFU) << (i * 4U);
  }
  fault_trace::detail[word++] = destinations;
  fault_trace::detail[word++] = DMA_INT;
  fault_trace::detail[word++] = DMA_ERR;
  for (std::size_t converter = 0U; converter < kConverterCount; ++converter) {
    for (std::size_t i = 0U; i < kDmaPipelineDepth; ++i) {
      const IMXRT_DMA_TCD_t &descriptor = g_adc_dma_descriptors
          .descriptors[converter][descriptorSlot(g_pipeline_generations[i])];
      fault_trace::detail[word++] = address32(descriptor.DADDR);
      fault_trace::detail[word++] = static_cast<std::uint32_t>(descriptor.DLASTSGA);
    }
  }
  fault_trace::detail[29] = DMA_HRS;
  fault_trace::detail[30] = hardwareTcd(0U).NBYTES_MLNO;
  fault_trace::detail[31] = hardwareTcd(0U).BITER_ELINKNO;
  fault_trace::detail[32] = hardwareTcd(1U).NBYTES_MLNO;
  fault_trace::detail[33] = hardwareTcd(1U).BITER_ELINKNO;
  fault_trace::detail[34] = IMXRT_ADC1.GS;
  fault_trace::detail[35] = IMXRT_ADC2.GS;
  fault_trace::words[1] = elapsed;
  fault_trace::words[2] = DMA_ES;
  fault_trace::retainProgress();
  barrier();
  fault_trace::words[0] = reason | ((adc0 & 0xFU) << 8U) |
                          ((adc1 & 0xFU) << 12U) |
                          ((polls & 0xFFFFU) << 16U);
#else
  (void)reason; (void)adc0; (void)adc1; (void)elapsed; (void)polls;
#endif
}

// Serialized at the capture IRQ priority or under interrupts::Guard. ERR
// stays sticky until STOP, but the peer can still fault after the latch.
bool dmaFaulted() {
  if (!g_hardware_prepared) return g_faulted;
  const std::uint32_t errors =
      DMA_ERR & kAdcDmaChannelMask & ~g_observed_dma_errors;
  if (errors == 0U) return g_faulted;
  g_observed_dma_errors |= errors;
  if (!g_faulted) {
    g_faulted = true;
    recordFaultTrace(2U);
  }
  for (std::uint8_t converter = 0U; converter < kConverterCount; ++converter) {
    if ((errors & channelMask(converter)) != 0U) {
      g_ring.recordDmaError(g_epoch, converter);
    }
  }
  return true;
}

THINGDAQ_ADC_DMA_TARGET_COLD_CODE(
    ".flashmem.adc_dma.pipeline_wait")
std::size_t waitForSafePipelineProgress() {
  const std::uint32_t started = ARM_DWT_CYCCNT;
  std::uint32_t polls = 0U;
  std::size_t adc0 = 0U;
  std::size_t adc1 = 0U;
  do {
    ++polls;
#if defined(THINGDAQ_EXPERIMENT_GPIO_RLE)
    const std::uint32_t observation_started = ARM_DWT_CYCCNT;
#endif
#if THINGDAQ_EXPERIMENTAL_COMPOSITE_RATES
    if (g_paired) {
      const auto progress = hardwarePipelineIndex(kPairDispatchConverter);
      if (progress < kDmaPipelineDepth - 1U) return progress;
      adc0 = adc1 = progress;
      continue;
    }
#endif
    adc0 = hardwarePipelineIndex(0U);
#if defined(THINGDAQ_EXPERIMENT_GPIO_RLE)
    const std::uint32_t remaining0 = hardwareTcd(0U).CITER_ELINKNO;
#endif
    adc1 = hardwarePipelineIndex(1U);
#if defined(THINGDAQ_EXPERIMENT_GPIO_RLE)
    const std::uint32_t remaining1 = hardwareTcd(1U).CITER_ELINKNO;
    const std::uint32_t observation_finished = ARM_DWT_CYCCNT;
#endif
    // The channels can advance independently while the CPU observes them.
    // Only the common prefix is complete: never wait for identical *active*
    // descriptors when both channels have already finished a buffer. Retain
    // one descriptor of headroom and reject more than one generation of skew.
    // Zero common progress is an already-accounted wakeup; a later dispatch
    // accounts the deferred pair after both converters finish it.
    if (adc0 < kDmaPipelineDepth - 1U &&
        adc1 < kDmaPipelineDepth - 1U &&
        (adc0 > adc1 ? adc0 - adc1 : adc1 - adc0) <= 1U) {
#if defined(THINGDAQ_EXPERIMENT_GPIO_RLE)
      fault_trace::rememberProgress(
          g_pipeline_generations[0],
          static_cast<std::uint32_t>(adc0 | (adc1 << 4U)),
          observation_finished, DMA_INT,
          remaining0 | (remaining1 << 16U), observation_started);
#endif
      return adc0 < adc1 ? adc0 : adc1;
    }
  } while (ARM_DWT_CYCCNT - started < kDmaAlignmentWaitCycles &&
           polls < kDmaAlignmentWaitCycles);
  recordFaultTrace(1U, static_cast<std::uint32_t>(adc0),
                   static_cast<std::uint32_t>(adc1),
                   ARM_DWT_CYCCNT - started, polls);
  return kInvalidPipelineIndex;
}

THINGDAQ_ADC_DMA_TARGET_COLD_CODE(
    ".flashmem.adc_dma.pipeline_service")
bool servicePendingDmaPair() {
  if (!g_hardware_prepared) {
    saturatingIncrement(g_stale_interrupts);
    return false;
  }
  for (std::size_t attempt = 0U; attempt < kDmaPipelineDepth; ++attempt) {
    if ((DMA_INT & channelMask(kPairDispatchConverter)) == 0U) {
      return !dmaFaulted();
    }

    // ADC1's enabled NVIC line is only a wakeup. Acknowledge both latched
    // bits before inspecting progress so a later ADC0 completion cannot be
    // erased after it has already been attributed to a newer generation.
    DMA_CINT = board::kAdcConverterConfigurations[kPairDispatchConverter]
                   .edma_channel;
    DMA_CINT = board::kAdcConverterConfigurations[0].edma_channel;
    barrier();
    if (dmaFaulted()) return false;
    const std::size_t completed_generations = waitForSafePipelineProgress();
    if (dmaFaulted()) return false;
    if (completed_generations == kInvalidPipelineIndex) {
      recordFaultTrace(2U);
      g_ring.recordDmaError(g_epoch, 0U);
      g_ring.recordDmaError(g_epoch, 1U);
      g_faulted = true;
      return false;
    }
    for (std::size_t completed = 0U;
         completed < completed_generations; ++completed) {
      if (!processInferredPairCompletion()) {
        recordFaultTrace(3U);
        g_faulted = true;
        return false;
      }
    }
  }
  recordFaultTrace(4U);
  g_ring.recordDmaError(g_epoch, 0U);
  g_ring.recordDmaError(g_epoch, 1U);
  g_faulted = true;
  return false;
}

THINGDAQ_ADC_DMA_TARGET_COLD_CODE(".flashmem.adc_dma.pair_isr")
void adcPairDmaIsr() {
  // Six generation-indexed descriptors are prelinked ahead of hardware.
  // DADDR plus DLASTSGA identifies the active generation when as many as four
  // major-loop IRQ events coalesce, so every completed buffer can be advanced
  // exactly once without writing a live TCD.
  (void)servicePendingDmaPair();
  NVIC_CLEAR_PENDING(IRQ_DMA_CH0);
  __asm__ volatile("dsb" : : : "memory");
}

THINGDAQ_ADC_DMA_TARGET_COLD_CODE(".flashmem.adc_dma.error_isr")
void adcEtcErrorIsr() {
  const std::uint32_t pending = ADC_ETC_DONE2_ERR_IRQ & kAdcEtcErrorMask;
  if (pending == 0U) {
    saturatingIncrement(g_stale_interrupts);
    return;
  }
  std::uint8_t converter_mask = 0U;
  for (std::size_t converter = 0U; converter < kConverterCount;
       ++converter) {
    if ((pending & kAdcEtcErrorMasks[converter]) != 0U) {
      converter_mask = static_cast<std::uint8_t>(
          converter_mask | (1U << converter));
    }
  }
  g_adc_etc_error_flags |= pending;
  saturatingIncrement(g_adc_etc_error_interrupts);
  g_ring.recordAdcEtcError(g_epoch, converter_mask, pending);
  ADC_ETC_DONE2_ERR_IRQ = pending;
  __asm__ volatile("dsb" : : : "memory");
}

void disableInterrupts() {
  NVIC_DISABLE_IRQ(IRQ_DMA_CH0);
  NVIC_DISABLE_IRQ(IRQ_DMA_CH1);
  NVIC_DISABLE_IRQ(IRQ_ADC_ETC_ERR);
}

void clearInterruptState() {
  DMA_CINT = board::kAdcConverterConfigurations[0].edma_channel;
  DMA_CINT = board::kAdcConverterConfigurations[1].edma_channel;
  ADC_ETC_DONE2_ERR_IRQ = kAdcEtcErrorMask;
  NVIC_CLEAR_PENDING(IRQ_DMA_CH0);
  NVIC_CLEAR_PENDING(IRQ_DMA_CH1);
  NVIC_CLEAR_PENDING(IRQ_ADC_ETC_ERR);
}

void enableInterrupts() {
  NVIC_SET_PRIORITY(IRQ_DMA_CH0, board::kAdcEdmaIrqPriority);
  NVIC_SET_PRIORITY(IRQ_DMA_CH1, board::kAdcEdmaIrqPriority);
  // All acquisition-state writers use one preemption priority. Main context
  // uses the shared critical section, while equal-priority IRQs serialize the
  // paired completion path and ADC_ETC error attribution.
  NVIC_SET_PRIORITY(IRQ_ADC_ETC_ERR, board::kAdcEdmaIrqPriority);
  clearInterruptState();
  NVIC_DISABLE_IRQ(IRQ_DMA_CH0);
  NVIC_ENABLE_IRQ(IRQ_DMA_CH1);
  NVIC_ENABLE_IRQ(IRQ_ADC_ETC_ERR);
}

std::uint32_t activeMinorPairs(std::size_t converter) {
  if (g_paired) converter = kPairDispatchConverter;
  const IMXRT_DMA_TCD_t &tcd = hardwareTcd(converter);
  const std::uint16_t biter = tcd.BITER_ELINKNO;
  const std::uint16_t citer = tcd.CITER_ELINKNO;
  if (biter != g_pairs_per_buffer || citer > biter) {
    recordFaultTrace(5U, static_cast<std::uint32_t>(converter), biter, citer);
    if (!g_faulted) {
      g_ring.recordDmaError(g_epoch, static_cast<std::uint8_t>(converter));
    }
    return 0U;
  }
  return static_cast<std::uint32_t>(biter - citer);
}

THINGDAQ_ADC_DMA_TARGET_COLD_CODE(
    ".flashmem.adc_dma.target_stop_boundary")
bool waitForCompleteStopBoundary() {
  if (!g_hardware_prepared || g_faulted) {
    return false;
  }
#if defined(THINGDAQ_ADC_DMA_FAULT_DIAGNOSTIC)
  fault_trace::stop_phase = 1U;
  fault_trace::detail[100] = ARM_DWT_CYCCNT;
  fault_trace::detail[101] = fault_trace::words[0];
#endif
  ARM_DEMCR |= ARM_DEMCR_TRCENA;
  ARM_DWT_CTRL |= ARM_DWT_CTRL_CYCCNTENA;
  const std::uint32_t started = ARM_DWT_CYCCNT;
  std::uint32_t polls = 0U;
  bool armed = false;
  while (ARM_DWT_CYCCNT - started < kStopBoundaryTimeoutCycles &&
         polls < kStopBoundaryPollLimit && !armed) {
    ++polls;
    const interrupts::Guard interrupt_guard;
    bool safe_to_arm =
        (DMA_ERQ & kAdcDmaChannelMask) == kAdcDmaChannelMask &&
        g_current_generations[0] == g_current_generations[1] &&
        g_current_destinations[0] == g_current_destinations[1];
    for (std::size_t converter = 0U;
         converter < kConverterCount && safe_to_arm; ++converter) {
      const IMXRT_DMA_TCD_t &tcd = hardwareTcd(converter);
      const std::uint16_t arm_minimum =
          stopBoundaryArmMinimumPairs(g_pairs_per_buffer);
      safe_to_arm =
          tcd.BITER_ELINKNO == g_pairs_per_buffer &&
          tcd.CITER_ELINKNO > arm_minimum &&
          tcd.CITER_ELINKNO <= tcd.BITER_ELINKNO;
    }
    if (safe_to_arm) {
      for (std::size_t converter = 0U; converter < kConverterCount;
           ++converter) {
        IMXRT_DMA_TCD_t &tcd = hardwareTcd(converter);
        // A freshly reloaded TCD can still have DONE set. RT1060 eDMA
        // forces ESG low on a CSR write while DONE is set, turning DLASTSGA
        // into a destination offset. Clear DONE before preserving ESG with
        // the DREQ update; the checked CITER headroom excludes retirement.
        DMA_CDNE = board::kAdcConverterConfigurations[converter].edma_channel;
        barrier();
        tcd.CSR =
            static_cast<std::uint16_t>(tcd.CSR | DMA_TCD_CSR_DREQ);
      }
      barrier();
      armed = true;
#if defined(THINGDAQ_ADC_DMA_FAULT_DIAGNOSTIC)
      fault_trace::stop_phase = 2U;
#endif
    }
  }

  while ((DMA_ERQ & kAdcDmaChannelMask) != 0U &&
         ARM_DWT_CYCCNT - started < kStopBoundaryTimeoutCycles &&
         polls < kStopBoundaryPollLimit) {
    ++polls;
  }
  const bool completed = armed &&
      (DMA_ERQ & kAdcDmaChannelMask) == 0U;
#if defined(THINGDAQ_ADC_DMA_FAULT_DIAGNOSTIC)
  fault_trace::stop_phase = 3U;
  fault_trace::detail[102] = ARM_DWT_CYCCNT;
  fault_trace::detail[103] = completed;
#endif
  if (!completed) {
    saturatingIncrement(g_stop_errors);
  }
  return completed;
}

THINGDAQ_ADC_DMA_TARGET_COLD_CODE(".flashmem.adc_dma.target_inspect")
StartStatus inspectHardwareStart(std::uint32_t epoch,
                                 std::uint32_t pairs_per_buffer) {
  if (epoch == 0U) {
    return StartStatus::kInvalidEpoch;
  }
  if (pairs_per_buffer == 0U ||
      pairs_per_buffer > protocol_v1::kAdcPairsPerFrame) {
    return StartStatus::kHardwareError;
  }
  if (g_hardware_prepared) {
    return StartStatus::kAlreadyRunning;
  }
  if (!triggersStopped() || resourcesBusy() ||
      !g_pair_vector.available() || !g_error_vector.available()) {
    return StartStatus::kResourceBusy;
  }
  return g_ring.snapshot().quiescent ? StartStatus::kOk
                                     : StartStatus::kNotQuiescent;
}

THINGDAQ_ADC_DMA_TARGET_COLD_CODE(".flashmem.adc_dma.target_prepare")
StartStatus prepareHardware(std::uint32_t epoch,
                            std::uint32_t pairs_per_buffer) {
  const StartStatus readiness = inspectHardwareStart(
      epoch, pairs_per_buffer);
  if (readiness != StartStatus::kOk) {
    if (readiness == StartStatus::kResourceBusy) {
      saturatingIncrement(g_resource_conflicts);
    } else {
      saturatingIncrement(g_start_errors);
    }
    return readiness;
  }

  if (!g_pair_vector.claim(adcPairDmaIsr) ||
      !g_error_vector.claim(adcEtcErrorIsr)) {
    g_pair_vector.release();
    g_error_vector.release();
    saturatingIncrement(g_resource_conflicts);
    return StartStatus::kResourceBusy;
  }
  CCM_CCGR5 |= gpio_dma_route::kDmaGateMask;
  g_pairs_per_buffer = static_cast<std::uint16_t>(pairs_per_buffer);
  const PrimeResult prime = g_ring.prime(epoch, 0U, 0U,
                                         pairs_per_buffer);
  if (!prime.ok()) {
    g_pair_vector.release();
    g_error_vector.release();
    saturatingIncrement(g_start_errors);
    return prime.status == OperationStatus::kInvalidEpoch
               ? StartStatus::kInvalidEpoch
               : StartStatus::kNotQuiescent;
  }
  g_pipeline_generations[0] = prime.active_generation;
  g_pipeline_generations[1] = prime.queued_generation;
  g_pipeline_destinations[0] = prime.active_destination;
  g_pipeline_destinations[1] = prime.queued_destination;
  bool pipeline_reserved = true;
  for (std::size_t index = 2U; index < kDmaPipelineDepth; ++index) {
    const ReservationResult reserved = g_ring.reserveGeneration(
        epoch, prime.active_generation + static_cast<std::uint32_t>(index));
    if (!reserved.ok()) {
      pipeline_reserved = false;
      break;
    }
    g_pipeline_generations[index] = reserved.generation;
    g_pipeline_destinations[index] = reserved.destination;
  }
  if (!pipeline_reserved || !preparePairTransfer()) {
    releasePairTransfer();
    g_pair_vector.release();
    g_error_vector.release();
    const std::array<ChannelStopState, kConverterCount> stopped{{
        {prime.active_generation, 0U, prime.active_destination},
        {prime.active_generation, 0U, prime.active_destination},
    }};
    (void)g_ring.stop(stopped);
    (void)g_ring.serviceDiscarded();
    if (pipeline_reserved) {
      saturatingIncrement(g_resource_conflicts);
      return StartStatus::kResourceBusy;
    }
    saturatingIncrement(g_start_errors);
    return StartStatus::kNotQuiescent;
  }

  syncPublishedPipelineState();

  disableInterrupts();
  for (std::size_t converter = 0U; converter < kConverterCount;
       ++converter) {
    clearChannelState(converter);
  }
#if defined(THINGDAQ_EXPERIMENT_ADC_ETC_PROBE)
  g_adc_etc_request = (epoch & 1U) != 0U;
#endif
  configureDescriptors();
  edma_priority::selectCaptureEpoch(epoch);
  configurePriorities();

  g_epoch = epoch;
  g_observed_dma_errors = 0U;
  g_adc_etc_error_flags = 0U;
  g_adc_etc_error_interrupts = 0U;
  g_stale_interrupts = 0U;
  fault_trace::reset();
  g_faulted = false;
  g_hardware_prepared = true;
  ARM_DEMCR |= ARM_DEMCR_TRCENA;
  ARM_DWT_CTRL |= ARM_DWT_CTRL_CYCCNTENA;
  enableInterrupts();

  if (!g_paired) ADC1_GC |= ADC_GC_DMAEN;
  ADC2_GC |= ADC_GC_DMAEN;
  // Clear stale trigger-4 requests before enabling its aggregate DMA source.
  // ADC2's result register and TCD remain identical in both probe conditions.
  ADC_ETC_DMA_CTRL = ADC_ETC_DMA_CTRL_TRIQ_REQ(4U) |
      (adcEtcRequest() ? ADC_ETC_DMA_CTRL_TRIQ_ENABLE(4U) : 0U);

  for (std::size_t converter = 0U; converter < kConverterCount;
       ++converter) {
    *dmamuxRegister(converter) = dmamuxConfiguration(converter);
    if (g_paired && converter == 0U) continue;
    DMA_SERQ = board::kAdcConverterConfigurations[converter].edma_channel;
  }
  barrier();

  retireBoundaryRequest();
  if (!configuredHardwareValid()) {
    disableRequests();
    releasePairTransfer();
    disableInterrupts();
    clearInterruptState();
    g_pair_vector.release();
    g_error_vector.release();
    std::array<ChannelStopState, kConverterCount> stopped{};
    for (std::size_t converter = 0U; converter < kConverterCount;
         ++converter) {
      stopped[converter].generation = g_current_generations[converter];
      stopped[converter].destination =
          g_current_destinations[converter];
    }
    g_hardware_prepared = false;
    (void)g_ring.stop(stopped);
    g_epoch = 0U;
    g_faulted = true;
    saturatingIncrement(g_start_errors);
    return StartStatus::kHardwareError;
  }

  g_resource_conflicts = 0U;
  g_start_errors = 0U;
  g_stop_errors = 0U;
  return StartStatus::kOk;
}

THINGDAQ_ADC_DMA_TARGET_COLD_CODE(".flashmem.adc_dma.target_stop")
StopReport stopHardwareAfterTriggers() {
  StopReport report{};
  if (!g_hardware_prepared) {
    return report;
  }
  if (!triggersStopped()) {
    saturatingIncrement(g_stop_errors);
    report.status = OperationStatus::kInvalidStopProgress;
    return report;
  }

#if defined(THINGDAQ_ADC_DMA_FAULT_DIAGNOSTIC)
  fault_trace::stop_phase = 4U;
  fault_trace::detail[104] = ARM_DWT_CYCCNT;
#endif
#if defined(THINGDAQ_EXPERIMENT_GPIO_RLE)
  const std::uint32_t adc1_mux = *dmamuxRegister(1U);
  const std::uint32_t etc_dma = ADC_ETC_DMA_CTRL;
  const std::uint32_t etc_control = ADC_ETC_CTRL;
#endif
  disableRequests();
  disableInterrupts();
  interrupts::Guard interrupt_guard;
  (void)servicePendingDmaPair();
#if defined(THINGDAQ_EXPERIMENT_GPIO_RLE)
  fault_trace::retainStoppedProgress(
      static_cast<std::uint32_t>(DMA_DCHPRI0) |
      (static_cast<std::uint32_t>(DMA_DCHPRI1) << 8U) |
      (static_cast<std::uint32_t>(DMA_DCHPRI2) << 16U) |
      (static_cast<std::uint32_t>(DMA_DCHPRI3) << 24U),
      adc1_mux, etc_dma, etc_control);
#endif

  std::array<ChannelStopState, kConverterCount> stopped{};
  for (std::size_t converter = 0U; converter < kConverterCount;
       ++converter) {
    stopped[converter].generation = g_current_generations[converter];
    stopped[converter].destination = g_current_destinations[converter];
#if defined(THINGDAQ_ADC_DMA_FAULT_DIAGNOSTIC)
    fault_trace::stop_phase = 5U;
#endif
    stopped[converter].minor_pairs = activeMinorPairs(converter);
    // Sample again before each owned CERR, including between channels.
    (void)dmaFaulted();
    clearChannelState(converter);
  }
#if defined(THINGDAQ_ADC_DMA_FAULT_DIAGNOSTIC)
  fault_trace::stopped_progress = true;
#endif
  clearInterruptState();
  g_pair_vector.release();
  g_error_vector.release();
  releasePairTransfer();
  g_hardware_prepared = false;
  interrupt_guard.release();

  report = g_ring.stop(stopped);
  (void)g_ring.serviceDiscarded();
  if (!report.ok()) {
    saturatingIncrement(g_stop_errors);
  }
  g_epoch = 0U;
  g_current_destinations = {kInvalidDestination, kInvalidDestination};
  g_next_destinations = {kInvalidDestination, kInvalidDestination};
  g_pipeline_destinations.fill(kInvalidDestination);
  return report;
}

THINGDAQ_ADC_DMA_TARGET_COLD_CODE(".flashmem.adc_dma.target_snapshot")
HardwareSnapshot hardwareSnapshot() {
  HardwareSnapshot value{};
  const interrupts::Guard interrupt_guard;
  value.ring = g_ring.snapshot();
  for (std::size_t converter = 0U; converter < kConverterCount;
       ++converter) {
    HardwareChannelSnapshot &channel = value.channels[converter];
    const IMXRT_DMA_TCD_t &tcd = hardwareTcd(converter);
    channel.dmamux_chcfg = *dmamuxRegister(converter);
    channel.tcd_saddr = address32(tcd.SADDR);
    channel.tcd_daddr = address32(tcd.DADDR);
    channel.tcd_nbytes = tcd.NBYTES_MLNO;
    channel.tcd_dlastsga = tcd.DLASTSGA;
    channel.tcd_doff = tcd.DOFF;
    channel.tcd_attr = tcd.ATTR;
    channel.tcd_citer = tcd.CITER_ELINKNO;
    channel.tcd_biter = tcd.BITER_ELINKNO;
    channel.tcd_csr = tcd.CSR;
    channel.priority =
        static_cast<std::uint8_t>(priorityRegister(converter) & 0x0FU);
    channel.current_destination = g_current_destinations[converter];
    channel.next_destination = g_next_destinations[converter];
    channel.current_generation = g_current_generations[converter];
    value.adc_gc[converter] = adcGc(converter);
  }
  value.dma_erq = DMA_ERQ;
  value.dma_int = DMA_INT;
  value.dma_err = DMA_ERR;
  value.dma_hrs = DMA_HRS;
  value.adc_etc_done2_err_irq = ADC_ETC_DONE2_ERR_IRQ;
  value.adc_etc_error_flags = g_adc_etc_error_flags;
  value.adc_etc_error_interrupts = g_adc_etc_error_interrupts;
  value.resource_conflicts = g_resource_conflicts;
  value.start_errors = g_start_errors;
  value.stop_errors = g_stop_errors;
  value.stale_interrupts = g_stale_interrupts;
  value.hardware_prepared = g_hardware_prepared;
  value.faulted = g_faulted;
  return value;
}

}  // namespace

void TeensyAdcDmaCapture::setPublicV3Mode(bool enabled) {
  if (!g_hardware_prepared) g_public_v3 = enabled;
}

void TeensyAdcDmaCapture::setLegacyV2Mode(bool enabled) {
  if (!g_hardware_prepared) g_legacy_v2 = enabled;
}

void TeensyAdcDmaCapture::setAuxInputMode(bool enabled) {
  if (!g_hardware_prepared) g_aux_input_mode = enabled;
}

StartStatus TeensyAdcDmaCapture::inspectStart(std::uint32_t epoch) {
  return inspectHardwareStart(
      epoch, static_cast<std::uint32_t>(protocol_v1::kAdcPairsPerFrame));
}

StartStatus TeensyAdcDmaCapture::inspectStart(
    std::uint32_t epoch, std::uint32_t pairs_per_buffer) {
  return inspectHardwareStart(epoch, pairs_per_buffer);
}

StartStatus TeensyAdcDmaCapture::prepare(std::uint32_t epoch) {
  return prepareHardware(
      epoch, static_cast<std::uint32_t>(protocol_v1::kAdcPairsPerFrame));
}

StartStatus TeensyAdcDmaCapture::prepare(
    std::uint32_t epoch, std::uint32_t pairs_per_buffer) {
  return prepareHardware(epoch, pairs_per_buffer);
}

bool TeensyAdcDmaCapture::stopAtBoundaryBeforeTriggers() {
  {
    const interrupts::Guard interrupt_guard;
    if (dmaFaulted()) return false;
  }
  const bool complete = waitForCompleteStopBoundary();
  if (complete && adcEtcRequest()) g_boundary_request_possible = true;
  return complete;
}

StopReport TeensyAdcDmaCapture::stopAfterTriggers() {
  return stopHardwareAfterTriggers();
}

std::size_t TeensyAdcDmaCapture::serviceOwnership() {
  {
    const interrupts::Guard interrupt_guard;
    (void)dmaFaulted();
  }
  return g_ring.serviceDiscarded();
}

AcquireResult TeensyAdcDmaCapture::acquireReady() {
  return g_ring.acquireReady();
}

OperationStatus TeensyAdcDmaCapture::release(
    const BufferHandle &handle) {
  return g_ring.release(handle);
}

Snapshot TeensyAdcDmaCapture::rawSnapshot() {
  const interrupts::Guard interrupt_guard;
  (void)dmaFaulted();
  Snapshot value = g_ring.snapshot();
  value.resource_conflicts = g_resource_conflicts;
  value.start_errors = g_start_errors;
  value.stop_errors = g_stop_errors;
  value.stale_interrupts = g_stale_interrupts;
  value.hardware_prepared = g_hardware_prepared;
  value.faulted = g_faulted;
  return value;
}

HardwareSnapshot TeensyAdcDmaCapture::snapshot() {
  return hardwareSnapshot();
}

THINGDAQ_ADC_DMA_TARGET_COLD_CODE(".flashmem.adc_dma.facade")
TeensyAdcDmaCapture &teensyAdcDmaCapture() { return g_facade; }

static_assert(sizeof(IMXRT_DMA_TCD_t) == board::kEdmaTcdBytes);
static_assert(alignof(DescriptorBank) == board::kCacheLineBytes);
static_assert(sizeof(DescriptorBank) == board::kAdcDmaDescriptorBytes);
static_assert(sizeof(g_adc_dma_buffers) == board::kAdcDmaRingBytes);
static_assert(sizeof(g_adc_dma_overflow_sink) ==
              board::kAdcDmaOverflowSinkBytes);
static_assert(protocol_v1::kAdcPairsPerFrame <=
              std::numeric_limits<std::int16_t>::max());
static_assert(kStopBoundaryTimeoutCycles == input_experiment::scaleDwt(6000000U));
static_assert(kStopBoundaryPollLimit == 2000000U);
static_assert(stopBoundaryArmMinimumPairs(
                  static_cast<std::uint16_t>(
                      protocol_v1::kAdcPairsPerFrame)) == 759U);
static_assert(stopBoundaryArmMinimumPairs(
                  static_cast<std::uint16_t>(
                      protocol_v2::kInputAdcPairsPerFrame)) == 379U);
static_assert(board::kAdcConverterConfigurations[0].edma_channel == 0U);
static_assert(board::kAdcConverterConfigurations[1].edma_channel == 1U);
static_assert(board::kAdcConverterConfigurations[0].dmamux_source ==
              DMAMUX_SOURCE_ADC1);
static_assert(board::kAdcConverterConfigurations[1].dmamux_source ==
              (input_experiment::kAdcEtcRequest ? DMAMUX_SOURCE_ADC_ETC
                                               : DMAMUX_SOURCE_ADC2));
static_assert(board::kAdcEdmaPriorities[0] == 2U);
static_assert(board::kAdcEdmaPriorities[1] == 1U);
static_assert(kPairDispatchConverter == 1U);
static_assert(kDmaPipelineDepth ==
              (input_experiment::kReleaseFixed1MHz ? 4U : 6U));
static_assert(kDmaAlignmentWaitCycles == input_experiment::scaleDwt(6000U));

}  // namespace thingdaq::adc_capture

#undef THINGDAQ_ADC_DMA_TARGET_COLD_CODE

#endif
