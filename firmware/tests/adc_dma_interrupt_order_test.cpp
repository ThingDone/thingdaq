// Deterministic register ordering around the production DMA service functions.
#include <array>
#include <cassert>
#include <cstddef>
#include <cstdint>
#include <string>
#include "adc_dma_fault.h"

constexpr std::size_t kDmaPipelineDepth = TEST_PIPELINE_DEPTH;
constexpr std::size_t kInvalidPipelineIndex = kDmaPipelineDepth;
constexpr std::size_t kConverterCount = 2;
constexpr std::size_t kPairDispatchConverter = 1;
constexpr std::uint32_t kDmaAlignmentWaitCycles = 6000;
constexpr std::uint32_t kAdcDmaChannelMask = 3;
namespace board {
struct Converter { unsigned edma_channel; };
constexpr std::array<Converter, 2> kAdcConverterConfigurations{{{0}, {1}}};
}
bool g_hardware_prepared = true;
bool g_faulted = false;
std::uint32_t g_observed_dma_errors = 0U;
unsigned g_stale_interrupts = 0;
unsigned g_epoch = 1;
std::uint32_t DMA_INT = 2;
std::uint32_t DMA_ERR = 0;
std::array<std::size_t, 2> active{1, 1};
unsigned completions = 0;
bool inject_before_observation = false;
bool inject_during_processing = false;
bool reject_completion = false;
namespace interrupts {
bool masked = false;
struct Guard {
  bool previous = masked;
  Guard() { masked = true; }
  ~Guard() { masked = previous; }
};
}
struct TeensyAdcDmaCapture {
  std::size_t serviceOwnership();
};
struct Ring {
  unsigned errors = 0;
  unsigned error_channels = 0;
  void recordDmaError(unsigned epoch, unsigned converter) {
    assert(epoch == g_epoch && converter < 2);
    ++errors;
    error_channels |= 1U << converter;
  }
  std::size_t serviceDiscarded() {
    assert(!interrupts::masked);
    return 0;
  }
} g_ring;
struct ClearInterrupt {
  void operator=(unsigned channel) { DMA_INT &= ~(1U << channel); }
} DMA_CINT;
struct Clock {
  std::uint32_t ticks = 0;
  operator std::uint32_t() { return ticks++; }
} ARM_DWT_CYCCNT;
#if defined(THINGDAQ_EXPERIMENT_GPIO_RLE)
namespace fault_trace = thingdaq::adc_capture::fault_trace;
std::array<std::uint32_t, kDmaPipelineDepth> g_pipeline_generations{17U};
struct Tcd { std::uint16_t CITER_ELINKNO; };
const Tcd &hardwareTcd(std::size_t converter) {
  static const std::array<Tcd, 2> tcds{{{999U}, {998U}}};
  return tcds[converter];
}
#endif
void barrier() {}
void recordFaultTrace(std::uint32_t, std::uint32_t = 0, std::uint32_t = 0,
                      std::uint32_t = 0, std::uint32_t = 0) {}
void saturatingIncrement(unsigned &value) { ++value; }
std::uint32_t channelMask(std::size_t converter) { return 1U << converter; }
std::size_t hardwarePipelineIndex(std::size_t converter) {
  if (inject_before_observation) {
    // Another generation finishes after CINT but before progress is sampled.
    ++active[0];
    ++active[1];
    DMA_INT |= 2U;
    inject_before_observation = false;
  }
  return active[converter];
}
bool processInferredPairCompletion() {
  if (reject_completion) return false;
  assert(active[0] > 0 && active[1] > 0);
  --active[0];
  --active[1];
  ++completions;
  if (inject_during_processing) {
    ++active[0];
    ++active[1];
    DMA_INT |= 2U;
    inject_during_processing = false;
  }
  return true;
}

// These are extracted verbatim from adc_dma_capture_teensy.cpp by the test.
// Only register IO, progress observation and ring callbacks are simulated.
#include "adc_dma_service_under_test.h"

