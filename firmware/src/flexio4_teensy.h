#pragma once

#include "flexio4_receive.h"
#include "gpio_dma_route_teensy.h"

#if THINGDAQ_FLEXIO4 && defined(ARDUINO_TEENSY40) && defined(__IMXRT1062__)

#if !defined(THINGDAQ_HOST_REGISTER_TEST)
extern "C" void unused_interrupt_vector();
extern "C" std::uint16_t dma_channel_allocated_mask;
static_assert(IMXRT_FLEXIO2_ADDRESS + offsetof(IMXRT_FLEXIO_t, SHIFTBUF[3]) ==
              thingdaq::flexio4::Plan::source_address);
static_assert(DMAMUX_SOURCE_FLEXIO2_REQUEST2 == thingdaq::flexio4::kSource &&
              DMAMUX_SOURCE_FLEXIO2_REQUEST3 == thingdaq::flexio4::kSource);
#endif

namespace thingdaq::flexio4 {

inline constexpr auto kGate = CCM_CCGR3_FLEXIO2(CCM_CCGR_ON);
inline constexpr auto kDmaGate = gpio_dma_route::kDmaGateMask;
inline constexpr auto kMask = gpio_dma_route::kEdmaChannelMask;
inline constexpr auto kPeer = board::kFlexio4.shared_irq_channel;
inline constexpr auto kIrqMask = kMask | (1U << kPeer);
inline constexpr auto kReserved = kMask | gpio_dma_route::kAuxEdmaChannelMask |
    (1U << board::kAdcConverterConfigurations[0].edma_channel) |
    (1U << board::kAdcConverterConfigurations[1].edma_channel);
inline constexpr auto kDrive = IOMUXC_PAD_DSE(7U) | (1U << 11);  // DSE, ODE
inline constexpr auto kWords = settings::kGpio4Samples / Plan::shifts;
static_assert(kWords * Plan::shifts == settings::kGpio4Samples &&
              kWords * sizeof(std::uint32_t) % board::kCacheLineBytes == 0);

inline std::uint32_t sampleHz(protocol_v2::RateProfile profile) {
  const auto id = static_cast<std::uint8_t>(profile);
  for (const auto &row : protocol_v3::kFlexio4Clocks) {
    if (row[0] == id && board_profile::packedPage(id))
      return board_profile::rateFor(static_cast<protocol_v3::RateProfile>(id)).gpio_hz;
  }
  return 0;
}

inline auto &port() { return IMXRT_FLEXIO2_S; }
inline auto *source() { return &port().SHIFTBUF[kShifter]; }

// The board registry owns these pads in the bare experiment. Refuse a
// peripheral mux (including SPI) or either GPIO alias driving a lane.
inline decltype(&CORE_PIN10_CONFIG) const mux[] = {
    &CORE_PIN10_CONFIG, &CORE_PIN12_CONFIG, &CORE_PIN11_CONFIG, &CORE_PIN13_CONFIG};
inline decltype(&CORE_PIN10_PADCONFIG) const pad[] = {
    &CORE_PIN10_PADCONFIG, &CORE_PIN12_PADCONFIG, &CORE_PIN11_PADCONFIG, &CORE_PIN13_PADCONFIG};

inline bool padsFree() {
  if ((GPIO7_GDIR | GPIO2_GDIR) & board::kGpio4Mask) return false;
  for (auto reg : mux)
    if ((*reg & 15U) != 5U) return false;
  return true;
}

inline bool vectorFree() {
  if (NVIC_IS_ENABLED(IRQ_DMA_CH2) || NVIC_IS_PENDING(IRQ_DMA_CH2) ||
      NVIC_IS_ACTIVE(IRQ_DMA_CH2)) return false;
#if defined(THINGDAQ_HOST_REGISTER_TEST)
  return !fake_imxrt::interrupt_vectors[IRQ_DMA_CH2];
#else
  return _VectorsRam[board::kArmExceptionVectorCount + kChannel] == unused_interrupt_vector;
#endif
}

inline bool tcdFree(unsigned ch) {
  const auto &t = IMXRT_DMA_TCD[ch];
  return !t.SADDR && !t.DADDR && !t.CSR && !t.CITER_ELINKNO &&
         !t.BITER_ELINKNO && !t.DLASTSGA && !t.ATTR && !t.NBYTES_MLNO &&
         !t.SOFF && !t.SLAST && !t.DOFF;
}

inline bool slotFree() {
  for (unsigned ch = 0; ch < board::kEdmaChannelCount; ++ch) {
    const auto cfg = (&DMAMUX_CHCFG0)[ch];
    if ((cfg & 127U) == kSource || ((kIrqMask & (1U << ch)) && cfg)) return false;
  }
  return true;
}

// Read only after enabling both register gates. FLEXEN starts all timers
// and shifters, so even a stopped, configured neighbor excludes this route.
__attribute__((section(".flashmem.flexio4.snapshot"), noinline, noipa))
inline Resources snapshot() {
  auto &f = port();
  Resources r{};
  r.bare = !THINGDAQ_CARRIER_REV_C;
  r.pads_free = padsFree();
  r.flexio2_exclusive = !(f.SHIFTSDEN | f.SHIFTSIEN | f.SHIFTEIEN | f.TIMIEN);
  for (unsigned i = 0; i < 8; ++i)
    if (f.SHIFTCTL[i] || f.TIMCTL[i]) r.flexio2_exclusive = false;
  r.flexio3_exclusive = !(CCM_CCGR7 & CCM_CCGR7_FLEXIO3(CCM_CCGR_ON));
  r.channel_free = !((DMA_ERQ | DMA_HRS | DMA_INT | DMA_ERR | DMA_EEI) & kIrqMask) &&
                   !(dma_channel_allocated_mask & kReserved) &&
                   !((DMA_ERQ | DMA_HRS) & kReserved);
  r.tcd_free = tcdFree(kChannel) && tcdFree(kPeer);
  r.irq_free = vectorFree();
  r.source65_free = slotFree();
  r.param = f.PARAM;
  r.ctrl = f.CTRL;
  r.shiftsden = f.SHIFTSDEN;
  r.shiftstat = f.SHIFTSTAT;
  r.timstat = f.TIMSTAT;
  r.shifterr = f.SHIFTERR;
  r.shiftsien = f.SHIFTSIEN;
  r.shifteien = f.SHIFTEIEN;
  r.timien = f.TIMIEN;
  r.ipg_hz = F_BUS_ACTUAL;
  r.pll_usb1 = CCM_ANALOG_PLL_USB1;
  r.ccsr = CCM_CCSR;
  r.cscmr2 = CCM_CSCMR2;
  r.cs1cdr = CCM_CS1CDR;
  r.ccgr7 = CCM_CCGR7;
  return r;
}

// Serialize admission and vector/storage claims under the same interrupt
// guard. The two gates are also needed to inspect an idle peripheral.
struct Route {
  Plan image{};
  std::uint32_t gate{}, dma_gate{}, sel{}, div{}, ctrl{}, shiftcfg{}, gatecfg{}, timcfg{}, cmp{};
  std::uint32_t old_mux[4]{}, old_pad[4]{};
  std::uint8_t priority[4]{}, irq_priority{};

