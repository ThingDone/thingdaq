// Execute the target ISR and STOP against a real raw ring and a single eDMA
// channel. Advance hardware at register accesses, independently of PRIMASK.
#include <cassert>
#include <cstdint>
#include <cstdio>
#include <string>

#include "dma_stop_csr.h"
#include "gpio_raw_storage_teensy.h"
#include "stream_layout.h"
#include "variable_rate_scheduler.h"

using namespace thingdaq;
using namespace thingdaq::gpio_capture;

constexpr bool fast = THINGDAQ_EXPERIMENTAL_COMPOSITE_RATES;
constexpr bool g_flexio = false;  // This harness advances the GPIO2 PIT.
constexpr std::uint16_t samples = fast ? 4032 : 4048;
constexpr std::uint16_t reserve = fast ? 3024 : 1000;
constexpr std::uint32_t kStopBoundaryTimeoutCycles = input_experiment::kCpuHz / 100U;
constexpr unsigned ARM_DEMCR_TRCENA = 1, ARM_DWT_CTRL_CYCCNTENA = 1;
unsigned ARM_DEMCR = 0, ARM_DWT_CTRL = 0;
std::uint32_t g_pit_load = fast ? 2 : 23;  // 8 and 1 MS/s
bool g_hardware_running, g_hardware_prepared, g_faulted, g_rollback;
unsigned g_stop_errors, g_stale_dma_completions;
void saturatingIncrement(unsigned &value) { ++value; }

struct Cache : CacheMaintenance {
  void discardBeforeDmaWrite(void *, std::size_t) override {}
  void invalidateBeforeCpuRead(void *, std::size_t) override {}
} cache;
struct Critical : CriticalSection {
  std::uint32_t enter() override { return 0; }
  void exit(std::uint32_t) override {}
} critical;
RawBufferStorage storage;
RawOverflowSink sink;
RawCaptureRing g_ring(storage, sink, cache, critical);

std::string scenario;
bool masked, enabled, clear_pending, guarded;
unsigned DMA_INT, DMA_ERR, DMA_CERR, requests, completions, clock_reads;
unsigned pending_polls;
std::uint32_t *expected_destination;
constexpr unsigned PIT_TCTRL_TEN = 1;
struct IMXRT_PIT_CHANNEL_t { unsigned TCTRL; } IMXRT_PIT_CHANNELS[1];
struct Vector {
  bool owned() { return true; }
  void release() {}
} g_dma_vector;
void NVIC_DISABLE_IRQ(unsigned) {}
constexpr unsigned IRQ_DMA_CH2 = 2;
namespace thingdaq::gpio_capture {
bool rawStorageActive(RawStorageOwner) { return true; }
void releaseRawStorage(RawStorageOwner) {}
}
namespace thingdaq::carrier { bool inputsEnabled() { return enabled; } }
void forceSafeInputs() { enabled = false; }
void disableDmaAndRoute() { requests = 0; }
void disableHardware() {
  IMXRT_PIT_CHANNELS[0].TCTRL = 0;
  disableDmaAndRoute();
}
bool resourcesBusy() { return requests || IMXRT_PIT_CHANNELS[0].TCTRL; }
constexpr unsigned DMA_HRS = 0, DMA_TCD_CSR_ACTIVE = 64;
void latchCaptureFault() { assert(false); }

void dmaMajorLoopIsr();
void complete();
struct LiveCsr : Csr {
  void operator=(std::uint16_t next);
};
struct IMXRT_DMA_TCD_t {
  std::uint16_t BITER_ELINKNO = samples, CITER_ELINKNO = samples;
  LiveCsr CSR;
  std::int32_t DLASTSGA = 0;
  std::uint32_t *DADDR = nullptr;
} tcd;
namespace interrupts {
struct Guard {
  bool previous = masked;
  bool active = true;
  Guard() { masked = true; }
  bool previouslyMasked() const { return previous; }
  ~Guard() { release(); }
  void release() {
    if (!active) return;
    active = false;
    masked = previous;
    if (!DMA_INT) return;
    ++pending_polls;
    if (masked || scenario == "pending-frozen" || scenario == "pending-timeout")
      return;
    if (scenario == "delayed" || scenario == "delayed-late") {
      if (pending_polls < 3) return;
      tcd.CITER_ELINKNO = scenario == "delayed" ? reserve + 1 : reserve;
      expected_destination += samples - tcd.CITER_ELINKNO;
      tcd.DADDR = expected_destination;
    }
    dmaMajorLoopIsr();
  }
};
}