int main(int argc, char **argv) {
  assert(argc == 2);
  const std::string scenario = argv[1];
  if (scenario.rfind("sticky-", 0) == 0) {
    TeensyAdcDmaCapture capture;
    const unsigned first = scenario.back() - '0';
    const bool irq_first = scenario.find("irq") != std::string::npos;
    auto observe = [&](bool irq) {
      if (irq) {
        DMA_INT = 2U;
        assert(!servicePendingDmaPair() && DMA_INT == 0U);
      } else {
        capture.serviceOwnership();
      }
    };
    DMA_INT = 0U;
    DMA_ERR = 8U | first;
    observe(irq_first);
    observe(irq_first);
    assert(g_faulted && g_ring.errors == (first == 3U ? 2U : 1U));
    assert(g_ring.error_channels == first && DMA_ERR == (8U | first));
    DMA_ERR |= 3U;
    observe(!irq_first);
    assert(g_ring.errors == 2U && g_ring.error_channels == 3U);
    observe(irq_first);
    observe(!irq_first);
    assert(g_ring.errors == 2U && DMA_ERR == 11U && completions == 0U);
    return 0;
  }
  if (scenario.rfind("error-", 0) == 0) {
    TeensyAdcDmaCapture capture;
    const bool idle = scenario == "error-idle";
    const bool unrelated = scenario == "error-unrelated";
    const bool dispatch = scenario.find("dispatch") != std::string::npos;
    const bool foreground_first = scenario.find("poll") != std::string::npos;
    g_hardware_prepared = !idle;
    DMA_INT = dispatch ? 2U : 0U;
    DMA_ERR = unrelated ? 8U : (scenario.back() == '0' ? 1U : 2U);
    if (!dispatch) active = {0, 0};
    if (foreground_first || idle || unrelated) {
      capture.serviceOwnership();
      assert(g_faulted == (!idle && !unrelated));
      assert(g_ring.errors == unsigned(g_faulted));
      assert(completions == 0 && g_stale_interrupts == 0);
      if (idle || unrelated) {
        assert(DMA_ERR == (idle ? 2U : 8U));
        return 0;
      }
    }
    // The other observer and the final STOP pass see the same sticky bit.
    assert(!servicePendingDmaPair());
    capture.serviceOwnership();
    assert(!servicePendingDmaPair());
    assert(g_faulted && g_ring.errors == 1 && g_ring.error_channels == DMA_ERR);
    assert(completions == 0 && DMA_INT == 0);
    return 0;
  }
  bool expected_ok = true;
  unsigned expected_completions = 1;
  unsigned expected_errors = 0;
  std::array<std::size_t, 2> remaining{0, 0};
  if (scenario == "latched-accounted-completion") {
    inject_before_observation = true;
    expected_completions = 2;
  } else if (scenario == "new-completion-during-processing") {
    inject_during_processing = true;
    expected_completions = 2;
  } else if (scenario == "no-new-progress") {
    active = {0, 0};
    expected_completions = 0;
  } else if (scenario == "adc0-one-ahead" || scenario == "adc1-one-ahead" ||
             scenario == "adc0-ahead-no-common" || scenario == "adc1-ahead-no-common") {
    const bool first = scenario.find("adc0") == 0;
    const bool no_common = scenario.find("no-common") != std::string::npos;
    active = first ? std::array<std::size_t, 2>{2, 1}
                   : std::array<std::size_t, 2>{1, 2};
    remaining = first ? std::array<std::size_t, 2>{1, 0}
                      : std::array<std::size_t, 2>{0, 1};
    if (no_common) { active = remaining; expected_completions = 0; }
  } else if (scenario == "skew" || scenario == "outside-window" ||
             scenario == "invalid-destination") {
    if (scenario == "skew") active = {2, 0};
    if (scenario == "outside-window")
      active = {kDmaPipelineDepth - 1, kDmaPipelineDepth - 1};
    if (scenario == "invalid-destination")
      active = {kDmaPipelineDepth, kDmaPipelineDepth};
    expected_ok = false;
    expected_completions = 0;
    expected_errors = 2;
  } else if (scenario == "ring-rejection") {
    reject_completion = true;
    expected_ok = false;
    expected_completions = 0;
  } else {
    assert(scenario == "ordinary-completion");
  }
  assert(servicePendingDmaPair() == expected_ok);
  assert(g_faulted == !expected_ok);
  assert(completions == expected_completions);
  assert(g_ring.errors == expected_errors);
  if (expected_ok) {
#if defined(THINGDAQ_EXPERIMENT_GPIO_RLE)
    fault_trace::retainProgress();
    assert(fault_trace::detail[42] == 17U);
    assert(fault_trace::detail[46] == (999U | (998U << 16U)));
    assert(fault_trace::detail[44] - fault_trace::detail[47] == 1U);
#endif
    assert(active == remaining);
    assert((DMA_INT & 2U) == 0);
    if (remaining[0] != remaining[1]) {
      // A later dispatch accounts the deferred pair exactly once. No callback
      // may run until both channels actually completed that generation.
      active = {1, 1};
      DMA_INT |= 2U;
      assert(servicePendingDmaPair());
      assert(completions == expected_completions + 1);
      assert(active[0] == 0 && active[1] == 0 && g_ring.errors == 0);
    }
  }
}