  void restoreGates() const {
    CCM_CCGR3 = (CCM_CCGR3 & ~kGate) | gate;
    CCM_CCGR5 = (CCM_CCGR5 & ~kDmaGate) | dma_gate;
    gpio_dma_route::barrier();
  }

  void setRoot(std::uint32_t selector, std::uint32_t divider) const {
    if (CCM_CCGR7 & CCM_CCGR7_FLEXIO3(CCM_CCGR_ON)) return;
    CCM_CCGR3 &= ~kGate;
    gpio_dma_route::barrier();
    if (CCM_CCGR3 & kGate) return;
    CCM_CS1CDR = (CCM_CS1CDR & ~kDividerMask) | (divider & kDividerMask);
    CCM_CSCMR2 = (CCM_CSCMR2 & ~kSelectorMask) | (selector & kSelectorMask);
    gpio_dma_route::barrier();
    CCM_CCGR3 |= kGate;
    gpio_dma_route::barrier();
  }

  __attribute__((section(".flashmem.flexio4.claim"), noinline, noipa))
  bool claim(const Request &request) {
    gate = CCM_CCGR3 & kGate;
    dma_gate = CCM_CCGR5 & kDmaGate;
    CCM_CCGR3 |= kGate;
    CCM_CCGR5 |= kDmaGate;
    gpio_dma_route::barrier();
    if ((CCM_CCGR3 & kGate) != kGate || (CCM_CCGR5 & kDmaGate) != kDmaGate) {
      restoreGates();
      return false;
    }
    const auto r = snapshot();
    image = plan(request, r);
    if (!image.ok()) {
      restoreGates();
      return false;
    }
    sel = r.cscmr2;
    div = r.cs1cdr;
    ctrl = r.ctrl;
    gatecfg = port().SHIFTCFG[kGateShifter];
    shiftcfg = port().SHIFTCFG[kShifter];
    timcfg = port().TIMCFG[kTimer];
    cmp = port().TIMCMP[kTimer];
    priority[0] = DMA_DCHPRI0;
    priority[1] = DMA_DCHPRI1;
    priority[2] = DMA_DCHPRI2;
    priority[3] = DMA_DCHPRI3;
    irq_priority = NVIC_GET_PRIORITY(IRQ_DMA_CH2);
    for (unsigned i = 0; i < 4; ++i) {
      old_mux[i] = *mux[i];
      old_pad[i] = *pad[i];
    }
    dma_channel_allocated_mask |= kMask;
    return true;
  }

