#pragma once

#include <array>
#include <cstddef>
#include <cstdint>
#include <limits>

#include "generated/protocol_constants.h"
#include "generated/protocol_v2_constants.h"
#include "rate_profile_table.h"
#include "v3_settings.h"

#if defined(__IMXRT1062__)
#define THINGDAQ_STREAM_LAYOUT_COLD_CODE(section_name) \
  __attribute__((section(section_name), noinline, noipa, used))
#else
#define THINGDAQ_STREAM_LAYOUT_COLD_CODE(section_name)
#endif

namespace thingdaq::stream_layout {

static_assert(protocol_v3::kPacketStorageBytes == protocol_v1::kDataFrameBytes);

// Validate the START-relative half-open interval without wrapping the end.
// A zero tick period is legal only for explicit sample-index records.
constexpr bool validGpioSpan(std::uint8_t page, std::uint32_t hz,
                             std::uint8_t unit, std::uint16_t period,
                             std::uint64_t first, std::uint32_t count) {
  for (const auto& row : protocol_v3::kGpioTimings) {
    if (page != row[0] || unit != row[1] || period != row[2] ||
        hz != board_profile::field<3U, 4U>(row)) continue;
    const auto step = unit == protocol_v3::kUnitSampleIndex ? 1U : period;
    return count && first % step == 0U &&
        count <= (std::numeric_limits<std::uint64_t>::max() - first) / step;
  }
  return false;
}

enum class Status : std::uint8_t {
  kOk,
  kInvalidAuxBankMode,
  kUnsupportedRateProfile,
  kUnsupportedRatePair,
  kInvalidGeneratedContract,
};

enum class Stream : std::uint8_t {
  kAdc = 0U,
  kGpio = 1U,
};

inline constexpr std::size_t kStreamCount = 2U;

struct FrameLayout {
  std::uint32_t item_count = 0U;
  std::uint32_t item_bytes = 0U;
  // On indexed GPIO only, these are sample positions, never 8 MHz ticks.
  std::uint32_t item_period_ticks = 0U;
  std::uint32_t payload_bytes = 0U;
  std::uint32_t frame_bytes = 0U;
  std::uint32_t coverage_ticks = 0U;

  THINGDAQ_STREAM_LAYOUT_COLD_CODE(".flashmem.stream_layout.valid")
  constexpr bool valid() const {
    if (item_count == 0U || item_bytes == 0U ||
        item_period_ticks == 0U) {
      return false;
    }
    const std::uint64_t payload =
        static_cast<std::uint64_t>(item_count) * item_bytes;
    const std::uint64_t coverage =
        static_cast<std::uint64_t>(item_count) * item_period_ticks;
    const std::uint64_t total =
        payload + protocol_v1::kHeaderSize + protocol_v1::kTrailerSize;
    return payload == payload_bytes && coverage == coverage_ticks &&
           total == frame_bytes &&
           frame_bytes <= protocol_v2::kMaxDataFrameBytes;
  }
};

constexpr bool operator==(const FrameLayout &left,
                          const FrameLayout &right) {
  return left.item_count == right.item_count &&
         left.item_bytes == right.item_bytes &&
         left.item_period_ticks == right.item_period_ticks &&
         left.payload_bytes == right.payload_bytes &&
         left.frame_bytes == right.frame_bytes &&
         left.coverage_ticks == right.coverage_ticks;
}

constexpr bool operator!=(const FrameLayout &left,
                          const FrameLayout &right) {
  return !(left == right);
}

struct RunLayout {
  std::array<FrameLayout, kStreamCount> streams{};
  protocol_v2::AuxBankMode aux_bank_mode =
      protocol_v2::AuxBankMode::kDisabled;
  protocol_v2::RateProfile rate_profile =
      protocol_v2::RateProfile::kAdc1mhzGpio4mhz;
  std::uint8_t protocol_version = protocol_v1::kProtocolVersion;
  bool legacy_v2 = false;
  protocol_v3::GpioPolicy gpio_policy = protocol_v3::GpioPolicy::kRaw;
  protocol_v3::AdcPolicy adc_policy = protocol_v3::AdcPolicy::kRaw;

