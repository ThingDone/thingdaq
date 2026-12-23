#pragma once

#include "dma_capture.h"

namespace fake_imxrt {
struct W1C : Register32 {
  void operator=(std::uint32_t mask) {
    reset(*this & ~mask);
    recordRegisterWrite(this, mask);
  }
};

// SSF0 rises on TX configuration and its W1C lowers the internal
// trigger. Tests supply the asynchronous final compare and DMA transfer.
struct ShiftStatus : W1C {
  void (*finish)(){};
  void operator=(std::uint32_t mask) {
    W1C::operator=(mask);
    if (mask == 1 && finish) finish();
  }
};

struct ShiftControl : Register32 {
  void operator=(std::uint32_t value);
};

struct RequestEnable : Register32 {
  bool armed{};
  void operator=(std::uint32_t value) {
    if (value) {
      const auto &t = dma_tcd[2];
      armed = dma_erq == 4 && dmamux_chcfg[2] == 0x80000041 &&
              interrupt_enabled[2] && t.DADDR && t.DLASTSGA && t.CITER_ELINKNO == 504;
    }
    Register32::operator=(value);
  }
};

struct Flexio2 {
  Register32 PARAM, CTRL, SHIFTSIEN, SHIFTEIEN, TIMIEN;
  RequestEnable SHIFTSDEN;
  ShiftStatus SHIFTSTAT;
  W1C SHIFTERR, TIMSTAT;
  ShiftControl SHIFTCTL[8];
  Register32 SHIFTCFG[8], TIMCTL[8], TIMCFG[8], TIMCMP[8];
  volatile std::uint32_t SHIFTBUF[8]{};
};
inline Flexio2 flex{};
inline void ShiftControl::operator=(std::uint32_t value) {
  Register32::operator=(value);
  if (this == &flex.SHIFTCTL[0] && value == 0x01000002)
    flex.SHIFTSTAT.reset(flex.SHIFTSTAT | 1U);
}
inline Register32 ccgr3, ccgr7, cscmr2, cs1cdr, ccsr, pll_usb1, dma_eei;
inline bool irq_active{};
}  // namespace fake_imxrt

inline std::uint16_t dma_channel_allocated_mask{};
#define IMXRT_FLEXIO2_S fake_imxrt::flex
#define CCM_CCGR3 fake_imxrt::ccgr3
#define CCM_CCGR7 fake_imxrt::ccgr7
#define CCM_CCGR3_FLEXIO2(n) (n)
#define CCM_CCGR7_FLEXIO3(n) ((n) << 12U)
#define CCM_CSCMR2 fake_imxrt::cscmr2
#define CCM_CS1CDR fake_imxrt::cs1cdr
#define CCM_CCSR fake_imxrt::ccsr
#define CCM_ANALOG_PLL_USB1 fake_imxrt::pll_usb1
#define DMA_EEI fake_imxrt::dma_eei
#define NVIC_GET_PRIORITY(irq) fake_imxrt::interrupt_priorities[(irq)]
#define NVIC_IS_PENDING(irq) fake_imxrt::interrupt_pending[(irq)]
#define NVIC_IS_ACTIVE(irq) fake_imxrt::irq_active
