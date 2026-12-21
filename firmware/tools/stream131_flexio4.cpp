// Offline FlexIO2 register trace. Emit one JSON object per case.
#include <cstdint>
#include <iostream>

#include "flexio4_plan.h"

namespace {
using namespace thingdaq::flexio4;

constexpr Resources idle() {
  Resources r{};
  r.bare = r.pads_free = r.flexio2_exclusive = r.flexio3_exclusive = true;
  r.channel_free = r.tcd_free = r.irq_free = r.source65_free = true;
  r.param = 0x02200808U;
  r.ipg_hz = 150000000U;
  r.pll_usb1 = 0x80003040U;
  return r;
}

// One decrement per functional clock, starting low. A read at the
// compare boundary is too late to guarantee service of the previous SSF.
struct Receiver {
  unsigned low, high;
  bool rising = true;
  std::uint32_t shift = 0, shiftbuf = 0, shiftstat = 0, shifterr = 0;
  unsigned samples = 0;

  explicit Receiver(const Plan &p) : low(p.timcmp & 255U), high(p.timcmp >> 8) {}

  void tick(const Plan &p, unsigned pins) {
    if (low) {
      --low;
      return;
    }
    low = p.timcmp & 255U;
    if (rising) {
      shift = (shift >> p.bits) | ((pins & 15U) << (32U - p.bits));
      ++samples;
    }
    rising = !rising;
    if (high) {
      --high;
      return;
    }
    high = p.timcmp >> 8;
    if (shiftstat & p.shiftsden) shifterr |= p.shiftsden;
    shiftbuf = shift;
    shiftstat |= p.shiftsden;
  }

  std::uint32_t read() {
    shiftstat &= ~Plan::shiftsden;
    return shiftbuf;
  }
};

void trace(const Plan &p) {
  // D10, D11, D12, D13 walking high, then distinct patterns across reload.
  constexpr unsigned stimulus[] = {1, 2, 4, 8, 0, 15, 5, 10, 12, 3, 7, 11, 13, 14, 6, 9};
  Receiver rx(p), stalled(p);
  unsigned first = 0, last = 0, first_store = 0;
  std::uint32_t word = 0;
  for (unsigned t = 1; t <= 2U * p.serviceCycles(); ++t) {
    const unsigned logical = stimulus[rx.samples % 16];
    unsigned pins = 0;
    for (unsigned i = 0; i < kLanePins.size(); ++i)
      pins |= ((logical >> (kLanePins[i] - 10U)) & 1U) << i;
    const unsigned before = rx.samples;
    rx.tick(p, pins);
    stalled.tick(p, pins);
    if (before != rx.samples) {
      if (!before) first = t;
      last = t;
    }
    if (!first_store && rx.shiftstat) first_store = t;
    if (t == 2U * p.serviceCycles() - 1U) word = rx.read();
  }
  stalled.read();  // Same cycle as the second store. SEF3 remains latched.
  std::cout << R"(,"samples":)" << rx.samples << R"(,"first_cycle":)" << first
            << R"(,"last_cycle":)" << last << R"(,"first_store":)" << first_store
            << R"(,"shiftstat":)" << rx.shiftstat << R"(,"dma_words":[)" << word
            << ',' << rx.read() << R"(],"after_read":)" << rx.shiftstat
            << R"(,"shifterr":)" << rx.shifterr
            << R"(,"stalled_shifterr":)" << stalled.shifterr;
}

void emit(const char *name, Request q, Resources r) {
  const auto p = plan(q, r);
  std::cout << R"({"case":")" << name << R"(","hardware":"UNVERIFIED","requested_hz":)"
            << q.hz;
  if (!p.ok()) {
    std::cout << R"(,"rejection":")" << p.rejection << "\"}\n";
    return;
  }
  std::cout << R"(,"sample_hz":)" << p.sampleHz() << R"(,"root_hz":)" << p.rootHz()
            << R"(,"cscmr2":)" << p.cscmr2 << R"(,"cs1cdr":)" << p.cs1cdr
            << R"(,"change_root":)" << std::boolalpha << p.change_root
            << R"(,"timctl0":)" << p.timctl << R"(,"timcfg0":)" << p.timcfg
            << R"(,"timcmp0":)" << p.timcmp << R"(,"shiftctl3":)" << p.shiftctl
            << R"(,"shiftcfg3":)" << p.shiftcfg << R"(,"shiftsden":)" << p.shiftsden
            << R"(,"chcfg2":)" << p.chcfg << R"(,"dma_address":)" << p.source_address
            << R"(,"pins_lsb_first":[)" << q.pins[0] << ',' << q.pins[1] << ','
            << q.pins[2] << ',' << q.pins[3] << R"(],"mux":)" << p.mux
            << R"(,"first_sample_lsb":0,"shifts_per_request":)" << p.shifts
            << R"(,"service_before_root_cycles":)" << p.serviceCycles();
  trace(p);
  std::cout << "}\n";
}
}  // namespace