  // Apply identical admission and tail semantics to both arms of the trial.
  constexpr bool gpio8Trial() const {
    return protocol_version == protocol_v3::kProtocolVersion &&
        board_profile::gpio8Trial(static_cast<std::uint8_t>(rate_profile));
  }
  bool packed_gpio4 = false;

  constexpr bool gpio4() const { return THINGDAQ_GPIO4_PACKED && packed_gpio4; }
  // FrameLayout describes decoded samples. Never infer time from this size.
  constexpr std::uint32_t wireBytes(Stream stream, std::uint32_t count) const {
    return gpio4() && stream == Stream::kGpio ? settings::gpio4Bytes(count)
                                             : count * forStream(stream).item_bytes;
  }

  constexpr std::uint32_t prefixBytes() const {
    return protocol_version == protocol_v3::kProtocolVersion
               ? protocol_v3::kDataPrefixBytes : 0U;
  }

  constexpr const FrameLayout &forStream(Stream stream) const {
    const std::size_t index = static_cast<std::size_t>(stream);
    return streams[index < streams.size() ? index : 0U];
  }

  THINGDAQ_STREAM_LAYOUT_COLD_CODE(".flashmem.stream_layout.run_valid")
  constexpr bool valid() const {
    if (packed_gpio4 && (!gpio4() || protocol_version != protocol_v3::kProtocolVersion ||
        aux_bank_mode != protocol_v2::AuxBankMode::kDisabled ||
        gpio_policy != protocol_v3::GpioPolicy::kRaw || adc_policy != protocol_v3::AdcPolicy::kRaw ||
        streams[1].item_count > settings::kGpio4Samples ||
        !board_profile::packedPage(static_cast<std::uint8_t>(rate_profile)))) return false;
    if (protocol_version == protocol_v3::kProtocolVersion) {
      // FrameLayout describes decoded samples. The public wire envelope also
      // carries a prefix; keep it inside the existing packet page.
      const bool input = aux_bank_mode == protocol_v2::AuxBankMode::kInput;
      const auto rate = board_profile::rateFor(static_cast<protocol_v3::RateProfile>(rate_profile));
      return !legacy_v2 && rate.valid() &&
          (static_cast<unsigned>(rate_profile) < 8U || gpio4()) &&
          (input || aux_bank_mode == protocol_v2::AuxBankMode::kDisabled) &&
          (gpio_policy == protocol_v3::GpioPolicy::kRaw ||
           gpio_policy == protocol_v3::GpioPolicy::kRleAuto) &&
          (adc_policy == protocol_v3::AdcPolicy::kRaw ||
           adc_policy == protocol_v3::AdcPolicy::kPack12) &&
          streams[0].valid() && streams[1].valid() &&
          streams[0].item_bytes == 4U && streams[1].item_bytes == (input ? 2U : 1U) &&
          streams[0].item_period_ticks == rate.adc_period_ticks &&
          streams[1].item_period_ticks == rate.gpioPositionStep() &&
          streams[0].frame_bytes <= protocol_v3::kPacketStorageBytes - prefixBytes() &&
          streams[1].frame_bytes <= protocol_v3::kPacketStorageBytes - prefixBytes();
    }
    if (gpio_policy != protocol_v3::GpioPolicy::kRaw ||
        adc_policy != protocol_v3::AdcPolicy::kRaw) return false;
    const std::uint32_t gpio_coverage_multiplier =
        ((!legacy_v2 && input_experiment::kEqualRates) || rate_profile == protocol_v2::RateProfile::kAdc1mhzGpio1mhz) &&
                protocol_version == protocol_v2::kProtocolVersion ? 4U : 1U;
    const std::uint32_t adc_multiplier =
        !legacy_v2 && protocol_version == protocol_v2::kProtocolVersion &&
                aux_bank_mode == protocol_v2::AuxBankMode::kInput
            ? input_experiment::kAdcFrameMultiplier : 1U;
    if (!streams[0].valid() || !streams[1].valid() ||
        streams[0].coverage_ticks * gpio_coverage_multiplier !=
            streams[1].coverage_ticks * adc_multiplier) {
      return false;
    }
    if (protocol_version == protocol_v1::kProtocolVersion) {
      return aux_bank_mode == protocol_v2::AuxBankMode::kDisabled &&
             rate_profile ==
                 protocol_v2::RateProfile::kAdc1mhzGpio4mhz &&
             streams[0].item_count == protocol_v1::kAdcPairsPerFrame &&
             streams[0].item_bytes == protocol_v1::kAdcBytesPerPair &&
             streams[0].item_period_ticks ==
                 protocol_v1::kAdcPairPeriodTicks &&
             streams[0].payload_bytes == protocol_v1::kDataPayloadBytes &&
             streams[0].frame_bytes == protocol_v1::kDataFrameBytes &&
             streams[1].item_count == protocol_v1::kGpioSamplesPerFrame &&
             streams[1].item_bytes == 1U &&
             streams[1].item_period_ticks ==
                 protocol_v1::kGpioSamplePeriodTicks &&
             streams[1].payload_bytes == protocol_v1::kDataPayloadBytes &&
             streams[1].frame_bytes == protocol_v1::kDataFrameBytes;
    }
    if (protocol_version != protocol_v2::kProtocolVersion) {
      return false;
    }

    const protocol_v2::RateProfileTiming *timing = nullptr;
    timing = legacy_v2 ? rate_profile::legacyTimingFor(rate_profile)
                       : rate_profile::timingFor(rate_profile);
    if (timing == nullptr) {
      return false;
    }

    const bool disabled =
        aux_bank_mode == protocol_v2::AuxBankMode::kDisabled;
    const bool input = aux_bank_mode == protocol_v2::AuxBankMode::kInput;
    if (!disabled && !input) {
      return false;
    }
    const std::uint32_t adc_items = static_cast<std::uint32_t>(
        disabled ? protocol_v2::kDisabledAdcPairsPerFrame
                 : (legacy_v2 ? protocol_v2::kInputAdcPairsPerFrame
                              : rate_profile::kInputAdcPairsPerFrame));
    const std::uint32_t gpio_items = static_cast<std::uint32_t>(
        disabled ? protocol_v2::kDisabledGpioSamplesPerFrame
                 : protocol_v2::kInputGpioSamplesPerFrame);
    const std::uint32_t gpio_item_bytes = disabled ? 1U : 2U;
    const std::uint32_t coverage =
        disabled ? timing->disabled_frame_coverage_ticks
                 : timing->input_frame_coverage_ticks;
    return streams[0].item_count == adc_items &&
           streams[0].item_bytes == protocol_v2::kAdcBytesPerPair &&
           streams[0].item_period_ticks ==
               timing->adc_pair_period_ticks &&
           streams[0].coverage_ticks == coverage &&
           streams[1].item_count == gpio_items &&
           streams[1].item_bytes == gpio_item_bytes &&
           streams[1].item_period_ticks ==
               timing->gpio_sample_period_ticks &&
           streams[1].coverage_ticks * adc_multiplier ==
               coverage * gpio_coverage_multiplier &&
           streams[1].payload_bytes == protocol_v2::kDataPayloadBytes;
  }
};

constexpr bool operator==(const RunLayout &left, const RunLayout &right) {
  return left.streams[0] == right.streams[0] &&
         left.streams[1] == right.streams[1] &&
         left.aux_bank_mode == right.aux_bank_mode &&
         left.rate_profile == right.rate_profile &&
         left.protocol_version == right.protocol_version &&
         left.legacy_v2 == right.legacy_v2 && left.packed_gpio4 == right.packed_gpio4 &&
         left.gpio_policy == right.gpio_policy && left.adc_policy == right.adc_policy;
}

constexpr bool operator!=(const RunLayout &left, const RunLayout &right) {
  return !(left == right);
}

struct Result {
  Status status = Status::kInvalidGeneratedContract;
  RunLayout layout{};

