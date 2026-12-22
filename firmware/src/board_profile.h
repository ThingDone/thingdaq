#pragma once

#include <cstddef>
#include <cstdint>

#include "generated/protocol_v3_constants.h"
#include "input_experiment_profile.h"

#ifndef THINGDAQ_EXPERIMENTAL_COMPOSITE_RATES
#define THINGDAQ_EXPERIMENTAL_COMPOSITE_RATES 0
#endif

#ifndef THINGDAQ_GPIO8_INDEX
#define THINGDAQ_GPIO8_INDEX 0
#endif
#ifndef THINGDAQ_GPIO4_PACKED
#define THINGDAQ_GPIO4_PACKED 0
#endif
#ifndef THINGDAQ_FLEXIO4
#define THINGDAQ_FLEXIO4 0
#endif
#if THINGDAQ_FLEXIO4 && (THINGDAQ_FLEXIO4 != 1 || !THINGDAQ_GPIO4_PACKED || \
    !defined(THINGDAQ_CARRIER_REV_C) || THINGDAQ_CARRIER_REV_C || THINGDAQ_REQUIRE_REV_C)
#error "FlexIO2 capture requires the bare packed GPIO4 experiment"
#endif
#if THINGDAQ_GPIO4_PACKED && !THINGDAQ_GPIO8_INDEX
#error "Packed GPIO4 requires indexed rate pages"
#endif
#if THINGDAQ_GPIO8_INDEX && !THINGDAQ_EXPERIMENTAL_COMPOSITE_RATES
#error "Indexed GPIO8 requires experimental Composite rates"
#endif

#if THINGDAQ_EXPERIMENTAL_COMPOSITE_RATES
static_assert(thingdaq::input_experiment::kCpuHz == 600000000U &&
              !thingdaq::input_experiment::kEqualRates,
              "Composite rate pages require the 600 MHz clock and native PIT ratios");
#if defined(__IMXRT1062__) && !defined(USB_THINGDAQ_COMPOSITE)
#error "Experimental rate pages require composite USB on target"
#endif
#endif

namespace thingdaq::board_profile {

// Typed views of the generated Flash tables, not a second clock/rate policy.
// Compile-time bounds are sufficient here; untrusted wire bytes still pass
// through protocol's length/reserved-field validators.
template <std::size_t Offset, std::size_t Width, std::size_t N>
constexpr std::uint32_t field(const std::uint8_t (&bytes)[N]) {
  static_assert(Width <= 4U && Offset + Width <= N);
  std::uint32_t value = 0U;
  for (std::size_t i = 0U; i < Width; ++i)
    value |= static_cast<std::uint32_t>(bytes[Offset + i]) << (8U * i);
  return value;
}

struct Cpu {
  protocol_v3::CpuProfile id{};
  std::uint32_t cpu_hz = 0U;
  std::uint32_t ipg_hz = 0U;
  std::uint32_t adc_hz = 0U;
  std::uint32_t pit_hz = 0U;
  std::uint32_t timestamp_hz = 0U;