std::int32_t descriptorAddress(std::uint8_t destination) {
  return 0x20250000 + destination * 32;
}
bool hardwareDestinationMatches(std::uint8_t destination) {
  return containsDmaDestination(
      reinterpret_cast<std::uintptr_t>(g_ring.destinationWords(destination)),
      reinterpret_cast<std::uintptr_t>(tcd.DADDR), samples,
      destination == kOverflowDestination);
}
namespace gpio_dma_route {
constexpr unsigned kEdmaChannelMask = 1U << board::kGpioEdmaChannel;
IMXRT_DMA_TCD_t &edmaTcd() { return tcd; }
void barrier() {
  if (clear_pending) {
    assert(masked);
    if (scenario != "done-stuck") tcd.CSR.value &= ~DMA_TCD_CSR_DONE;
    clear_pending = false;
    // Retire before the DONE readback. A stale CSR store would clear ESG.
    if (scenario == "during-clear" && !completions) complete();
  }
}
}
struct ClearDone {
  void operator=(unsigned channel) {
    assert(channel == board::kGpioEdmaChannel);
    if (requests) {
      assert(masked && tcd.CITER_ELINKNO > reserve);
      clear_pending = true;  // Posted until the barrier.
    } else {
      tcd.CSR.value &= ~DMA_TCD_CSR_DONE;
    }
  }
} DMA_CDNE;
struct ClearInterrupt {
  void operator=(unsigned channel) {
    assert(channel == board::kGpioEdmaChannel);
    DMA_INT = 0;
  }
} DMA_CINT;

void complete() {
  assert(requests && !DMA_INT);  // No coalesced completions.
  assert(tcd.CSR.value & DMA_TCD_CSR_ESG);
  assert(tcd.DLASTSGA == descriptorAddress(g_ring.queuedDestination()));
  if (tcd.CSR.value & DMA_TCD_CSR_DREQ) requests = 0;
  expected_destination = g_ring.destinationWords(g_ring.queuedDestination());
  tcd.DADDR = expected_destination;
  tcd.DLASTSGA = 0;  // ISR must install the next link before another loop.
  tcd.CITER_ELINKNO = samples;
  tcd.CSR.value = DMA_TCD_CSR_ESG | DMA_TCD_CSR_DONE | 2;
  DMA_INT = gpio_dma_route::kEdmaChannelMask;
  ++completions;
}

void LiveCsr::operator=(std::uint16_t next) {
  // If software arms on the last transfer, retire between its read and write.
  if (scenario == "retiring" && tcd.CITER_ELINKNO == 1) complete();
  guarded = masked;
  Csr::operator=(next);
  assert(value & DMA_TCD_CSR_ESG);
  if (scenario == "during-store") complete();  // DREQ takes effect immediately.
}

struct Clock {
  operator unsigned() {
    assert(++clock_reads <= protocol_v1::kAdcTriggerDiagnosticPollLimit + 3);
    // A deferred update sees the reload on its next attempt.
    if (scenario == "retiring" && clock_reads == 3 && !completions) {
      complete();
      if (!masked) dmaMajorLoopIsr();
    }
    return scenario == "frozen-clock" || scenario == "pending-frozen"
               ? 0 : clock_reads * 1000U;
  }
} ARM_DWT_CYCCNT;
struct Requests {
  operator unsigned() {
    if (requests && (tcd.CSR.value & DMA_TCD_CSR_DREQ) &&
        scenario != "stuck" && scenario != "frozen-clock") {
      complete();
      if (!masked) dmaMajorLoopIsr();
    }
    return requests;
  }
} DMA_ERQ;

#include "gpio_stop_under_test.h"