  constexpr bool ok() const { return status == Status::kOk; }
};

constexpr FrameLayout makeFrameLayout(std::uint32_t item_count,
                                      std::uint32_t item_bytes,
                                      std::uint32_t period_ticks) {
  FrameLayout result{};
  result.item_count = item_count;
  result.item_bytes = item_bytes;
  result.item_period_ticks = period_ticks;
  const std::uint64_t payload =
      static_cast<std::uint64_t>(item_count) * item_bytes;
  const std::uint64_t coverage =
      static_cast<std::uint64_t>(item_count) * period_ticks;
  const std::uint64_t total =
      payload + protocol_v1::kHeaderSize + protocol_v1::kTrailerSize;
  if (payload > std::numeric_limits<std::uint32_t>::max() ||
      coverage > std::numeric_limits<std::uint32_t>::max() ||
      total > std::numeric_limits<std::uint32_t>::max()) {
    return result;
  }
  result.payload_bytes = static_cast<std::uint32_t>(payload);
  result.coverage_ticks = static_cast<std::uint32_t>(coverage);
  result.frame_bytes = static_cast<std::uint32_t>(total);
  return result;
}

// The acquisition layout owner supplies logical block counts. No codec may
// infer sample counts or time coverage from its encoded length.
#if THINGDAQ_INDEXED_PAGE
THINGDAQ_STREAM_LAYOUT_COLD_CODE(".flashmem.stream_layout.indexed_setup")
#endif
inline Result publicV3(const settings::Record &settings,
                       std::uint32_t adc_pairs, std::uint32_t gpio_samples) {
  Result result{};
  if (!settings::boardSupports(settings)) return result;
  auto &layout = result.layout;
  layout.protocol_version = protocol_v3::kProtocolVersion;
  layout.aux_bank_mode = static_cast<protocol_v2::AuxBankMode>(
      settings[protocol_v3::kSettingsAuxBankModeOffset]);
  const auto rate = board_profile::rateFor(static_cast<protocol_v3::RateProfile>(
      settings[protocol_v3::kSettingsRateProfileOffset]));
  layout.rate_profile = static_cast<protocol_v2::RateProfile>(rate.id);
  layout.gpio_policy = static_cast<protocol_v3::GpioPolicy>(
      settings[protocol_v3::kSettingsGpioPolicyOffset]);
  layout.adc_policy = static_cast<protocol_v3::AdcPolicy>(
      settings[protocol_v3::kSettingsAdcPolicyOffset]);
  layout.streams[0] = makeFrameLayout(adc_pairs, 4U, rate.adc_period_ticks);
  const auto width = settings[protocol_v3::kSettingsGpioWidthBitsOffset];
  layout.packed_gpio4 = width == 4U;
  layout.streams[1] = makeFrameLayout(gpio_samples, width == 16U ? 2U : 1U,
                                      rate.gpioPositionStep());
  result.status = layout.valid() ? Status::kOk : Status::kInvalidGeneratedContract;
  return result;
}

// Cache-line-sized decoded payloads fit the existing 4096-byte packet pages.
// ADC uses the larger block class for both GPIO widths, independent of codecs.
inline constexpr std::uint32_t kV3AdcPairs = settings::kDecodedPayloadBytes / 4U;
inline constexpr std::uint32_t kV3Gpio8Samples = settings::kDecodedPayloadBytes;
inline constexpr std::uint32_t kV3Gpio16Samples = settings::kDecodedPayloadBytes / 2U;
inline Result publicV3(const settings::Record &settings) {
  return publicV3(settings, kV3AdcPairs,
      settings[protocol_v3::kSettingsGpioWidthBitsOffset] == 16U
          ? kV3Gpio16Samples : kV3Gpio8Samples);
}
static_assert(kV3AdcPairs * 4U + protocol_v3::kFrameOverheadBytes <= protocol_v1::kDataFrameBytes);
static_assert(kV3Gpio16Samples * 2U + protocol_v3::kFrameOverheadBytes <= protocol_v1::kDataFrameBytes);

constexpr RunLayout legacy() {
  RunLayout result{};
  result.streams[0] = makeFrameLayout(
      static_cast<std::uint32_t>(protocol_v1::kAdcPairsPerFrame),
      protocol_v1::kAdcBytesPerPair,
      protocol_v1::kAdcPairPeriodTicks);
  result.streams[1] = makeFrameLayout(
      static_cast<std::uint32_t>(protocol_v1::kGpioSamplesPerFrame), 1U,
      protocol_v1::kGpioSamplePeriodTicks);
  result.aux_bank_mode = protocol_v2::AuxBankMode::kDisabled;
  result.rate_profile = protocol_v2::RateProfile::kAdc1mhzGpio4mhz;
  result.protocol_version = protocol_v1::kProtocolVersion;
  return result;
}

constexpr const protocol_v2::RateProfileTiming *timingFor(
    protocol_v2::RateProfile profile) {
  return rate_profile::timingFor(profile);
}

constexpr Result experimental(protocol_v2::AuxBankMode mode,
                              protocol_v2::RateProfile profile,
                              bool legacy_v2 = false) {
  Result result{};
  if (mode != protocol_v2::AuxBankMode::kDisabled &&
      mode != protocol_v2::AuxBankMode::kInput) {
    result.status = Status::kInvalidAuxBankMode;
    return result;
  }
  const protocol_v2::RateProfileTiming *timing = legacy_v2
      ? rate_profile::legacyTimingFor(profile) : timingFor(profile);
  if (timing == nullptr) {
    result.status = Status::kUnsupportedRateProfile;
    return result;
  }

  const bool input = mode == protocol_v2::AuxBankMode::kInput;
  const std::uint32_t adc_items = static_cast<std::uint32_t>(
      input ? (legacy_v2 ? protocol_v2::kInputAdcPairsPerFrame
                        : rate_profile::kInputAdcPairsPerFrame)
            : protocol_v2::kDisabledAdcPairsPerFrame);
  const std::uint32_t gpio_items = static_cast<std::uint32_t>(
      input ? protocol_v2::kInputGpioSamplesPerFrame
            : protocol_v2::kDisabledGpioSamplesPerFrame);
  result.layout.streams[0] = makeFrameLayout(
      adc_items, protocol_v2::kAdcBytesPerPair,
      timing->adc_pair_period_ticks);
  result.layout.streams[1] = makeFrameLayout(
      gpio_items, input ? 2U : 1U, timing->gpio_sample_period_ticks);
  result.layout.aux_bank_mode = mode;
  result.layout.rate_profile = profile;
  result.layout.protocol_version = protocol_v2::kProtocolVersion;
  result.layout.legacy_v2 = legacy_v2;
  result.status = result.layout.valid() ? Status::kOk
                                        : Status::kInvalidGeneratedContract;
  return result;
}

constexpr Result experimentalForRates(protocol_v2::AuxBankMode mode,
                                      std::uint32_t adc_pair_rate_hz,
                                      std::uint32_t gpio_sample_rate_hz) {
  for (const protocol_v2::RateProfileTiming &timing :
       rate_profile::kTimings) {
    if (timing.adc_pair_rate_hz == adc_pair_rate_hz &&
        timing.gpio_sample_rate_hz == gpio_sample_rate_hz) {
      return experimental(mode, timing.profile);
    }
  }
  Result result{};
  result.status = Status::kUnsupportedRatePair;
  return result;
}

static_assert(kStreamCount == 2U);
static_assert(legacy().valid());
static_assert(experimental(protocol_v2::AuxBankMode::kDisabled,
                           protocol_v2::RateProfile::kAdc1mhzGpio4mhz)
                  .ok());
static_assert(experimental(protocol_v2::AuxBankMode::kInput,
                           protocol_v2::RateProfile::kAdc125khzGpio500khz)
                  .ok());
static_assert(experimental(protocol_v2::AuxBankMode::kInput,
                           protocol_v2::RateProfile::kAdc1mhzGpio4mhz)
                  .layout.streams[0]
                  .frame_bytes ==
              protocol_v1::kHeaderSize + protocol_v1::kTrailerSize +
                  protocol_v2::kInputAdcPairsPerFrame *
                      input_experiment::kAdcFrameMultiplier *
                      protocol_v2::kAdcBytesPerPair);

}  // namespace thingdaq::stream_layout

#undef THINGDAQ_STREAM_LAYOUT_COLD_CODE