  constexpr bool valid() const { return cpu_hz != 0U; }
};

constexpr Cpu cpuFor(protocol_v3::CpuProfile id) {
  using namespace protocol_v3;
  for (const auto& bytes : kCpuProfiles) {
    if (bytes[kCpuProfileInfoCpuProfileOffset] == static_cast<std::uint8_t>(id)) {
      return {id, field<kCpuProfileInfoCpuClockHzOffset, 4U>(bytes),
              field<kCpuProfileInfoIpgClockHzOffset, 4U>(bytes),
              field<kCpuProfileInfoAdcClockHzOffset, 4U>(bytes),
              field<kCpuProfileInfoPitClockHzOffset, 4U>(bytes),
              field<kCpuProfileInfoTimestampHzOffset, 4U>(bytes)};
    }
  }
  return {};
}

constexpr std::uint8_t cpuIdForHz(std::uint32_t hz) {
  for (const auto& bytes : protocol_v3::kCpuProfiles) {
    const auto id = static_cast<protocol_v3::CpuProfile>(bytes[0]);
    if (cpuFor(id).cpu_hz == hz) return bytes[0];
  }
  return 0U;
}

constexpr bool flexOnly(std::uint8_t id) {
#if THINGDAQ_FLEXIO4
  for (const auto &row : protocol_v3::kFlexio4RateProfiles)
    if (row[0] == id) return true;
#else
  (void)id;
#endif
  return false;
}

constexpr bool indexed(std::uint8_t id) {
  return flexOnly(id) || (THINGDAQ_GPIO8_INDEX && id == protocol_v3::kIndexedRateProfiles[0][0]);
}

struct Rate {
  protocol_v3::RateProfile id{};
  std::uint32_t adc_pair_hz = 0U;
  std::uint32_t gpio_hz = 0U;
  std::uint16_t adc_period_ticks = 0U;
  std::uint16_t gpio_period_ticks = 0U;
  std::uint16_t adc1_phase_ticks = 0U;

  constexpr bool valid() const { return adc_pair_hz != 0U; }
  // The packet pipeline advances in wire position units. The indexed page
  // has no integral timestamp period, and advances one unit per snapshot.
  constexpr std::uint16_t gpioPositionStep() const {
    return indexed(static_cast<std::uint8_t>(id)) ? 1U : gpio_period_ticks;
  }
};

using RateRecord = std::uint8_t[protocol_v3::kRateProfileInfoPayloadSize];

constexpr const RateRecord* rateRecordFor(std::uint8_t id) {
  using namespace protocol_v3;
#if THINGDAQ_FLEXIO4
  for (const auto &row : kFlexio4RateProfiles)
    if (row[0] == id) return &row;
#endif
  if (indexed(id)) return &kIndexedRateProfiles[0];
  if (kRateProfiles[0][kRateProfileInfoRateProfileOffset] == id)
    return &kRateProfiles[0];
#if THINGDAQ_EXPERIMENTAL_COMPOSITE_RATES
  for (const auto& bytes : kExperimentalRateProfiles)
    if (bytes[kRateProfileInfoRateProfileOffset] == id) return &bytes;
#endif
  return nullptr;
}

#if defined(__IMXRT1062__) && THINGDAQ_GPIO8_INDEX
__attribute__((section(".flashmem.board.rate_lookup"), noinline, noipa))
#endif
constexpr Rate rateFor(protocol_v3::RateProfile id) {
  using namespace protocol_v3;
  const auto* record = rateRecordFor(static_cast<std::uint8_t>(id));
  if (!record) return {};
  const auto& bytes = *record;
  return {id, field<kRateProfileInfoAdcPairRateHzOffset, 4U>(bytes),
          field<kRateProfileInfoGpioSampleRateHzOffset, 4U>(bytes),
          static_cast<std::uint16_t>(field<kRateProfileInfoAdcPairPeriodTicksOffset, 2U>(bytes)),
          static_cast<std::uint16_t>(field<kRateProfileInfoGpioSamplePeriodTicksOffset, 2U>(bytes)),
          static_cast<std::uint16_t>(field<kRateProfileInfoAdc1PhaseTicksOffset, 2U>(bytes))};
}

// Keep experimental clocks and historical v2 rates out of public selection.
static_assert(cpuIdForHz(528000000U) == 0U);
static_assert(cpuFor(protocol_v3::CpuProfile::kCpu600mhz).timestamp_hz == 8000000U);
static_assert(cpuFor(protocol_v3::CpuProfile::kCpu450mhz).timestamp_hz == 8000000U);
static_assert(rateFor(protocol_v3::RateProfile::kAdc1mhzGpio1mhz).adc_pair_hz == 1000000U);

}  // namespace thingdaq::board_profile