void run(const std::string &mode) {
  scenario = mode;
  const auto prime = g_ring.prime(samples);
  assert(prime.ok());
  tcd = {};
  expected_destination = g_ring.destinationWords(prime.active_destination);
  tcd.DADDR = expected_destination;
  tcd.DLASTSGA = descriptorAddress(prime.queued_destination);
  requests = gpio_dma_route::kEdmaChannelMask;
  enabled = g_hardware_running = g_hardware_prepared = true;
  pending_polls = clock_reads = completions = csr_writes = g_stop_errors = 0;
  const bool initially_masked = mode == "masked" || mode == "masked-pending";
  masked = initially_masked;
  const bool combined = mode == "combined";
  IMXRT_PIT_CHANNELS[0].TCTRL = combined ? 0 : PIT_TCTRL_TEN;
  if (mode == "done" || mode == "done-stuck") tcd.CSR.value |= DMA_TCD_CSR_DONE;
  if (mode == "retiring") tcd.CITER_ELINKNO = 1;
  if (mode == "no-headroom") tcd.CITER_ELINKNO = reserve;
  if (mode == "just-safe") tcd.CITER_ELINKNO = reserve + 1;
  const bool pending = mode == "pending" || mode == "masked-pending" ||
                       mode == "delayed" || mode == "delayed-late" ||
                       mode == "pending-frozen" || mode == "pending-timeout";
  if (pending || combined) complete();

  const auto report = stopHardwareImpl(!combined);
  const bool refused = mode == "no-headroom" || mode == "done-stuck" ||
                       mode == "masked-pending" || mode == "pending-frozen" ||
                       mode == "pending-timeout" || mode == "delayed-late" ||
                       mode == "during-clear";
  const bool failed = refused || mode == "stuck" || mode == "frozen-clock";
  std::fprintf(stderr, "samples=%u mode=%s reads=%u pending=%u masked=%d "
               "writes=%u loops=%u ready=%u errors=%u\n", unsigned(samples), mode.c_str(),
               clock_reads, pending_polls, masked, csr_writes, completions,
               unsigned(report.ready_buffers_to_drain), g_stop_errors);
  assert((tcd.CSR.value & DMA_TCD_CSR_ESG) && tcd.DADDR == expected_destination);
  assert(g_stop_errors == unsigned(failed));
  assert(report.status == (failed ? OperationStatus::kInvalidCompletion
                                  : OperationStatus::kOk));
  assert(!enabled && !g_hardware_running && !g_hardware_prepared);
  assert(!requests && !DMA_INT && !clear_pending && masked == initially_masked);
  assert(csr_writes == unsigned(!combined && !refused));
  if (csr_writes) assert(guarded);
  if (combined) assert(!clock_reads);
  if (mode == "masked-pending") assert(pending_polls == 1);
  if (mode == "delayed" || mode == "delayed-late") assert(pending_polls == 3);
  if (mode == "frozen-clock" || mode == "pending-frozen")
    assert(clock_reads >= protocol_v1::kAdcTriggerDiagnosticPollLimit);
  if (mode == "stuck" || mode == "no-headroom" ||
      mode == "pending-timeout" || mode == "delayed-late") {
    const unsigned timeout = fast ? 2 * samples * 75U : kStopBoundaryTimeoutCycles;
    assert(clock_reads * 1000U >= timeout && clock_reads * 1000U < timeout + 4000U);
  }
  unsigned expected = failed ? 0U : 1U;
  if (pending || mode == "retiring" || mode == "during-clear")
    ++expected;
  assert(completions == expected);
  assert(report.ready_buffers_to_drain == completions);
  assert(g_ring.snapshot().progress.major_loops_completed == completions);
  for (unsigned i = 0; i < completions; ++i) {
    const auto block = g_ring.acquireReady();
    assert(block.ok() && block.handle.first_sample == i * samples);
    assert(g_ring.release(block.handle) == OperationStatus::kOk);
  }
  assert(g_ring.quiescent());
}

int main(int argc, char **argv) {
  assert(argc == 2);
  run(argv[1]);
  run("ordinary");  // Re-prime and stop the same ring after success or failure.
}
