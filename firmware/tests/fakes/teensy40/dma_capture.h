#pragma once

#include <core_pins.h>
#include <imxrt.h>

// Only the target adapters in this translation unit issue ARM barriers.
asm(".macro dsb\n.endm");
inline void arm_dcache_delete(void *, std::uint32_t) {}
inline void arm_dcache_flush(void *, std::uint32_t) {}
inline void arm_dcache_flush_delete(void *, std::uint32_t) {}

namespace fake_imxrt {
inline volatile std::uint32_t dma_err{}, dma_int{}, dma_hrs{}, adc_gc[2]{};

// Model single-channel write commands, including their effect on sticky flags.
struct ChannelCommand {
  volatile std::uint32_t &bits;
  volatile std::uint8_t &command;
  bool enable;
  std::uint32_t ignored_mask{};
  std::array<unsigned, 32> writes{};
  void operator=(std::uint8_t channel) {
    ++writes.at(channel);
    command = channel;
    const auto mask = std::uint32_t{1} << channel;
    if (ignored_mask & mask) return;
    if (enable) bits |= mask;
    else bits &= ~mask;
  }
};
inline ChannelCommand set_request{dma_erq, dma_serq, true};
inline ChannelCommand clear_request{dma_erq, dma_cerq, false};
inline ChannelCommand clear_interrupt{dma_int, dma_cint, false};
inline ChannelCommand clear_error{dma_err, dma_cerr, false};
}  // namespace fake_imxrt

#undef DMA_SERQ
#undef DMA_CERQ
#undef DMA_CINT
#undef DMA_CERR
#define DMA_SERQ fake_imxrt::set_request
#define DMA_CERQ fake_imxrt::clear_request
#define DMA_CINT fake_imxrt::clear_interrupt
#define DMA_CERR fake_imxrt::clear_error
#define DMA_ERR fake_imxrt::dma_err
#define DMA_INT fake_imxrt::dma_int
#define DMA_HRS fake_imxrt::dma_hrs
inline std::uint32_t DMA_CR{};
#define DMA_CR_ACTIVE (1U << 31U)
#define DMA_CR_EMLM (1U << 7U)
#define IMXRT_ADC1_ADDRESS 0x400C4000
#define IMXRT_ADC2_ADDRESS 0x400C8000
#define DMA_TCD_NBYTES_SMLOE (1U << 31U)
#define DMA_TCD_NBYTES_MLOFFYES_MLOFF(n) (((n) & 0xFFFFFU) << 10U)
#define DMA_TCD_NBYTES_MLOFFYES_NBYTES(n) ((n) & 0x3FFU)
#define DMA_TCD_ATTR_SSIZE(n) ((n) << 8U)
#define DMA_TCD_ATTR_DSIZE(n) (n)
#define DMA_TCD_CSR_ESG 16U
#define DMA_TCD_CSR_INTMAJOR 2U
#define DMA_TCD_CSR_DREQ 8U
#define DMA_TCD_CSR_ACTIVE 64U
#define DMA_TCD_CSR_DONE 128U
#define DMAMUX_SOURCE_ADC_ETC 23U
#define ADC1_GC fake_imxrt::adc_gc[0]
#define ADC2_GC fake_imxrt::adc_gc[1]
#define ADC1_R0 IMXRT_ADC1.R0
#define ADC2_R0 IMXRT_ADC2.R0
