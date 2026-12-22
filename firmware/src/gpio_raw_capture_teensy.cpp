#include "input_experiment_profile.h"

#include "gpio_raw_capture_teensy.h"

#if defined(ARDUINO_TEENSY40) && defined(__IMXRT1062__)

#include <array>
#include <cstddef>
#include <cstdint>
#include <limits>
#include <new>

#include <core_pins.h>
#include <imxrt.h>

#include "board_config.h"
#include "carrier_teensy.h"
#if THINGDAQ_FLEXIO4
#include "flexio4_teensy.h"
#endif
#include "gpio_dma_route_teensy.h"
#include "interrupt_guard_teensy.h"
#include "interrupt_vectors_teensy.h"
#include "gpio_dual_bank_capture.h"
#include "gpio_raw_storage_teensy.h"
#include "variable_rate_scheduler.h"
#include "stream_layout.h"

#define THINGDAQ_GPIO_RAW_TARGET_COLD_CODE(section_name) \
  __attribute__((section(section_name), noinline, noipa, used))

namespace thingdaq::gpio_capture {

struct alignas(board::kCacheLineBytes) DescriptorBank {
  std::array<IMXRT_DMA_TCD_t, board::kGpioRawDmaDescriptorCount>
      descriptors{};
};

SharedRawBufferStorage g_gpio_raw_dma_buffers
    __attribute__((section(".dmabuffers"), used));
RawOverflowSink g_gpio_raw_dma_overflow_sink
    __attribute__((section(".dmabuffers"), used));
DescriptorBank g_gpio_raw_dma_descriptors
    __attribute__((section(".dmabuffers"), used));

namespace {

THINGDAQ_GPIO_RAW_TARGET_COLD_CODE(".flashmem.gpio_raw.allocations")
void *retainDmaAllocations() {
  __asm__ volatile(""
                   :
                   : "r"(&g_gpio_raw_dma_buffers),
                     "r"(&g_gpio_raw_dma_overflow_sink),
                     "r"(&g_gpio_raw_dma_descriptors)
                   : "memory");
  return &g_gpio_raw_dma_buffers;
}

void *volatile g_dma_allocation_link_anchor = retainDmaAllocations();

constexpr std::uint16_t kTcdAttributes =
    DMA_TCD_ATTR_SSIZE(2U) | DMA_TCD_ATTR_DSIZE(2U);
constexpr std::uint16_t kTcdControl =
    DMA_TCD_CSR_ESG | DMA_TCD_CSR_INTMAJOR;
constexpr std::uint32_t kProductionPitLoad =
    protocol_v1::kGpioClockPitHz /
        protocol_v1::kGpioClockProductionRateHz -
    1U;
constexpr std::uint32_t kStopBoundaryTimeoutCycles =
    input_experiment::kCpuHz / 100U;

class TeensyCacheMaintenance final : public CacheMaintenance {
 public:
  THINGDAQ_GPIO_RAW_TARGET_COLD_CODE(".flashmem.gpio_raw.cache_discard")
  void discardBeforeDmaWrite(void *address, std::size_t bytes) override {
    arm_dcache_delete(address, static_cast<std::uint32_t>(bytes));
  }

  THINGDAQ_GPIO_RAW_TARGET_COLD_CODE(".flashmem.gpio_raw.cache_invalidate")
  void invalidateBeforeCpuRead(void *address, std::size_t bytes) override {
    arm_dcache_delete(address, static_cast<std::uint32_t>(bytes));
  }
};

class TeensyCriticalSection final : public CriticalSection {
 public:
  THINGDAQ_GPIO_RAW_TARGET_COLD_CODE(".flashmem.gpio_raw.critical_enter")
  std::uint32_t enter() override {
    return interrupts::saveAndDisable();
  }