  void releaseClaim() const {
    dma_channel_allocated_mask &= static_cast<std::uint16_t>(~kMask);
    restoreGates();
  }

  bool clockValid() const {
    return (CCM_CCGR3 & kGate) == kGate && (CCM_CCGR5 & kDmaGate) == kDmaGate &&
           (CCM_CSCMR2 & kSelectorMask) == (image.cscmr2 & kSelectorMask) &&
           (CCM_CS1CDR & kDividerMask) == (image.cs1cdr & kDividerMask) &&
           !(CCM_CCSR & 1U) && F_BUS_ACTUAL == 150000000U &&
           (CCM_ANALOG_PLL_USB1 & (kPllRequired | kPllForbidden)) == kPllRequired;
  }

  __attribute__((section(".flashmem.flexio4.configure"), noinline, noipa))
  bool configureStopped() const {
    if (image.change_root) setRoot(image.cscmr2, image.cs1cdr);
    if (!clockValid()) return false;
    auto &f = port();
    f.SHIFTCFG[kGateShifter] = 0;
    f.SHIFTCTL[kGateShifter] = Plan::gatectl;
    f.SHIFTCFG[kShifter] = Plan::shiftcfg;
    f.SHIFTCTL[kShifter] = Plan::shiftctl;
    f.TIMCFG[kTimer] = Plan::timcfg;
    f.TIMCMP[kTimer] = image.timcmp;
    f.TIMCTL[kTimer] = Plan::timctl;
    gpio_dma_route::barrier();
    if (f.SHIFTCTL[kGateShifter] != Plan::gatectl || f.SHIFTCFG[kGateShifter] ||
        f.CTRL != ctrl || f.SHIFTSDEN || f.SHIFTCTL[kShifter] != Plan::shiftctl ||
        f.SHIFTCFG[kShifter] != Plan::shiftcfg || f.TIMCTL[kTimer] != Plan::timctl ||
        f.TIMCFG[kTimer] != Plan::timcfg || f.TIMCMP[kTimer] != image.timcmp) return false;
    for (unsigned i = 0; i < 4; ++i) {
      *pad[i] = old_pad[i] & ~kDrive;
      *mux[i] = Plan::mux;
    }
    gpio_dma_route::barrier();
    for (unsigned i = 0; i < 4; ++i)
      if (*mux[i] != Plan::mux || *pad[i] != (old_pad[i] & ~kDrive)) return false;
    return !((GPIO2_GDIR | GPIO7_GDIR) & board::kGpio4Mask);
  }

