#pragma once

#include "packet_buffer_pipeline.h"

namespace thingdaq::test {

inline settings::Record rawRunSettings(std::uint8_t streams,
                                       std::uint8_t gpio_width = 8U,
                                       bool fast_gpio = false) {
  namespace v3 = protocol_v3;
  auto value = settings::kBuildDefaults;
  value[v3::kSettingsStreamMaskOffset] = streams;
  value[v3::kSettingsGpioPolicyOffset] = 0U;
  value[v3::kSettingsAdcPolicyOffset] = 0U;
  value[v3::kSettingsAuxBankModeOffset] = gpio_width == 16U ? 1U : 0U;
  value[v3::kSettingsGpioWidthBitsOffset] = gpio_width;
  if (fast_gpio) {
    value[v3::kSettingsRateProfileOffset] =
        static_cast<std::uint8_t>(v3::RateProfile::kAdc1mhzGpio8mhz);
    protocol::storeU32({value.data(), value.size()},
                       v3::kSettingsGpioSampleRateHzOffset, 8000000U);
  }
  return value;
}

}  // namespace thingdaq::test
