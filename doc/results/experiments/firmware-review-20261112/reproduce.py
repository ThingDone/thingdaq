"""Offline review evidence; prints observed defects, not a production test gate."""

import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
OUT = ROOT / "firmware/build/review-20261112/probes"
OUT.mkdir(parents=True, exist_ok=True)
SRC = ROOT / "firmware/src"
TESTS = ROOT / "firmware/tests"


def extract(filename, signatures, output):
    source = (SRC / filename).read_text()
    functions = []
    for signature in signatures:
        start = source.index(signature)
        end = source.index("\n}\n", start) + 3
        functions.append(source[start:end])
    (OUT / output).write_text("\n".join(functions))


def run(name, code, sources=(), definitions=()):
    source = OUT / f"{name}.cpp"
    source.write_text(code)
    binary = OUT / name
    subprocess.run(
        ["g++", "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror",
         "-fno-exceptions", "-fno-rtti", *definitions,
         f"-I{SRC}", f"-I{TESTS}", f"-I{OUT}", str(source),
         *(str(SRC / item) for item in sources), "-o", str(binary)],
        check=True, text=True,
    )
    result = subprocess.run([str(binary)], check=True, capture_output=True, text=True)
    return json.loads(result.stdout)


extract("gpio_raw_capture_teensy.cpp", ["bool waitForCompleteStopBoundary()"],
        "gpio_stop_under_test.h")
gpio = run("gpio_stop", r'''
#include <cassert>
#include <cstdint>
#include <iostream>
constexpr unsigned DMA_TCD_CSR_DREQ = 8, DMA_TCD_CSR_ESG = 16, DMA_TCD_CSR_DONE = 128;
constexpr unsigned ARM_DEMCR_TRCENA = 1, ARM_DWT_CTRL_CYCCNTENA = 1;
unsigned ARM_DEMCR = 0, ARM_DWT_CTRL = 0;
constexpr unsigned kStopBoundaryTimeoutCycles = 1000;
bool g_hardware_running = true, g_faulted = false;
namespace protocol_v1 { constexpr unsigned kAdcTriggerDiagnosticPollLimit = 1000; }
struct Csr {
  unsigned value = DMA_TCD_CSR_ESG | DMA_TCD_CSR_DONE | 2;
  operator unsigned() const { return value; }
  void operator=(unsigned next) {
    // Same RT1060 word-7 rule modeled in adc_dma_stop_boundary_test.cpp.
    if (value & DMA_TCD_CSR_DONE) next &= ~DMA_TCD_CSR_ESG;
    value = next;
  }
};
struct IMXRT_DMA_TCD_t { Csr CSR; } tcd;
namespace gpio_dma_route {
constexpr unsigned kEdmaChannelMask = 4;
IMXRT_DMA_TCD_t &edmaTcd() { return tcd; }
void barrier() {}
}
struct Clock { unsigned value = 0; operator unsigned() { return value++; } } ARM_DWT_CYCCNT;
struct Requests {
  operator unsigned() const {
    // Next major completion disables ERQ after software sets DREQ.
    return (tcd.CSR.value & DMA_TCD_CSR_DREQ) ? 0U : 4U;
  }
} DMA_ERQ;
#include "gpio_stop_under_test.h"
int main() {
  const bool completed = waitForCompleteStopBoundary();
  std::cout << "{\"stop_success\":" << completed
            << ",\"esg_preserved\":" << bool(tcd.CSR.value & DMA_TCD_CSR_ESG) << "}";
}
''')

extract("adc_dma_capture_teensy.cpp",
        ["std::size_t waitForSafePipelineProgress()", "bool servicePendingDmaPair()"],
        "adc_dma_service_under_test.h")
dma = run("dma_error_without_completion", r'''
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wreturn-type"
#define main existing_interrupt_tests_main
#include "adc_dma_interrupt_order_test.cpp"
#undef main
#pragma GCC diagnostic pop
#include <iostream>
int main() {
  DMA_INT = 0;
  DMA_ERR = 2; // ADC1 fails before its next major completion wakeup.
  const bool ok = servicePendingDmaPair();
  std::cout << "{\"service_success\":" << ok << ",\"faulted\":" << g_faulted
            << ",\"dma_errors_recorded\":" << g_ring.errors << "}";
}
''', definitions=["-DTEST_PIPELINE_DEPTH=6"])

