#pragma once

#include <cstdint>

// RT1060 eDMA word-7 coherency rule shared by the ADC and GPIO models.
constexpr std::uint16_t DMA_TCD_CSR_DREQ = 8;
constexpr std::uint16_t DMA_TCD_CSR_ESG = 16;
constexpr std::uint16_t DMA_TCD_CSR_DONE = 128;
inline unsigned csr_writes = 0;
struct Csr {
  std::uint16_t value = DMA_TCD_CSR_ESG | 2;
  operator std::uint16_t() const { return value; }
  void operator=(std::uint16_t next) {
    ++csr_writes;
    // Hardware checks the prior DONE, not just the value being written.
    if (value & DMA_TCD_CSR_DONE)
      next = static_cast<std::uint16_t>(next & ~DMA_TCD_CSR_ESG);
    value = next;
  }
};
