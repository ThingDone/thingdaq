#pragma once

#include <array>
#include <cstdint>

#include "board_config.h"

// RT1062 RM chapters 4, 14 and 50. Pure planning only, no MMIO or ownership
// changes. The adapter must hold its leases through readback and teardown.
namespace thingdaq::flexio4 {

inline constexpr auto kLanePins = board::kFlexio4.lane_pins;
inline constexpr unsigned kShifter = board::kFlexio4.shifter;
inline constexpr unsigned kTimer = board::kFlexio4.timer;
inline constexpr unsigned kGateShifter = board::kFlexio4.gate_shifter;
inline constexpr unsigned kSource = board::kFlexio4.dma.dmamux_source;
inline constexpr unsigned kChannel = board::kFlexio4.dma.channel;
static_assert(kChannel == 2 && board::kIrqDmaChannel2 == kChannel);
static_assert([] {
  for (unsigned bit = 0; bit < 4; ++bit)
    if (kLanePins[protocol_v3::kGpio4Map[1][bit]] != protocol_v3::kGpio4Map[0][bit])
      return false;
  return true;
}());

struct Request {
  std::uint32_t hz = 0;
  std::array<unsigned, 4> pins = kLanePins;  // FlexIO order, not wire order
  unsigned width = 4;
  bool simultaneous = true;
  bool internal_clock = true;
  bool direct_dma = true;
  unsigned shifter = kShifter, timer = kTimer;
  unsigned source = kSource, channel = kChannel;
};

// Unknown availability fails closed. Pad lease includes SPI and LED users.
// DMA leases cover inactive owners too, including the IRQ shared with DMA18.
struct Resources {
  bool bare = false, pads_free = false, flexio2_exclusive = false;
  bool flexio3_exclusive = false;
  bool channel_free = false, tcd_free = false, irq_free = false;
  bool source65_free = false;
  std::uint32_t param = 0, ctrl = 0, shiftsden = 0, timstat = 0;
  std::uint32_t shiftstat = 0, shifterr = 0, shiftsien = 0, shifteien = 0, timien = 0;
  std::uint32_t ipg_hz = 0, pll_usb1 = 0, ccsr = 0;
  std::uint32_t cscmr2 = 0, cs1cdr = 0, ccgr7 = 0;
};

inline constexpr std::uint32_t kPllHz = 480000000;
inline constexpr std::uint32_t kSelectorMask = 3U << 19;
inline constexpr std::uint32_t kDividerMask = (7U << 9) | (7U << 25);
inline constexpr std::uint32_t kPllRequired = 0x80003040U;  // LOCK, ENABLE, POWER, USB
inline constexpr std::uint32_t kPllForbidden = (1U << 16) | (1U << 1);  // BYPASS, DIV_SELECT

// Keep the register model's rejection text out of the aligned DTCM data bank.
namespace reason {
#if defined(__IMXRT1062__)
#define THINGDAQ_FLEXIO_REASON(name) \
  inline constexpr char name[] __attribute__((section(".progmem.flexio4.reasons"))) = #name
#else
#define THINGDAQ_FLEXIO_REASON(name) inline constexpr char name[] = #name
#endif
THINGDAQ_FLEXIO_REASON(unplanned);
THINGDAQ_FLEXIO_REASON(pin_map);
THINGDAQ_FLEXIO_REASON(parallel_width);
THINGDAQ_FLEXIO_REASON(external_clock);
THINGDAQ_FLEXIO_REASON(requires_direct_dma);
THINGDAQ_FLEXIO_REASON(shifter_timer);
THINGDAQ_FLEXIO_REASON(dma_route);
THINGDAQ_FLEXIO_REASON(pads_unavailable);
THINGDAQ_FLEXIO_REASON(flexio_param);
THINGDAQ_FLEXIO_REASON(flexio2_busy);
THINGDAQ_FLEXIO_REASON(stale_or_interrupt);
THINGDAQ_FLEXIO_REASON(dma_busy);
THINGDAQ_FLEXIO_REASON(shared_request_busy);
THINGDAQ_FLEXIO_REASON(unverified_clock);
THINGDAQ_FLEXIO_REASON(no_exact_divider);
THINGDAQ_FLEXIO_REASON(shared_clock_busy);
#undef THINGDAQ_FLEXIO_REASON
}  // namespace reason

struct Plan {
  const char *rejection = reason::unplanned;
  std::uint32_t cscmr2 = 0, cs1cdr = 0, timcmp = 0;
  bool change_root = false;
  constexpr bool ok() const { return rejection == nullptr; }