trigger = run("failed_arm_cleanup", r'''
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wreturn-type"
#define main existing_trigger_tests_main
#include "adc_trigger_test.cpp"
#undef main
#pragma GCC diagnostic pop
#include <iostream>
int main() {
  FakePlatform platform;
  adc_trigger::Scheduler scheduler{platform};
  assert(scheduler.initialize(true).ready());
  platform.operations.clear();
  platform.arm_ok = false;
  platform.stop_ok = false;
  const bool armed = scheduler.arm();
  const auto calls_before = platform.operations.size();
  platform.stop_ok = true; // Hardware cleanup would now succeed if retried.
  const bool stopped = scheduler.stop();
  std::cout << "{\"arm_success\":" << armed << ",\"stop_success\":" << stopped
            << ",\"cleanup_retry_calls\":" << platform.operations.size() - calls_before
            << ",\"ready_after_failed_cleanup\":" << scheduler.snapshot().ready() << "}";
}
''', sources=["adc_trigger.cpp"])

loss = run("trailing_adc_loss", r'''
#define main existing_dma_ring_tests_main
#include "adc_dma_capture_test.cpp"
#undef main
#include <cassert>
#include "adc_frame_packer.h"
int main() {
  namespace packet = thingdaq::packet;
  namespace v3 = thingdaq::protocol_v3;
  Fixture fixture;
  packet::OwnedPacketBufferStorage storage;
  packet::PacketBufferPipeline pipeline{storage};
  thingdaq::adc_packer::AdcFramePacker packer{fixture.ring};
  auto selected = thingdaq::settings::kBuildDefaults;
  selected[v3::kSettingsStreamMaskOffset] = packet::kAdcStreamMask;
  selected[v3::kSettingsGpioPolicyOffset] = 0;
  selected[v3::kSettingsAdcPolicyOffset] = 0;
  const auto layout = thingdaq::stream_layout::publicV3(selected);
  assert(layout.ok());
  const auto count = layout.layout.streams[0].item_count;
  assert(pipeline.startRun(1, constants::ChecksumAlgorithm::kAdler32,
      packet::kAdcStreamMask, layout.layout) == packet::OperationStatus::kOk);
  assert(packer.startRun(1, constants::ChecksumAlgorithm::kAdler32, pipeline) ==
      thingdaq::adc_packer::OperationStatus::kOk);
  const auto prime = fixture.ring.prime(1, 0, 0, count);
  assert(prime.ok());
  std::array<std::uint8_t, 32> destinations{};
  destinations[0] = prime.active_destination;
  destinations[1] = prime.queued_destination;
  // All eight receive pages fill; two more complete generations hit the sink.
  constexpr unsigned completed_count = board::kAdcDmaRingDepth + 2;
  for (unsigned generation = 0; generation < completed_count; ++generation) {
    const auto result = complete(fixture, 1, generation, destinations[generation], 0);
    assert(result.ok());
    destinations[generation + 2] = result.future_destination;
  }
  std::array<capture::ChannelStopState, 2> stopped{};
  for (auto &channel : stopped) {
    channel.generation = completed_count;
    channel.destination = destinations[completed_count];
    channel.minor_pairs = 0; // No partial STOP tail in this reproduction.
  }
  assert(fixture.ring.stop(stopped).ok());
  const auto drained = packer.service(pipeline, board::kAdcDmaRingDepth);
  assert(!drained.source_error && !drained.pipeline_error);
  packer.stopProduction();
  pipeline.stopProduction();
  const auto raw = fixture.ring.snapshot();
  const auto wire = pipeline.snapshot().sources[0];
  std::cout << "{\"raw_pairs_captured\":" << raw.progress.pairs_captured
            << ",\"raw_pairs_lost\":" << raw.progress.pairs_lost
            << ",\"stop_discarded_pairs\":" << raw.progress.stop_discarded_pairs
            << ",\"wire_items_produced\":" << wire.items_produced
            << ",\"wire_items_dropped\":" << wire.items_dropped
            << ",\"wire_frames_dropped\":" << wire.frames_dropped
            << ",\"dma_errors\":" << raw.progress.dma_error_events
            << ",\"invariant_errors\":" << raw.progress.invariant_errors << "}";
  return failures == 0 ? 0 : 1;
}
''', sources=["adc_dma_capture.cpp", "adc_frame_packer.cpp", "packet_buffer_pipeline.cpp",
              "rle_encoder.cpp", "protocol.cpp", "checksum.cpp"])

results = {"gpio_stop": gpio, "dma_error_without_completion": dma,
           "failed_arm_cleanup": trigger, "trailing_adc_loss": loss}
print(json.dumps(results, indent=2, sort_keys=True))