int main() {
  for (unsigned mhz : {8U, 12U, 16U, 20U, 24U, 32U})
    emit("matrix", {mhz * 1000000U}, idle());

  // Mutate one input at a time. All cases pass through the target planner.
  const auto probe = [](const char *name, auto mutate) {
    Request q{8000000};
    auto r = idle();
    mutate(q, r);
    emit(name, q, r);
  };
  probe("wrong_order", [](auto &q, auto &) { q.pins = {10, 11, 12, 13}; });
  probe("extra_pins", [](auto &q, auto &) { q.width = 8; });
  probe("masked", [](auto &q, auto &) { q.width = 3; });
  probe("serial", [](auto &q, auto &) { q.simultaneous = false; });
  probe("clock_pin", [](auto &q, auto &) { q.internal_clock = false; });
  probe("poll", [](auto &q, auto &) { q.direct_dma = false; });
  probe("serial_rx", [](auto &q, auto &) { q.shifter = 2; });
  probe("no_dma", [](auto &q, auto &) { q.shifter = 7; });
  probe("bad_timer", [](auto &q, auto &) { q.timer = 8; });
  probe("xbar", [](auto &q, auto &) { q.source = 30; });
  probe("adc_channel", [](auto &q, auto &) { q.channel = 0; });
  probe("rev_c", [](auto &, auto &r) { r.bare = false; });
  probe("spi", [](auto &, auto &r) { r.pads_free = false; });
  probe("wrong_instance", [](auto &, auto &r) { r.param = 0x02100808U; });
  probe("unowned", [](auto &, auto &r) { r.flexio2_exclusive = false; });
  probe("running", [](auto &, auto &r) { r.ctrl = 1; });
  probe("fastacc", [](auto &, auto &r) { r.ctrl = 4; });
  probe("pending", [](auto &, auto &r) { r.shiftstat = 8; });
  probe("loss", [](auto &, auto &r) { r.shifterr = 8; });
  probe("shift_irq", [](auto &, auto &r) { r.shiftsien = 8; });
  probe("error_irq", [](auto &, auto &r) { r.shifteien = 8; });
  probe("timer_irq", [](auto &, auto &r) { r.timien = 1; });
  probe("channel", [](auto &, auto &r) { r.channel_free = false; });
  probe("descriptor", [](auto &, auto &r) { r.tcd_free = false; });
  probe("vector", [](auto &, auto &r) { r.irq_free = false; });
  probe("slot", [](auto &, auto &r) { r.source65_free = false; });
  probe("request2", [](auto &, auto &r) { r.shiftsden = 4; });
  probe("request3", [](auto &, auto &r) { r.shiftsden = 8; });
  probe("ipg", [](auto &, auto &r) { r.ipg_hz = 132000000; });
  probe("unlocked", [](auto &, auto &r) { r.pll_usb1 &= 0x7FFFFFFFU; });
  probe("bypass", [](auto &, auto &r) { r.pll_usb1 |= 1U << 16; });
  probe("pll528", [](auto &, auto &r) { r.pll_usb1 |= 2; });
  probe("test_clock", [](auto &, auto &r) { r.ccsr = 1; });
  probe("flexio3_gate", [](auto &, auto &r) { r.ccgr7 = 3U << 12; });
  probe("flexio3_lease", [](auto &, auto &r) { r.flexio3_exclusive = false; });
  probe("reuse", [](auto &, auto &r) {
    r.flexio3_exclusive = false;
    r.ccgr7 = 3U << 12;
    r.cscmr2 = 0x180012;
    r.cs1cdr = 0x02000405;  // /3 /2, 80 MHz. Keep SAI bits.
  });
  probe("preserve", [](auto &, auto &r) {
    r.cscmr2 = 0x12;
    r.cs1cdr = 5;
  });
  probe("zero", [](auto &q, auto &) { q.hz = 0; });
  probe("near", [](auto &q, auto &) { q.hz = 7999999; });
  probe("max_half", [](auto &q, auto &) { q.hz = 234375; });
  probe("too_slow", [](auto &q, auto &) { q.hz = 10000; });
  probe("overclock", [](auto &q, auto &) { q.hz = 80000000; });
}