  __attribute__((section(".flashmem.flexio4.run"), noinline, noipa))
  bool run() const {
    auto &f = port();
    if (!clockValid() || f.CTRL != ctrl || f.SHIFTSDEN ||
        ((f.SHIFTSTAT | f.SHIFTERR) & Plan::shiftsden)) return false;
    f.SHIFTSDEN = Plan::shiftsden;
    gpio_dma_route::barrier();
    if (f.SHIFTSDEN != Plan::shiftsden) return false;
    f.CTRL = ctrl | 1U;
    gpio_dma_route::barrier();
    return f.CTRL == (ctrl | 1U) && (f.SHIFTSTAT & Plan::gateflag);
  }

  // Drop the internal enable, leaving RX DMA live for the final compare.
  // TIMSTAT may race the W1C of SSF0. Even if the first compare saw the
  // old trigger, allow a full additional word after gate readback. At
  // 600 MHz each volatile poll costs at least one CPU cycle. Bound both
  // loops independently of interrupts and of a running cycle counter.
  __attribute__((section(".flashmem.flexio4.finish"), noinline, noipa))
  bool finishWord() const {
    auto &f = port();
    constexpr unsigned compare = 1U << kTimer;
    if (!clockValid() || !(f.SHIFTSTAT & Plan::gateflag) ||
        f.TIMCTL[kTimer] != Plan::timctl || f.TIMCFG[kTimer] != Plan::timcfg ||
        f.TIMCMP[kTimer] != image.timcmp || f.SHIFTSDEN != Plan::shiftsden ||
        !(DMA_ERQ & kMask)) return false;
    auto *const before = gpio_dma_route::edmaTcd().DADDR;
    f.TIMSTAT = compare;
    f.SHIFTSTAT = Plan::gateflag;
    gpio_dma_route::barrier();
    if (f.SHIFTSTAT & Plan::gateflag) return false;
    const auto settle = 2U * Plan::shifts * (input_experiment::kCpuHz / image.sampleHz() + 1U);
    for (unsigned i = 0; i < settle; ++i)
      if (f.SHIFTERR & Plan::flags) return false;
    for (unsigned i = 0; i < 1024; ++i) {
      if ((f.TIMSTAT & compare) && !(f.SHIFTSTAT & Plan::flags) &&
          !((DMA_HRS | DMA_ERR) & kMask) &&
          !(gpio_dma_route::edmaTcd().CSR & DMA_TCD_CSR_ACTIVE))
        return gpio_dma_route::edmaTcd().DADDR != before;
    }
    return false;
  }

  void stopRequests() const {
    port().CTRL = ctrl;
    port().SHIFTSDEN = 0;
    gpio_dma_route::barrier();
    gpio_dma_route::disableEdmaRequest();
    gpio_dma_route::barrier();
  }

  // Only after the channel, timer and request line have all read idle.
  __attribute__((section(".flashmem.flexio4.release"), noinline, noipa))
  void release() const {
    auto &f = port();
    f.TIMCTL[kTimer] = 0;
    f.SHIFTCTL[kShifter] = 0;
    f.SHIFTCTL[kGateShifter] = 0;
    f.SHIFTCFG[kGateShifter] = gatecfg;
    f.SHIFTCFG[kShifter] = shiftcfg;
    f.TIMCFG[kTimer] = timcfg;
    f.TIMCMP[kTimer] = cmp;
    f.SHIFTSTAT = Plan::flags;
    f.SHIFTERR = Plan::flags;
    f.TIMSTAT = 1U << kTimer;
    for (unsigned i = 0; i < 4; ++i) {
      *mux[i] = old_mux[i];
      *pad[i] = old_pad[i];
    }
    DMA_DCHPRI0 = priority[0];
    DMA_DCHPRI1 = priority[1];
    DMA_DCHPRI2 = priority[2];
    DMA_DCHPRI3 = priority[3];
    NVIC_SET_PRIORITY(IRQ_DMA_CH2, irq_priority);
    if (image.change_root) setRoot(sel, div);
    releaseClaim();
  }
};

}  // namespace thingdaq::flexio4
#endif