  // Running image. ALT4 + SION. No output, external trigger, chaining or start/stop bits.
  static constexpr unsigned mux = 0x14, shiftctl = (kTimer << 24) | 1U;
  static constexpr unsigned shiftcfg = (kLanePins.size() - 1U) << 16;
  // RM 50.3.1.1 and 50.6.1.20–21. A pinless TX on a disabled timer
  // sets SSF0 once. Clearing it stops timer 0 at the next store, never
  // halfway through a word (TIMENA=trigger high, TIMDIS=compare && low).
  static constexpr unsigned gatectl = (board::kFlexio4.disabled_timer << 24) | 2U;
  static constexpr unsigned gateflag = 1U << kGateShifter;
  static constexpr unsigned timctl = ((4U * kGateShifter + 1U) << 24) | (1U << 22) | 1U;
  static constexpr unsigned timcfg = (1U << 24) | (3U << 12) | (2U << 8);
  static constexpr unsigned shiftsden = 1U << kShifter;
  static constexpr unsigned flags = shiftsden | gateflag;
  static constexpr unsigned chcfg = 0x80000000U | kSource;
  static constexpr unsigned source_address = 0x401B0200U + 4U * kShifter;
  static constexpr unsigned bits = ((shiftcfg >> 16) & 31U) + 1U;
  static_assert(bits == 4);
  static constexpr unsigned shifts = 32U / bits;

  constexpr unsigned rootHz() const {
    if (!ok()) return 0;
    return kPllHz / (((cs1cdr >> 9) & 7U) + 1U) / (((cs1cdr >> 25) & 7U) + 1U);
  }
  constexpr unsigned halfPeriod() const { return (timcmp & 255U) + 1U; }
  constexpr unsigned sampleHz() const { return rootHz() / (2U * halfPeriod()); }
  // SSF3 must be cleared strictly before the next store, in root cycles.
  constexpr unsigned serviceCycles() const {
    return ok() ? ((timcmp >> 8) + 1U) * halfPeriod() : 0U;
  }
};

#if THINGDAQ_FLEXIO4 && defined(__IMXRT1062__)
__attribute__((section(".flashmem.flexio4.plan"), noinline, noipa))
#endif
constexpr Plan plan(const Request &q, const Resources &r) {
  for (unsigned i = 0; i < kLanePins.size(); ++i)
    if (q.pins[i] != kLanePins[i]) return {reason::pin_map};
  if (q.width != Plan::bits || !q.simultaneous) return {reason::parallel_width};
  if (!q.internal_clock) return {reason::external_clock};
  if (!q.direct_dma) return {reason::requires_direct_dma};
  if (q.shifter != kShifter || q.timer != kTimer) return {reason::shifter_timer};
  if (q.source != kSource || q.channel != kChannel) return {reason::dma_route};
  if (!r.bare || !r.pads_free) return {reason::pads_unavailable};
  if (r.param != 0x02200808U) return {reason::flexio_param};
  if (!r.flexio2_exclusive || (r.ctrl & 7U)) return {reason::flexio2_busy};
  if (((r.shiftstat | r.shifterr | r.shiftsien | r.shifteien) & Plan::flags) ||
      ((r.timien | r.timstat) & (1U << kTimer))) return {reason::stale_or_interrupt};
  if (!r.channel_free || !r.tcd_free || !r.irq_free) return {reason::dma_busy};
  if (!r.source65_free || (r.shiftsden & (0xCU | Plan::gateflag))) return {reason::shared_request_busy};
  if (r.ipg_hz != 150000000U || (r.ccsr & 1U) ||
      (r.pll_usb1 & (kPllRequired | kPllForbidden)) != kPllRequired)
    return {reason::unverified_clock};

  // Never change the PLLs or PFDs. Prefer the current root, then the
  // fastest exact root within the run-mode limit. Test before dividing.
  if (!q.hz || kPllHz % q.hz) return {reason::no_exact_divider};
  const unsigned total = kPllHz / q.hz;
  Plan best{reason::no_exact_divider};
  for (unsigned pre = 1; pre <= 8; ++pre) {
    for (unsigned post = 1; post <= 8; ++post) {
      const unsigned div = pre * post;
      if (kPllHz > 120000000ULL * div || total % (2U * div)) continue;
      const unsigned half = total / (2U * div);
      if (half > 256U) continue;
      const auto sel = r.cscmr2 | kSelectorMask;
      const auto clk = (r.cs1cdr & ~kDividerMask) | ((pre - 1U) << 9) |
                       ((post - 1U) << 25);
      const bool change = sel != r.cscmr2 || clk != r.cs1cdr;
      Plan candidate{nullptr, sel, clk, ((2U * Plan::shifts - 1U) << 8) | (half - 1U),
                     change};
      if (!change) return candidate;
      if (!best.ok() || candidate.rootHz() > best.rootHz()) best = candidate;
    }
  }
  if (best.ok() && (!r.flexio3_exclusive || (r.ccgr7 & (3U << 12))))
    return {reason::shared_clock_busy};
  return best;
}

}  // namespace thingdaq::flexio4
