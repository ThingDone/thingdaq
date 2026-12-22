#pragma once

#include "dma_capture.h"
#if THINGDAQ_FLEXIO4
#include "flexio_capture.h"
#endif

namespace fake_imxrt {
inline volatile std::uint32_t mux[24]{}, pad[24]{};
inline volatile std::uint32_t gpr26{}, gpr27{}, psr1{}, psr2{};
}  // namespace fake_imxrt

#define IOMUXC_GPR_GPR26 fake_imxrt::gpr26
#define IOMUXC_GPR_GPR27 fake_imxrt::gpr27
#define GPIO1_PSR fake_imxrt::psr1
#define GPIO2_PSR fake_imxrt::psr2
#define CORE_PIN6_CONFIG fake_imxrt::mux[6]
#define CORE_PIN7_CONFIG fake_imxrt::mux[7]
#define CORE_PIN8_CONFIG fake_imxrt::mux[8]
#define CORE_PIN9_CONFIG fake_imxrt::mux[9]
#define CORE_PIN10_CONFIG fake_imxrt::mux[10]
#define CORE_PIN11_CONFIG fake_imxrt::mux[11]
#define CORE_PIN12_CONFIG fake_imxrt::mux[12]
#define CORE_PIN13_CONFIG fake_imxrt::mux[13]
#define CORE_PIN16_CONFIG fake_imxrt::mux[16]
#define CORE_PIN17_CONFIG fake_imxrt::mux[17]
#define CORE_PIN18_CONFIG fake_imxrt::mux[18]
#define CORE_PIN19_CONFIG fake_imxrt::mux[19]
#define CORE_PIN20_CONFIG fake_imxrt::mux[20]
#define CORE_PIN21_CONFIG fake_imxrt::mux[21]
#define CORE_PIN22_CONFIG fake_imxrt::mux[22]
#define CORE_PIN23_CONFIG fake_imxrt::mux[23]
#define CORE_PIN6_PADCONFIG fake_imxrt::pad[6]
#define CORE_PIN7_PADCONFIG fake_imxrt::pad[7]
#define CORE_PIN8_PADCONFIG fake_imxrt::pad[8]
#define CORE_PIN9_PADCONFIG fake_imxrt::pad[9]
#define CORE_PIN10_PADCONFIG fake_imxrt::pad[10]
#define CORE_PIN11_PADCONFIG fake_imxrt::pad[11]
#define CORE_PIN12_PADCONFIG fake_imxrt::pad[12]
#define CORE_PIN13_PADCONFIG fake_imxrt::pad[13]
#define CORE_PIN16_PADCONFIG fake_imxrt::pad[16]
#define CORE_PIN17_PADCONFIG fake_imxrt::pad[17]
#define CORE_PIN18_PADCONFIG fake_imxrt::pad[18]
#define CORE_PIN19_PADCONFIG fake_imxrt::pad[19]
#define CORE_PIN20_PADCONFIG fake_imxrt::pad[20]
#define CORE_PIN21_PADCONFIG fake_imxrt::pad[21]
#define CORE_PIN22_PADCONFIG fake_imxrt::pad[22]
#define CORE_PIN23_PADCONFIG fake_imxrt::pad[23]

#include "gpio_raw_capture_teensy.cpp"
#include "gpio_dual_bank_capture_teensy.cpp"

namespace thingdaq::benchmark {
Buffer &teensyOcramBuffer() {
  static Buffer workspace{};
  return workspace;
}
}  // namespace thingdaq::benchmark
