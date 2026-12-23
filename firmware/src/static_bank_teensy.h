#pragma once
#include "static_bank.h"
#include "carrier_teensy.h"
#include "vendor_bulk.h"
#include "vendor_session.h"

#if !defined(USB_THINGDAQ_COMPOSITE) || THINGDAQ_CARRIER_REV_C
#error Static bank requires the bare Composite research profile
#endif

namespace thingdaq::outputs {
constexpr Word mask = board::kGpio1PsrCaptureMask;

constexpr Word expand(Byte value) {
  Word result = 0;
  for (unsigned i = 0; i < 8; ++i)
    if (value & (1U << i))
      result |= 1U << board::kAuxGpioMappingsByPackedBit[i].gpio2_bit;
  return result;
}
static_assert(expand(255) == mask);

constexpr Byte pack(Word value) {
  Byte result = 0;
  for (unsigned i = 0; i < 8; ++i)
    if (value & (1U << board::kAuxGpioMappingsByPackedBit[i].gpio2_bit))
      result |= 1U << i;
  return result;
}

struct TeensyPins {
  // The dispatcher also builds a reply on rejection. Unbound images must
  // leave the GPIO registers alone even when collecting status.
  static constexpr bool bound = THINGDAQ_STATIC_SERIAL && THINGDAQ_STATIC_FIXTURE;
  // Per-reply snapshot of Bank::requested for STATUS and RELEASE.
  Byte input_latch = 0;

  bool leased() const {
    return !usb::vendor::recoveryPending() && usb::vendor::bulkActive();
  }
  Byte direction() const { return bound ? pack(GPIO1_GDIR | GPIO6_GDIR) : 0; }
  Byte latch() const {
    return bound && (GPIO1_GDIR & mask) == mask ? pack(GPIO1_DR) : input_latch;
  }
  void clear(Byte bits) { GPIO1_DR_CLEAR = expand(bits); }
  void set(Byte bits) { GPIO1_DR_SET = expand(bits); }
  void toggle(Byte bits) { GPIO1_DR_TOGGLE = expand(bits); }
  void disable() {
    GPIO1_GDIR &= ~mask;
    GPIO6_GDIR &= ~mask;
    __asm__ volatile("dsb" ::: "memory");
  }
  void enable() { GPIO1_GDIR |= mask; }
  bool pads(bool configure) const {
    // Avoid pulling the core's entire pin table into tightly budgeted RAM1.
    volatile Word* const muxes[] = {
        &CORE_PIN16_CONFIG, &CORE_PIN17_CONFIG, &CORE_PIN18_CONFIG, &CORE_PIN19_CONFIG,
        &CORE_PIN20_CONFIG, &CORE_PIN21_CONFIG, &CORE_PIN22_CONFIG, &CORE_PIN23_CONFIG};
    volatile Word* const pads[] = {
        &CORE_PIN16_PADCONFIG, &CORE_PIN17_PADCONFIG, &CORE_PIN18_PADCONFIG, &CORE_PIN19_PADCONFIG,
        &CORE_PIN20_PADCONFIG, &CORE_PIN21_PADCONFIG, &CORE_PIN22_PADCONFIG, &CORE_PIN23_PADCONFIG};
    for (unsigned i = 0; i < 8; ++i) {
      auto* mux = muxes[i];
      auto* pad = pads[i];
      if (configure) {
        *pad = IOMUXC_PAD_DSE(2U);
        *mux = 5U | 0x10U;
      }
      if (*mux != (5U | 0x10U) || *pad != IOMUXC_PAD_DSE(2U)) return false;
    }
    return true;
  }
  bool ready() const {
    return !(GPIO6_GDIR & mask) && !(IOMUXC_GPR_GPR26 & mask) && pads(false);
  }
  bool prepare() {
    if (direction() || !pads(true)) return false;
    IOMUXC_GPR_GPR26 &= ~mask;
    return ready() && !direction();
  }
};
}  // namespace thingdaq::outputs
