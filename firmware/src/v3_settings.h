#pragma once

#include <array>
#include <cstddef>
#include <cstdint>

#include "board_profile.h"
#include "input_experiment_profile.h"

namespace thingdaq::settings {

// Wire-sized values avoid padding, heap storage and a second metadata table.
// Public decoded payload is cache-line aligned and leaves room for the prefix
// in every existing 4096-byte packet page. Shared by metadata and acquisition.
inline constexpr std::uint32_t kDecodedPayloadBytes = protocol_v3::kFirmwarePageBytes;
inline constexpr std::uint32_t kRawFrameBytes = kDecodedPayloadBytes +
    protocol_v3::kHeaderSize + protocol_v3::kDataPrefixBytes + protocol_v3::kTrailerSize;

static_assert(kDecodedPayloadBytes <= protocol_v3::kMaxLogicalPayloadBytes &&
              kRawFrameBytes == kDecodedPayloadBytes + protocol_v3::kFrameOverheadBytes &&
              kRawFrameBytes <= protocol_v3::kPacketStorageBytes);

inline constexpr auto kGpio4Capability = THINGDAQ_FLEXIO4 ? protocol_v3::kFlexio4Profile[0][0] : protocol_v3::kGpio4Profile[0][0];
inline constexpr auto kGpio4Samples = board_profile::field<1, 2>(protocol_v3::kGpio4Profile[0]);
constexpr std::uint32_t gpio4Bytes(std::uint32_t count) {
  return count / 2U + count % 2U;
}
static_assert(kGpio4Samples == kDecodedPayloadBytes &&
              gpio4Bytes(kGpio4Samples) == board_profile::field<3, 2>(protocol_v3::kGpio4Profile[0]));

using Record = std::array<std::uint8_t, protocol_v3::kSettingsPayloadSize>;
using Clocks =
    std::array<std::uint8_t, protocol_v3::kCpuProfileInfoPayloadSize>;

template <std::size_t N>
constexpr std::array<std::uint8_t, N> record(const std::uint8_t (&bytes)[N]) {
  std::array<std::uint8_t, N> result{};
  for (std::size_t i = 0U; i < N; ++i) result[i] = bytes[i];
  return result;
}

inline constexpr auto kBoardDefaults = record(protocol_v3::kDefaultSettings[0]);
inline constexpr std::uint8_t kBuildCpuProfile =
    board_profile::cpuIdForHz(input_experiment::kCpuHz);

using Tuple = std::uint8_t[protocol_v3::kSettingsPayloadSize];
struct TupleTable {
  const Tuple* rows;
  std::size_t count;
  constexpr const Tuple* begin() const { return rows; }
  constexpr const Tuple* end() const { return rows + count; }
};
constexpr TupleTable tuplesFor(std::uint8_t rate_id) {
  using namespace protocol_v3;
  if (!board_profile::rateRecordFor(rate_id))
    return {kSelectableConfigurations, 0U};
#if THINGDAQ_EXPERIMENTAL_COMPOSITE_RATES
#if THINGDAQ_GPIO4_PACKED
  if (board_profile::packedPage(rate_id)) {
    constexpr auto n = std::size(kIndexedWithPacked) / 3U;
    if (rate_id == 6) return {kGpio8WithPacked, n * (2 + THINGDAQ_GPIO8_RLE)};
    if (rate_id == 7)
      return {kIndexedWithPacked + (THINGDAQ_GPIO8_INDEX ? 0 : n),
              n * (1 + THINGDAQ_GPIO8_INDEX + THINGDAQ_GPIO12_RLE)};
    return {kFlexio4Configurations + (rate_id - 8) * n, n};
  }
#endif
#if THINGDAQ_GPIO8_RLE
  if (rate_id == kGpio8Configurations[0][kSettingsRateProfileOffset])
    return {kGpio8Configurations, std::size(kGpio8Configurations)};
#endif
  if (board_profile::indexed(rate_id)) {
    constexpr auto sources = std::size(kIndexedConfigurations) / 2U;
    return {kIndexedConfigurations + (THINGDAQ_GPIO8_INDEX ? 0U : sources),
            sources * (THINGDAQ_GPIO8_INDEX + THINGDAQ_GPIO12_RLE)};
  }
  if (rate_id != kBoardDefaults[kSettingsRateProfileOffset])
    return {kExperimentalConfigurations, std::size(kExperimentalConfigurations)};
#endif
  return {kSelectableConfigurations, std::size(kSelectableConfigurations)};
}

// Hardware GPIO8 at 4 MS/s failed shared-clock checks alongside ADC.
// Match the complete mode independently of the two codec selections.
constexpr bool hardwareAdcGpio8At4MHz(const std::uint8_t* value) {
  using namespace protocol_v3;
  constexpr auto combined = static_cast<std::uint8_t>(StreamMask::kAdc) |
                            static_cast<std::uint8_t>(StreamMask::kGpio);
  return value[kSettingsRateProfileOffset] ==
             static_cast<std::uint8_t>(RateProfile::kAdc1mhzGpio4mhz) &&
         value[kSettingsSourceOffset] == static_cast<std::uint8_t>(Source::kHardware) &&
         value[kSettingsStreamMaskOffset] == combined &&
         value[kSettingsGpioWidthBitsOffset] == 8U;
}

constexpr bool boardSupports(const Record& value) {
#if THINGDAQ_EXPERIMENTAL_COMPOSITE_RATES
  if (hardwareAdcGpio8At4MHz(value.data())) return false;
#endif
  for (const auto& bytes : tuplesFor(value[protocol_v3::kSettingsRateProfileOffset])) {
    bool equal = true;
    for (std::size_t i = 0U; i < value.size(); ++i)
      if (bytes[i] != value[i]) equal = false;
    if (equal) return true;
  }
  return false;
}

constexpr Record defaultsFor(protocol_v3::CpuProfile profile) {
  auto value = kBoardDefaults;
  value[protocol_v3::kSettingsCpuProfileOffset] =
      static_cast<std::uint8_t>(profile);
  if (boardSupports(value)) return value;
  // Preserve the board's default stream/source/width/rates when this CPU
  // supports only RAW. Exact membership still decides whether it is usable.
  value[protocol_v3::kSettingsGpioPolicyOffset] =
      static_cast<std::uint8_t>(protocol_v3::GpioPolicy::kRaw);
  value[protocol_v3::kSettingsAdcPolicyOffset] =
      static_cast<std::uint8_t>(protocol_v3::AdcPolicy::kRaw);
  return boardSupports(value) ? value : Record{};
}

constexpr Record buildDefaults() {
  return defaultsFor(static_cast<protocol_v3::CpuProfile>(kBuildCpuProfile));
}
inline constexpr auto kBuildDefaults = buildDefaults();

constexpr Clocks clocksFor(std::uint8_t profile) {
  for (const auto& bytes : protocol_v3::kCpuProfiles) {
    if (bytes[protocol_v3::kCpuProfileInfoCpuProfileOffset] == profile)
      return record(bytes);
  }
  return {};
}

struct Applied {
  Record settings = kBuildDefaults;
  Clocks clocks = clocksFor(kBuildCpuProfile);
};

// Apply synchronously while acquisition is quiescent and return actual readback.
// On failure or mismatch, ControlState reapplies the previous complete record
// and verifies restoration before allowing START or settings/clock reports.
// This seam does not establish physical qualification.
class Application {
 public:
  virtual ~Application() = default;
  virtual Record defaults() const = 0;
  virtual bool supports(const Record& candidate) const = 0;
  virtual bool apply(const Record& candidate, Applied& readback) = 0;
};

// Current production adapter changes software acquisition selections only.
// Clocks are build-fixed; no runtime clock selection or hardware writes occur.
// The normal build uses 600 MHz throughout; CONFIGURE cannot change CPU speed.
// Applied::clocks is compiled metadata, not independent clock-register readback.
class FixedBuildApplication final : public Application {
 public:
  Record defaults() const override { return kBuildDefaults; }
  // Discovery and stopped configuration only. Keep the tuple scan out of ITCM
  // and prevent apply() from inlining a duplicate copy.
#if defined(__IMXRT1062__)
  __attribute__((section(".flashmem.settings.supports"), noinline, noipa))
#endif
  bool supports(const Record& candidate) const override {
    return kBuildCpuProfile != 0U && boardSupports(candidate) &&
           candidate[protocol_v3::kSettingsCpuProfileOffset] ==
               kBuildCpuProfile;
  }
#if defined(__IMXRT1062__)
  __attribute__((section(".flashmem.settings.apply"), noinline, noipa))
#endif
  bool apply(const Record& candidate, Applied& readback) override {
    if (!supports(candidate)) return false;
    readback = {candidate, clocksFor(kBuildCpuProfile)};
    return true;
  }
};
// Emit the virtual adapter and its lookup literals once on the target.
#if defined(__IMXRT1062__) && !defined(THINGDAQ_HOST_REGISTER_TEST)
extern FixedBuildApplication kFixedBuildApplication;
#else
inline FixedBuildApplication kFixedBuildApplication{};
#endif

static_assert(sizeof(Record) == 20U && sizeof(Clocks) == 24U);
static_assert(sizeof(Applied) == 44U);
static_assert(sizeof(protocol_v3::kSelectableConfigurations) / sizeof(Record) <=
              protocol_v3::kMaxConfigurationTuples);

}  // namespace thingdaq::settings