  THINGDAQ_GPIO_RAW_TARGET_COLD_CODE(".flashmem.gpio_raw.critical_exit")
  void exit(std::uint32_t token) override {
    interrupts::restore(token);
  }
};

TeensyCacheMaintenance g_cache{};
TeensyCriticalSection g_critical{};
RawCaptureRing g_ring{g_gpio_raw_dma_buffers.legacy,
                      g_gpio_raw_dma_overflow_sink,
                      g_cache, g_critical};
TeensyRawCapture g_facade{};
interrupts::VectorLease g_dma_vector{IRQ_DMA_CH2};
RawStorageOwner g_raw_storage_owner = RawStorageOwner::kNone;
RawStorageOwner g_raw_storage_layout = RawStorageOwner::kLegacy;
volatile bool g_hardware_running = false;
volatile bool g_rollback = false;
bool g_hardware_prepared = false;
// Read by main while completion/error ISRs can change it. Multi-field
// snapshots additionally hold interrupts::Guard for a coherent record.
volatile bool g_faulted = false;
std::uint32_t g_resource_conflicts = 0U;
std::uint32_t g_start_errors = 0U;
std::uint32_t g_stop_errors = 0U;
std::uint32_t g_stale_dma_completions = 0U;
std::uint32_t g_pit_load = kProductionPitLoad;

void saturatingIncrement(std::uint32_t &value) {
  if (value != std::numeric_limits<std::uint32_t>::max()) {
    ++value;
  }
}

std::uint32_t address32(const volatile void *address) {
  return static_cast<std::uint32_t>(
      reinterpret_cast<std::uintptr_t>(address));
}

std::int32_t descriptorAddress(std::uint8_t destination) {
  if (destination > kOverflowDestination) {
    return 0;
  }
  return static_cast<std::int32_t>(address32(
      &g_gpio_raw_dma_descriptors.descriptors[destination]));
}

bool g_packed = false;
#if THINGDAQ_FLEXIO4
flexio4::Route g_route{};
bool g_flexio = false;
std::uint32_t g_shifter_overflows = 0, g_descriptor_errors = 0;
#else
constexpr bool g_flexio = false;
#endif

std::uint16_t transfersPerBlock() {
#if THINGDAQ_FLEXIO4
  if (g_flexio) return flexio4::kWords;
#endif
  return g_ring.samplesPerBlock();
}

std::uint32_t inputMask() {
  return g_packed ? board::kGpio4Mask : board::kGpio2PsrCaptureMask;
}

void forceSafeInputs() {
  if (g_flexio) return;  // Already input-only. Restore the lease after DMA retires.
  carrier::disableInputs();
#if THINGDAQ_GPIO4_PACKED
  if (g_packed) {
    GPIO7_GDIR &= ~board::kGpio4Mask;
    GPIO2_GDIR &= ~board::kGpio4Mask;
    // ALT5 with SION set, confined to the four GPIO2 inputs.
    constexpr std::uint32_t mux = 5U | 0x10U;
    CORE_PIN10_CONFIG = mux;
    CORE_PIN11_CONFIG = mux;
    CORE_PIN12_CONFIG = mux;
    CORE_PIN13_CONFIG = mux;
    selectStandardGpioInputs(IOMUXC_GPR_GPR27, GPIO2_GDIR, true);
  } else
#endif
  {
    selectStandardGpioInputs(IOMUXC_GPR_GPR27, GPIO2_GDIR);
  }
  gpio_dma_route::barrier();
}

bool resourcesBusy() {
#if THINGDAQ_FLEXIO4
  if (g_flexio && g_hardware_prepared)
    return gpio_dma_route::edmaRequestBusy() || flexio4::port().SHIFTSDEN ||
           (flexio4::port().CTRL & 1U);
#endif
  const IMXRT_PIT_CHANNEL_t &pit =
      IMXRT_PIT_CHANNELS[board::kGpioPitChannel];
  return pit.TCTRL != 0U || gpio_dma_route::edmaRequestBusy() ||
         gpio_dma_route::selectedOutputBusy();
}

void configureDescriptor(IMXRT_DMA_TCD_t &descriptor,
                         std::uint8_t destination) {
#if THINGDAQ_FLEXIO4
  descriptor.SADDR = g_flexio ? flexio4::source() : &GPIO2_PSR;
#else
  descriptor.SADDR = &GPIO2_PSR;
#endif
  descriptor.SOFF = 0;
  descriptor.ATTR = kTcdAttributes;
  descriptor.NBYTES_MLNO = sizeof(std::uint32_t);
  descriptor.SLAST = 0;
  descriptor.DADDR = g_ring.destinationWords(destination);
  descriptor.DOFF =
      destination == kOverflowDestination
          ? 0
          : static_cast<std::int16_t>(sizeof(std::uint32_t));
  descriptor.CITER_ELINKNO = transfersPerBlock();
  descriptor.DLASTSGA = 0;
  descriptor.CSR = kTcdControl;
  descriptor.BITER_ELINKNO = transfersPerBlock();
}

void copyDescriptorToHardware(const IMXRT_DMA_TCD_t &source,
                              std::int32_t next_descriptor) {
  IMXRT_DMA_TCD_t &destination = gpio_dma_route::edmaTcd();
  destination.SADDR = source.SADDR;
  destination.SOFF = source.SOFF;
  destination.ATTR = source.ATTR;
  destination.NBYTES_MLNO = source.NBYTES_MLNO;
  destination.SLAST = source.SLAST;
  destination.DADDR = source.DADDR;
  destination.DOFF = source.DOFF;
  destination.CITER_ELINKNO = source.CITER_ELINKNO;
  destination.DLASTSGA = next_descriptor;
  destination.CSR = source.CSR;
  destination.BITER_ELINKNO = source.BITER_ELINKNO;
}

#if THINGDAQ_GPIO4_PACKED
THINGDAQ_GPIO_RAW_TARGET_COLD_CODE(".flashmem.gpio_raw.configure_descriptors")
#endif
void configureDescriptors(const PrimeResult &prime) {
  std::int32_t fallback = descriptorAddress(kOverflowDestination);
#if THINGDAQ_EXPERIMENTAL_COMPOSITE_RATES
  if (g_ring.samplesPerBlock() == stream_layout::kV3Gpio8Samples)
    fallback = prepareDeadlineStopDescriptor();
#endif
  for (std::uint8_t destination = 0U;
       destination <= kOverflowDestination; ++destination) {
    configureDescriptor(
        g_gpio_raw_dma_descriptors.descriptors[destination],
        destination);
    g_gpio_raw_dma_descriptors.descriptors[destination].DLASTSGA = fallback;
  }
  copyDescriptorToHardware(
      g_gpio_raw_dma_descriptors
          .descriptors[prime.active_destination],
      descriptorAddress(prime.queued_destination));
  arm_dcache_flush_delete(&g_gpio_raw_dma_descriptors,
                          sizeof(g_gpio_raw_dma_descriptors));
}

bool hardwareDestinationMatches(std::uint8_t destination) {
  const std::uint32_t *const begin = g_ring.destinationWords(destination);
  if (begin == nullptr) {
    return false;
  }
  const std::uintptr_t current =
      reinterpret_cast<std::uintptr_t>(gpio_dma_route::edmaTcd().DADDR);
  const std::uintptr_t first = reinterpret_cast<std::uintptr_t>(begin);
  return containsDmaDestination(first, current, transfersPerBlock(),
                                destination == kOverflowDestination);
}

void disableDmaAndRoute() {
#if THINGDAQ_FLEXIO4
  if (g_flexio) return g_route.stopRequests();
#endif
  gpio_dma_route::disableEdmaRequest();
  gpio_dma_route::disableXbarRequest();
  gpio_dma_route::barrier();
}

void disableHardware() {
  if (!g_flexio) IMXRT_PIT_CHANNELS[board::kGpioPitChannel].TCTRL = 0U;
  disableDmaAndRoute();
}

#if THINGDAQ_CARRIER_REV_C
THINGDAQ_GPIO_RAW_TARGET_COLD_CODE(".flashmem.gpio_raw.fault")
#endif
void latchCaptureFault() {
  if (!g_hardware_running) return;
  g_faulted = true;
#if THINGDAQ_FLEXIO4
  // A completion can still latch INT while the last bus write retires.
  // Block re-entry until foreground teardown acknowledges our channel.
  if (g_flexio) NVIC_DISABLE_IRQ(IRQ_DMA_CH2);
#endif
  g_hardware_running = false;
  g_ring.recordHardwareError();
  // The scheduler owns PIT0 in combined mode. Stop only our requests here.
  disableDmaAndRoute();
  forceSafeInputs();
}

// Foreground callers hold interrupts::Guard through observation and latch.
void pollDmaError() {
#if THINGDAQ_FLEXIO4
  if (g_hardware_running && g_flexio) {
    const auto errors = flexio4::port().SHIFTERR & flexio4::Plan::flags;
    if (errors & flexio4::Plan::shiftsden) saturatingIncrement(g_shifter_overflows);
    if (errors) latchCaptureFault();
  }
#endif
  if (g_hardware_running && (DMA_ERR & gpio_dma_route::kEdmaChannelMask) != 0U) {
    latchCaptureFault();
  }
}

#if THINGDAQ_FLEXIO4
void descriptorFault() {
  saturatingIncrement(g_descriptor_errors);
  latchCaptureFault();
}

// The prebuilt one-transfer DREQ fallback catches missed ESG updates.
// Never relink that descriptor or publish a block from an ambiguous epoch.
bool flexioDescriptorValid(std::uint8_t destination) {
  const auto &t = gpio_dma_route::edmaTcd();
  return destination < kOverflowDestination && t.SADDR == flexio4::source() &&
         t.BITER_ELINKNO == flexio4::kWords &&
         (t.CSR & (DMA_TCD_CSR_ESG | DMA_TCD_CSR_DREQ)) == DMA_TCD_CSR_ESG &&
         !(address32(t.DADDR) & 3U) && hardwareDestinationMatches(destination);
}
#endif

void dmaMajorLoopIsr() {
#if THINGDAQ_FLEXIO4
  if (g_flexio && (!g_hardware_running || !(DMA_INT & flexio4::kMask))) {
    // A pending vector alone is not a new completion. Never acknowledge
    // another owner's channel after releasing our lease.
    saturatingIncrement(g_stale_dma_completions);
    return;
  }
#endif
  DMA_CINT = board::kGpioEdmaChannel;
  if (!g_hardware_running) {
    saturatingIncrement(g_stale_dma_completions);
    return;
  }
  pollDmaError();
  if (g_faulted || g_rollback) return;
  if (!carrier::inputsEnabled()) {
    latchCaptureFault();
    return;
  }

#if THINGDAQ_FLEXIO4
  if (g_flexio) {
    if (!flexioDescriptorValid(g_ring.queuedDestination())) return descriptorFault();
  } else
#endif
  if (!hardwareDestinationMatches(g_ring.queuedDestination())) {
    latchCaptureFault();
    return;
  }
  const MajorLoopResult completed = g_ring.onMajorLoopComplete();
  if (!completed.ok()) {
    latchCaptureFault();
    return;
  }
#if THINGDAQ_FLEXIO4
  if (g_flexio && (completed.queued_destination == kOverflowDestination ||
                   !flexioDescriptorValid(completed.active_destination) ||
                   (DMA_INT & flexio4::kMask))) return descriptorFault();
#endif
  const std::int32_t next =
      descriptorAddress(completed.queued_destination);
  if (next == 0) {
    latchCaptureFault();
    return;
  }
  gpio_dma_route::edmaTcd().DLASTSGA = next;
  gpio_dma_route::barrier();
#if THINGDAQ_FLEXIO4
  if (g_flexio && !flexioDescriptorValid(completed.active_destination))
    descriptorFault();
#endif
}

std::uint32_t activeSamples() {
  const IMXRT_DMA_TCD_t &tcd = gpio_dma_route::edmaTcd();
  const std::uint16_t biter = tcd.BITER_ELINKNO;
  const std::uint16_t citer = tcd.CITER_ELINKNO;
  if (biter != transfersPerBlock() || citer > biter) {
    if (!g_faulted) g_ring.recordHardwareError();
    return 0U;
  }
  const auto transfers = static_cast<std::uint32_t>(biter - citer);
#if THINGDAQ_FLEXIO4
  if (g_flexio) return transfers * flexio4::Plan::shifts;
#endif
  return transfers;
}

bool waitForCompleteStopBoundary() {
  if (!g_hardware_running || g_faulted) {
    return false;
  }
  ARM_DEMCR |= ARM_DEMCR_TRCENA;
  ARM_DWT_CTRL |= ARM_DWT_CTRL_CYCCNTENA;
  IMXRT_DMA_TCD_t &tcd = gpio_dma_route::edmaTcd();
  const std::uint16_t samples = g_ring.samplesPerBlock();
  const std::uint32_t period = g_pit_load + 1U;
  const std::uint32_t block_ticks = samples * period;
  constexpr std::uint32_t pit_hz = variable_rate::kContractClocks.pit_hz;
  // Like ADC, reserve three quarters of a block (3,024 periods at 8 MS/s).
  // Cap the reserve at 1 ms so even a 500 kS/s block (8.096 ms) can
  // finish within the 10 ms deadline after deferring a late arm.
  const std::uint32_t reserve = block_ticks * 3U / 4U;
  const std::uint32_t arm_ticks =
      reserve < pit_hz / 1000U ? reserve : pit_hz / 1000U;
  std::uint32_t timeout = kStopBoundaryTimeoutCycles;
#if THINGDAQ_EXPERIMENTAL_COMPOSITE_RATES
  if (samples == stream_layout::kV3Gpio8Samples) {
    timeout = static_cast<std::uint32_t>(
        2ULL * block_ticks * input_experiment::kCpuHz / pit_hz);
  }
#endif
  const std::uint32_t started = ARM_DWT_CYCCNT;
  std::uint32_t polls = 0U;
  bool armed = false;
  while (ARM_DWT_CYCCNT - started < timeout &&
         polls < protocol_v1::kAdcTriggerDiagnosticPollLimit) {
    ++polls;
    const interrupts::Guard interrupt_guard;
    if (!g_hardware_running || g_faulted ||
        (DMA_ERQ & gpio_dma_route::kEdmaChannelMask) == 0U ||
        (DMA_ERR & gpio_dma_route::kEdmaChannelMask) != 0U ||
        tcd.BITER_ELINKNO != samples) {
      return false;
    }
    // A reload during the CITER read must still pass the pending check.
    const std::uint16_t remaining = tcd.CITER_ELINKNO;
    if ((DMA_INT & gpio_dma_route::kEdmaChannelMask) != 0U) {
      // With PRIMASK set by the caller only teardown can drain this loop.
      // Otherwise restore interrupts between polls until the ISR relinks.
      if (interrupt_guard.previouslyMasked()) return false;
      continue;
    }
    if (remaining > samples || remaining * period <= arm_ticks) {
      continue;
    }
    // PRIMASK excludes the ISR, but DMA keeps running. CITER leaves the
    // reserve even if one transfer is in flight. A CSR write with DONE
    // set would clear ESG and turn the next descriptor into a DADDR offset.
    DMA_CDNE = board::kGpioEdmaChannel;
    gpio_dma_route::barrier();
    if ((tcd.CSR & (DMA_TCD_CSR_DONE | DMA_TCD_CSR_ESG)) != DMA_TCD_CSR_ESG) {
      return false;
    }
    tcd.CSR = static_cast<std::uint16_t>(tcd.CSR | DMA_TCD_CSR_DREQ);
    gpio_dma_route::barrier();
    armed = true;
    break;
  }
  if (!armed) return false;
  while ((DMA_ERQ & gpio_dma_route::kEdmaChannelMask) != 0U &&
         ARM_DWT_CYCCNT - started < timeout &&
         polls < protocol_v1::kAdcTriggerDiagnosticPollLimit) {
    ++polls;
  }
  return (DMA_ERQ & gpio_dma_route::kEdmaChannelMask) == 0U &&
         !g_faulted && (DMA_ERR & gpio_dma_route::kEdmaChannelMask) == 0U;
}

THINGDAQ_GPIO_RAW_TARGET_COLD_CODE(".flashmem.gpio_raw.target_start")
StartStatus inspectHardwareStart(protocol_v2::RateProfile profile, bool flexio = false) {
  if (!flexio && !variable_rate::derive(profile).ok()) return StartStatus::kHardwareError;
#if THINGDAQ_FLEXIO4
  if (flexio && !flexio4::sampleHz(profile)) return StartStatus::kHardwareError;
#endif
  if (g_hardware_prepared || g_hardware_running) {
    return StartStatus::kAlreadyRunning;
  }
#if THINGDAQ_FLEXIO4
  if (flexio && (!flexio4::padsFree() || !flexio4::vectorFree() ||
                 (dma_channel_allocated_mask & flexio4::kReserved)))
    return StartStatus::kResourceBusy;
#endif
  if ((!flexio && resourcesBusy()) || !g_dma_vector.available() ||
      !rawStorageAvailable(RawStorageOwner::kLegacy)) {
    return StartStatus::kResourceBusy;
  }
  if (!rawStorageActive(RawStorageOwner::kLegacy)) {
    return StartStatus::kOk;
  }
  return g_ring.snapshot().quiescent ? StartStatus::kOk
                                     : StartStatus::kNotQuiescent;
}

bool preparedHardwareValid() {
  const IMXRT_PIT_CHANNEL_t &pit =
      IMXRT_PIT_CHANNELS[board::kGpioPitChannel];
  const IMXRT_DMA_TCD_t &tcd = gpio_dma_route::edmaTcd();
  return pit.LDVAL == g_pit_load && pit.TCTRL == 0U &&
         gpio_dma_route::selectedOutputBusy() &&
         gpio_dma_route::edmaRequestBusy() &&
         *gpio_dma_route::dmamuxChannelRegister() ==
             gpio_dma_route::kDmamuxConfiguration &&
         tcd.SADDR == &GPIO2_PSR && tcd.ATTR == kTcdAttributes &&
         tcd.NBYTES_MLNO == sizeof(std::uint32_t) &&
         tcd.CITER_ELINKNO == g_ring.samplesPerBlock() &&
         tcd.BITER_ELINKNO == g_ring.samplesPerBlock() &&
         tcd.CSR == kTcdControl &&
         hardwareDestinationMatches(g_ring.snapshot().active_destination) &&
         (GPIO2_GDIR & inputMask()) == 0U &&
         (IOMUXC_GPR_GPR27 & inputMask()) == 0U;
}

THINGDAQ_GPIO_RAW_TARGET_COLD_CODE(".flashmem.gpio_raw.target_prepare")
StartStatus prepareHardware(protocol_v2::RateProfile profile, bool packed = false) {
  const variable_rate::DeriveResult derived =
      variable_rate::derive(profile);
  const StartStatus readiness = inspectHardwareStart(profile);
  if (readiness != StartStatus::kOk) {
    if (readiness == StartStatus::kResourceBusy) {
      saturatingIncrement(g_resource_conflicts);
    } else {
      saturatingIncrement(g_start_errors);
    }
    return readiness;
  }
  if (!g_dma_vector.claim(dmaMajorLoopIsr)) {
    saturatingIncrement(g_resource_conflicts);
    return StartStatus::kResourceBusy;
  }
  gpio_dma_route::enableClockGates();
  if (!claimRawStorage(RawStorageOwner::kLegacy)) {
    g_dma_vector.release();
    saturatingIncrement(g_resource_conflicts);
    return StartStatus::kResourceBusy;
  }

#if THINGDAQ_FLEXIO4
  g_flexio = false;
#endif
  g_packed = packed;
  // One high-rate completion is one v3 GPIO8 frame. This avoids an extra
  // pack/copy visit and leaves only the active DMA block partial at STOP.
  std::uint16_t samples = protocol_v1::kGpioSamplesPerFrame;
#if THINGDAQ_EXPERIMENTAL_COMPOSITE_RATES
  if (derived.schedule.gpio_sample_rate_hz > protocol_v3::kGpioSampleRateHz)
    samples = stream_layout::kV3Gpio8Samples;
#endif
  const PrimeResult prime = g_ring.prime(samples);
  if (!prime.ok()) {
    forceSafeInputs();
    g_dma_vector.release();
    releaseRawStorage(RawStorageOwner::kLegacy);
    saturatingIncrement(g_start_errors);
    return prime.status == OperationStatus::kAlreadyRunning
               ? StartStatus::kAlreadyRunning
               : StartStatus::kNotQuiescent;
  }

  gpio_dma_route::clearEdmaChannelState();
  configureDescriptors(prime);
  gpio_dma_route::configureEdmaPriority();

  g_pit_load = derived.schedule.gpio_master_pit_load;
  gpio_dma_route::configureStoppedPit(g_pit_load);
  gpio_dma_route::configureXbarRequest();
  forceSafeInputs();

  NVIC_SET_PRIORITY(IRQ_DMA_CH2, board::kGpioEdmaIrqPriority);
  NVIC_CLEAR_PENDING(IRQ_DMA_CH2);
  NVIC_ENABLE_IRQ(IRQ_DMA_CH2);
  gpio_dma_route::enableEdmaRequest();
  g_hardware_prepared = true;
  g_hardware_running = true;
  gpio_dma_route::barrier();

  if (!preparedHardwareValid() || !carrier::enableInputs()) {
    g_faulted = true;
    forceSafeInputs();
    (void)g_facade.stop();
    saturatingIncrement(g_start_errors);
    return StartStatus::kHardwareError;
  }

  g_resource_conflicts = 0U;
  g_start_errors = 0U;
  g_stop_errors = 0U;
  g_stale_dma_completions = 0U;
  g_faulted = false;
  return StartStatus::kOk;
}

THINGDAQ_GPIO_RAW_TARGET_COLD_CODE(".flashmem.gpio_raw.target_start")
StartStatus startHardware(protocol_v2::RateProfile profile, bool packed = false) {
  const StartStatus prepared = prepareHardware(profile, packed);
  if (prepared != StartStatus::kOk) {
    return prepared;
  }
  IMXRT_PIT_CHANNELS[board::kGpioPitChannel].TCTRL = PIT_TCTRL_TEN;
  gpio_dma_route::barrier();
  if ((IMXRT_PIT_CHANNELS[board::kGpioPitChannel].TCTRL & PIT_TCTRL_TEN) ==
      0U) {
    g_faulted = true;
    forceSafeInputs();
    (void)g_facade.stop();
    saturatingIncrement(g_start_errors);
    return StartStatus::kHardwareError;
  }
  return StartStatus::kOk;
}

#if THINGDAQ_FLEXIO4
THINGDAQ_GPIO_RAW_TARGET_COLD_CODE(".flashmem.gpio_raw.flexio_start")
StartStatus startFlexio4(protocol_v2::RateProfile profile) {
  const interrupts::Guard guard;
  const auto ready = inspectHardwareStart(profile, true);
  if (ready != StartStatus::kOk) return ready;
  // Check the real vector before VectorLease replaces its handler.
  if (!g_route.claim({flexio4::sampleHz(profile)})) {
    saturatingIncrement(g_resource_conflicts);
    return StartStatus::kResourceBusy;
  }
  if (!g_dma_vector.claim(dmaMajorLoopIsr) || !claimRawStorage(RawStorageOwner::kLegacy)) {
    g_dma_vector.release();
    g_route.releaseClaim();
    return StartStatus::kResourceBusy;
  }
  const auto prime = g_ring.prime(settings::kGpio4Samples);
  if (!prime.ok()) {
    releaseRawStorage(RawStorageOwner::kLegacy);
    g_dma_vector.release();
    g_route.releaseClaim();
    return StartStatus::kNotQuiescent;
  }
  g_flexio = g_packed = true;
  g_hardware_prepared = true;
  g_rollback = g_faulted = false;
  g_shifter_overflows = g_descriptor_errors = 0;
  const auto fail = [] {
    g_faulted = g_rollback = true;
    (void)g_facade.stopAfterTriggers();
    saturatingIncrement(g_start_errors);
    return StartStatus::kHardwareError;
  };
  if (!g_route.configureStopped()) return fail();
  gpio_dma_route::clearEdmaChannelState();
  configureDescriptors(prime);
  gpio_dma_route::configureEdmaPriority();
  gpio_dma_route::barrier();
  const auto &t = gpio_dma_route::edmaTcd();
  if (t.SADDR != flexio4::source() || t.SOFF || t.SLAST || t.ATTR != kTcdAttributes ||
      t.DADDR != g_ring.destinationWords(prime.active_destination) ||
      address32(t.DADDR) % board::kCacheLineBytes || t.DOFF != 4 || t.NBYTES_MLNO != 4 ||
      t.CITER_ELINKNO != flexio4::kWords || t.BITER_ELINKNO != flexio4::kWords ||
      t.DLASTSGA != descriptorAddress(prime.queued_destination) || t.CSR != kTcdControl ||
      gpio_dma_route::edmaPriority() != board::kGpioEdmaPriority) return fail();

  NVIC_SET_PRIORITY(IRQ_DMA_CH2, board::kGpioEdmaIrqPriority);
  NVIC_CLEAR_PENDING(IRQ_DMA_CH2);
  NVIC_ENABLE_IRQ(IRQ_DMA_CH2);
  gpio_dma_route::enableEdmaRequest(flexio4::Plan::chcfg);
  gpio_dma_route::barrier();
  if (*gpio_dma_route::dmamuxChannelRegister() != flexio4::Plan::chcfg ||
      !(DMA_ERQ & flexio4::kMask) || ((DMA_ERR | DMA_INT | DMA_HRS) & flexio4::kMask) ||
      !NVIC_IS_ENABLED(IRQ_DMA_CH2) ||
      NVIC_GET_PRIORITY(IRQ_DMA_CH2) != board::kGpioEdmaIrqPriority ||
      !g_route.run()) return fail();
  g_resource_conflicts = g_start_errors = g_stop_errors = g_stale_dma_completions = 0;
  g_hardware_running = true;
  return StartStatus::kOk;
}

// Called with interrupts masked and the vector owned. A failed START or
// cancelled epoch may discard data, but must obey the same retirement rules.
THINGDAQ_GPIO_RAW_TARGET_COLD_CODE(".flashmem.gpio_raw.flexio_stop")
StopReport stopFlexio4() {
  constexpr auto mask = flexio4::kMask;
  NVIC_DISABLE_IRQ(IRQ_DMA_CH2);
  pollDmaError();
  if (g_hardware_running && !g_rollback && !g_route.finishWord()) {
    pollDmaError();
    latchCaptureFault();
  }
  g_route.stopRequests();
  pollDmaError();
  auto &t = gpio_dma_route::edmaTcd();
  if (resourcesBusy() || (DMA_HRS & mask) || (t.CSR & DMA_TCD_CSR_ACTIVE)) {
    latchCaptureFault();
    saturatingIncrement(g_stop_errors);
    return {OperationStatus::kInvalidCompletion};
  }

  const bool pending = (DMA_INT & mask) != 0;
  const auto ring = g_ring.snapshot();
  const auto active = pending ? ring.queued_destination : ring.active_destination;
  const auto remaining = t.CITER_ELINKNO;
  std::uint32_t samples = 0;
  if (!g_rollback) {
    // Only trust a stable CITER that agrees with the post-ESG destination.
    if (!flexioDescriptorValid(active) || !remaining || remaining > flexio4::kWords ||
        t.DADDR != g_ring.destinationWords(active) + (flexio4::kWords - remaining)) {
      if (!g_faulted) descriptorFault();
    } else {
      samples = (flexio4::kWords - remaining) * flexio4::Plan::shifts;
    }
  }

  gpio_dma_route::clearEdmaChannelState();
  gpio_dma_route::barrier();
  if ((DMA_INT | DMA_ERR) & mask) {
    latchCaptureFault();
    saturatingIncrement(g_stop_errors);
    return {OperationStatus::kInvalidCompletion};
  }
  // Commit a pending handoff only after CINT readback. A retry after a
  // sticky interrupt must never complete the same block twice.
  if (pending && !g_rollback && !g_faulted && !g_ring.onMajorLoopComplete().ok())
    descriptorFault();
  copyDescriptorToHardware(IMXRT_DMA_TCD_t{}, 0);
  g_hardware_running = false;
  g_dma_vector.release();
  g_route.release();
  g_hardware_prepared = false;
  const bool rejected = g_rollback;
  g_rollback = false;
  auto report = (rejected || g_faulted) ? g_ring.stop(samples)
                                        : g_ring.finishTail(samples);
  if (g_faulted && !rejected) {
    saturatingIncrement(g_stop_errors);
    report.status = OperationStatus::kInvalidCompletion;
  }
  if (g_ring.quiescent()) releaseRawStorage(RawStorageOwner::kLegacy);
  return report;
}
#endif

THINGDAQ_GPIO_RAW_TARGET_COLD_CODE(".flashmem.gpio_raw.target_stop")
StopReport stopHardwareImpl(bool preserve_complete_boundary) {
  if (!g_dma_vector.owned()) {
    StopReport report{};
    if (rawStorageActive(RawStorageOwner::kLegacy)) {
      const Snapshot before = g_ring.snapshot();
      report.ready_buffers_to_drain = before.ready_depth;
      report.packing_buffers_to_release = before.packing_depth;
    }
    return report;
  }
  const bool boundary_stop_requested =
      preserve_complete_boundary && !g_flexio && g_hardware_running && !g_faulted;
  const bool boundary_stop_completed =
      boundary_stop_requested && waitForCompleteStopBoundary();
  interrupts::Guard interrupt_guard;
#if THINGDAQ_FLEXIO4
  if (g_flexio) return stopFlexio4();
#endif
  if (preserve_complete_boundary) {
    disableHardware();
  } else {
    disableDmaAndRoute();
  }
  NVIC_DISABLE_IRQ(IRQ_DMA_CH2);

  // Masking the vector does not retire an in-flight DMA write. Keep the
  // lease and the ring intact until the route and channel both read idle.
  const bool busy = resourcesBusy() ||
      (DMA_HRS & gpio_dma_route::kEdmaChannelMask) != 0U ||
      (gpio_dma_route::edmaTcd().CSR & DMA_TCD_CSR_ACTIVE) != 0U;
  pollDmaError();
  if (busy) {
    saturatingIncrement(g_stop_errors);
    return {OperationStatus::kInvalidCompletion};
  }
  const Snapshot before = g_ring.snapshot();
  if (before.running && !g_faulted && !g_rollback &&
      (DMA_INT & gpio_dma_route::kEdmaChannelMask) != 0U) {
    DMA_CINT = board::kGpioEdmaChannel;
    if (!carrier::inputsEnabled() ||
        !hardwareDestinationMatches(g_ring.queuedDestination()) ||
        !g_ring.onMajorLoopComplete().ok()) {
      latchCaptureFault();
    }
  }
  const std::uint32_t partial_samples =
      before.running ? activeSamples() : 0U;
  const bool boundary_failed = boundary_stop_requested && !g_faulted &&
      (!boundary_stop_completed || partial_samples != 0U);
  if (boundary_failed) {
    saturatingIncrement(g_stop_errors);
  }
  DMA_CINT = board::kGpioEdmaChannel;
  DMA_CERR = board::kGpioEdmaChannel;
  DMA_CDNE = board::kGpioEdmaChannel;
  forceSafeInputs();
  g_hardware_running = false;
  g_hardware_prepared = false;
  g_rollback = false;
  g_dma_vector.release();
#if THINGDAQ_FLEXIO4
  // Retire our descriptor before a later FlexIO lease checks both TCDs.
  copyDescriptorToHardware(IMXRT_DMA_TCD_t{}, 0);
#endif
  interrupt_guard.release();

  StopReport report = g_ring.stop(partial_samples);
  if (report.status == OperationStatus::kNotRunning && !before.running) {
    // This call still owned and verified the hardware.
    report.status = OperationStatus::kOk;
    report.ready_buffers_to_drain = before.ready_depth;
    report.packing_buffers_to_release = before.packing_depth;
  }
  if (report.status != OperationStatus::kOk &&
      report.status != OperationStatus::kNotRunning) {
    saturatingIncrement(g_stop_errors);
  }
  if (boundary_failed &&
      report.status == OperationStatus::kOk) {
    report.status = OperationStatus::kInvalidCompletion;
  }
  if (g_ring.quiescent()) {
    releaseRawStorage(RawStorageOwner::kLegacy);
  }
  return report;
}

THINGDAQ_GPIO_RAW_TARGET_COLD_CODE(".flashmem.gpio_raw.target_stop")
StopReport stopHardware() { return stopHardwareImpl(true); }

THINGDAQ_GPIO_RAW_TARGET_COLD_CODE(
    ".flashmem.gpio_raw.target_stop_after_triggers")
StopReport stopHardwareAfterTriggers() {
  return stopHardwareImpl(false);
}

THINGDAQ_GPIO_RAW_TARGET_COLD_CODE(".flashmem.gpio_raw.target_snapshot")
HardwareSnapshot hardwareSnapshot() {
  const interrupts::Guard interrupt_guard;
  pollDmaError();
  HardwareSnapshot value{};
  value.ring = g_ring.snapshot();
#if THINGDAQ_FLEXIO4
  value.shifter_overflows = g_shifter_overflows;
  value.descriptor_errors = g_descriptor_errors;
#endif
  value.ring.resource_conflicts = g_resource_conflicts;
  value.ring.start_errors = g_start_errors;
  value.ring.stop_errors = g_stop_errors;
  value.ring.stale_dma_completions = g_stale_dma_completions;
  value.ring.hardware_prepared = g_hardware_prepared;
  value.ring.faulted = g_faulted;
  value.gpr27 = IOMUXC_GPR_GPR27;
  value.gpio2_gdir = GPIO2_GDIR;
  value.gpio2_psr = GPIO2_PSR;
  const IMXRT_PIT_CHANNEL_t &pit =
      IMXRT_PIT_CHANNELS[board::kGpioPitChannel];
  value.pit_ldval = pit.LDVAL;
  value.pit_tctrl = pit.TCTRL;
  value.dmamux_chcfg = *gpio_dma_route::dmamuxChannelRegister();
  value.dma_erq = DMA_ERQ;
  value.dma_err = DMA_ERR;
  const IMXRT_DMA_TCD_t &tcd = gpio_dma_route::edmaTcd();
  value.tcd_citer = tcd.CITER_ELINKNO;
  value.tcd_biter = tcd.BITER_ELINKNO;
  value.tcd_csr = tcd.CSR;
  value.edma_priority = gpio_dma_route::edmaPriority();
  value.resource_conflicts = g_resource_conflicts;
  value.start_errors = g_start_errors;
  value.stop_errors = g_stop_errors;
  value.stale_dma_completions = g_stale_dma_completions;
  value.hardware_running = g_hardware_running;
  value.faulted = g_faulted;
  return value;
}

}  // namespace

#if THINGDAQ_EXPERIMENTAL_COMPOSITE_RATES
alignas(board::kCacheLineBytes) static IMXRT_DMA_TCD_t deadline_stop_descriptor
    __attribute__((section(".dmabuffers"), used));
static_assert(sizeof(deadline_stop_descriptor) == board::kCacheLineBytes);

THINGDAQ_GPIO_RAW_TARGET_COLD_CODE(".flashmem.gpio_raw.deadline_stop")
std::int32_t prepareDeadlineStopDescriptor() {
  auto &tcd = deadline_stop_descriptor;
  configureDescriptor(tcd, kOverflowDestination);
  // DADDR distinguishes a missed descriptor interrupt from an explicitly
  // scheduled pressure sink, even when consecutive blocks go to that sink.
  tcd.DADDR = &g_gpio_raw_dma_overflow_sink.words[1];
  tcd.BITER_ELINKNO = 1U;
  tcd.CITER_ELINKNO = 1U;
  tcd.CSR = DMA_TCD_CSR_DREQ | DMA_TCD_CSR_INTMAJOR;
  arm_dcache_flush_delete(&tcd, sizeof(tcd));
  return static_cast<std::int32_t>(address32(&tcd));
}
#endif

THINGDAQ_GPIO_RAW_TARGET_COLD_CODE(
    ".flashmem.gpio_raw.storage_available")
bool rawStorageAvailable(RawStorageOwner owner) {
  return owner != RawStorageOwner::kNone &&
         (g_raw_storage_owner == RawStorageOwner::kNone ||
          g_raw_storage_owner == owner);
}

THINGDAQ_GPIO_RAW_TARGET_COLD_CODE(".flashmem.gpio_raw.storage_active")
bool rawStorageActive(RawStorageOwner owner) {
  return g_raw_storage_layout == owner;
}

bool rawStorageOwned(RawStorageOwner owner) {
  return owner != RawStorageOwner::kNone && g_raw_storage_owner == owner;
}

THINGDAQ_GPIO_RAW_TARGET_COLD_CODE(".flashmem.gpio_raw.storage_claim")
bool claimRawStorage(RawStorageOwner owner) {
  if (!rawStorageAvailable(owner)) {
    return false;
  }
  if (g_raw_storage_layout != owner) {
    if (owner == RawStorageOwner::kLegacy) {
      void *const storage = &g_gpio_raw_dma_buffers.legacy;
      new (storage) RawBufferStorage{};
    } else if (owner == RawStorageOwner::kPaired) {
      void *const storage = &g_gpio_raw_dma_buffers.paired;
      new (storage) gpio_join::PairedRawStorage{};
    } else {
      return false;
    }
    g_raw_storage_layout = owner;
  }
  g_raw_storage_owner = owner;
  return true;
}

THINGDAQ_GPIO_RAW_TARGET_COLD_CODE(".flashmem.gpio_raw.storage_release")
void releaseRawStorage(RawStorageOwner owner) {
  if (g_raw_storage_owner == owner) {
    g_raw_storage_owner = RawStorageOwner::kNone;
  }
}

THINGDAQ_GPIO_RAW_TARGET_COLD_CODE(".flashmem.gpio_raw.storage_legacy")
RawBufferStorage &legacyRawStorage() {
  return g_gpio_raw_dma_buffers.legacy;
}

THINGDAQ_GPIO_RAW_TARGET_COLD_CODE(".flashmem.gpio_raw.storage_paired")
gpio_join::PairedRawStorage &pairedRawStorage() {
  return g_gpio_raw_dma_buffers.paired;
}

THINGDAQ_GPIO_RAW_TARGET_COLD_CODE(
    ".flashmem.gpio_raw.storage_primary_descriptors")
void *primaryRawDescriptorStorage() {
  return g_gpio_raw_dma_descriptors.descriptors.data();
}

StartStatus TeensyRawCapture::inspectStart() {
  return inspectHardwareStart(protocol_v2::kDefaultRateProfile);
}

StartStatus TeensyRawCapture::inspectStart(
    protocol_v2::RateProfile profile) {
  return inspectHardwareStart(profile);
}

StartStatus TeensyRawCapture::prepare() {
  return prepareHardware(protocol_v2::kDefaultRateProfile);
}

StartStatus TeensyRawCapture::prepare(protocol_v2::RateProfile profile) {
  return prepareHardware(profile);
}

StartStatus TeensyRawCapture::start() {
  return startHardware(protocol_v2::kDefaultRateProfile);
}

StartStatus TeensyRawCapture::start(protocol_v2::RateProfile profile) {
  return startHardware(profile);
}

#if THINGDAQ_FLEXIO4
StartStatus TeensyRawCapture::inspectGpio4(protocol_v2::RateProfile profile) {
  return inspectHardwareStart(profile, true);
}
#endif

#if THINGDAQ_GPIO4_PACKED
StartStatus TeensyRawCapture::startGpio4(protocol_v2::RateProfile profile) {
#if THINGDAQ_FLEXIO4
  return startFlexio4(profile);
#else
  return startHardware(profile, true);
#endif
}
#endif

void TeensyRawCapture::disableInputs() {
  // Reject the epoch before an ISR can sample the commanded OE transition.
  const interrupts::Guard guard;
  if (g_hardware_prepared) g_rollback = true;
  carrier::disableInputs();
}

StopReport TeensyRawCapture::stopAfterTriggers() {
  return stopHardwareAfterTriggers();
}

StopReport TeensyRawCapture::stop() { return stopHardware(); }

AcquireResult TeensyRawCapture::acquireReady() {
#if THINGDAQ_FLEXIO4
  if (g_flexio) {
    auto result = g_ring.acquireReady();
    if (result.ok()) {
      flexio4::expand(g_ring.destinationWords(result.handle.buffer_index),
                      result.handle.sample_count);
    }
    return result;
  }
#endif
  return g_ring.acquireReady();
}

OperationStatus TeensyRawCapture::release(const BufferHandle &handle) {
  const OperationStatus status = g_ring.release(handle);
  if (status == OperationStatus::kOk && !g_hardware_prepared && g_ring.quiescent()) {
    releaseRawStorage(RawStorageOwner::kLegacy);
  }
  return status;
}

THINGDAQ_GPIO_RAW_TARGET_COLD_CODE(
    ".flashmem.gpio_raw.facade_raw_snapshot")
Snapshot TeensyRawCapture::rawSnapshot() {
  const interrupts::Guard interrupt_guard;
  pollDmaError();
  Snapshot value = g_ring.snapshot();
#if THINGDAQ_GPIO4_PACKED
  // START verified these values against MMIO. STOP restores the original registers.
  if (g_packed) {
#if THINGDAQ_FLEXIO4
    value.progress.capture_root_hz = g_route.image.rootHz();
    value.progress.capture_compare = g_route.image.timcmp;
    value.progress.shifter_overflows = g_shifter_overflows;
    value.progress.descriptor_errors = g_descriptor_errors;
#else
    value.progress.capture_root_hz = variable_rate::kContractClocks.pit_hz;
    value.progress.capture_compare = g_pit_load;
#endif
  }
#endif
  value.resource_conflicts = g_resource_conflicts;
  value.start_errors = g_start_errors;
  value.stop_errors = g_stop_errors;
  value.stale_dma_completions = g_stale_dma_completions;
  value.hardware_prepared = g_hardware_prepared;
  value.faulted = g_faulted;
  return value;
}

HardwareSnapshot TeensyRawCapture::snapshot() {
  return hardwareSnapshot();
}

THINGDAQ_GPIO_RAW_TARGET_COLD_CODE(".flashmem.gpio_raw.facade")
TeensyRawCapture &teensyRawCapture() {
  return g_facade;
}

static_assert(sizeof(IMXRT_DMA_TCD_t) == board::kEdmaTcdBytes);
static_assert(alignof(DescriptorBank) == board::kCacheLineBytes);
static_assert(sizeof(DescriptorBank) == board::kGpioRawDmaDescriptorBytes);
static_assert(sizeof(g_gpio_raw_dma_buffers) == board::kGpioRawDmaRingBytes);
static_assert(sizeof(g_gpio_raw_dma_overflow_sink) ==
              board::kGpioRawDmaOverflowSinkBytes);
static_assert(protocol_v1::kGpioSamplesPerFrame <=
              std::numeric_limits<std::int16_t>::max());
static_assert(kProductionPitLoad == 5U);
static_assert(kStopBoundaryTimeoutCycles == input_experiment::scaleDwt(6000000U));
static_assert(board::kGpioEdmaChannel == 2U);
static_assert(board::kGpioEdmaPriority == 0U);

}  // namespace thingdaq::gpio_capture

#undef THINGDAQ_GPIO_RAW_TARGET_COLD_CODE

#endif
