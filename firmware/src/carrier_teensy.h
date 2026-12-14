#pragma once

#include "board_config.h"
#include "carrier.h"
#include "interrupt_guard_teensy.h"

#if defined(ARDUINO_TEENSY40) && defined(__IMXRT1062__)

#include <core_pins.h>

namespace thingdaq::carrier {

#if THINGDAQ_CARRIER_REV_C

// Rev C ties both active-low OEs to D4. D5 controls only the upper bank.
static_assert(board::kCarrierOutputEnablePin == 4U &&
              board::kCarrierDirectionPin == 5U);
inline constexpr std::uint32_t kControlMask = CORE_PIN4_BITMASK | CORE_PIN5_BITMASK;

// Selected once in setup(), before the capture adapters or their ISRs run.
// A later control fault must never turn a Rev C capture into a bare one.
using Path = protocol_v3::CarrierPath;
using Probe = protocol_v3::CarrierProbe;
using Fault = protocol_v3::CarrierFault;
inline Path inputPath = Path::kUnavailable;
inline Probe bootProbe = Probe::kClockUnavailable;
inline volatile Fault latchedFault = Fault::kNone;

__attribute__((section(".flashmem.carrier.snapshot"), noinline, noipa))
inline Snapshot snapshot() {
  interrupts::Guard guard;
  return {THINGDAQ_REQUIRE_REV_C ? protocol_v3::CarrierMode::kStrict
                               : protocol_v3::CarrierMode::kAuto,
          inputPath, bootProbe, latchedFault};
}

inline void disableInputs() {
  if (inputPath == Path::kBuffered) CORE_PIN4_PORTSET = CORE_PIN4_BITMASK;
}

inline bool initializeControls() {
  // With both drivers off, check R8 (OE pull-up) and R7 (DIR pull-down)
  // against weak opposing pulls. Restore the original pads on a bare board.
  inputPath = Path::kUnavailable;
  bootProbe = Probe::kClockUnavailable;
  latchedFault = Fault::kNone;
  const std::uint32_t mux4 = CORE_PIN4_CONFIG, mux5 = CORE_PIN5_CONFIG;
  const std::uint32_t pad4 = CORE_PIN4_PADCONFIG, pad5 = CORE_PIN5_PADCONFIG;
  GPIO9_GDIR &= ~kControlMask;
  if ((ARM_DWT_CTRL & ARM_DWT_CTRL_CYCCNTENA) == 0U) return false;
  constexpr auto weak = IOMUXC_PAD_HYS | IOMUXC_PAD_PKE | IOMUXC_PAD_PUE;
  CORE_PIN4_PADCONFIG = weak | IOMUXC_PAD_PUS(0U);
  CORE_PIN5_PADCONFIG = weak | IOMUXC_PAD_PUS(2U);
  CORE_PIN4_CONFIG = 5U | 0x10U;
  CORE_PIN5_CONFIG = 5U | 0x10U;
  bool matched = true;
  for (unsigned pass = 0; matched && pass < 3U; ++pass) {
    delayMicroseconds(1000);
    for (unsigned i = 0; i < 16U; ++i) {
      if ((GPIO9_PSR & kControlMask) != CORE_PIN4_BITMASK) {
        bootProbe = (pass == 0U && i == 0U) ? Probe::kNoMatch : Probe::kUnstable;
        matched = false;
        break;
      }
      delayMicroseconds(12);
    }
  }
  if (!matched) {
    CORE_PIN4_PADCONFIG = pad4;
    CORE_PIN5_PADCONFIG = pad5;
    CORE_PIN4_CONFIG = mux4;
    CORE_PIN5_CONFIG = mux5;
    if (!THINGDAQ_REQUIRE_REV_C) inputPath = Path::kDirect;
    return false;
  }

  // Preload OE high before enabling its driver. D5 always stays an input.
  // External wiring can also produce this pattern.
  bootProbe = Probe::kMatch;
  inputPath = Path::kBuffered;
  CORE_PIN4_PADCONFIG = IOMUXC_PAD_HYS;
  CORE_PIN5_PADCONFIG = IOMUXC_PAD_HYS;
  disableInputs();
  CORE_PIN4_PADCONFIG = IOMUXC_PAD_HYS | IOMUXC_PAD_DSE(2U);
  GPIO9_GDIR |= CORE_PIN4_BITMASK;
  return true;
}

inline bool controlsMatch(std::uint32_t expected) {
  if (latchedFault != Fault::kNone) return false;
  const auto mismatch = (GPIO9_PSR & kControlMask) ^ expected;
  if (mismatch == 0U) return true;
  latchedFault = mismatch == CORE_PIN4_BITMASK ? Fault::kOe
                 : mismatch == CORE_PIN5_BITMASK ? Fault::kDir
                                                : Fault::kOeAndDir;
  // A control changed while driving. Release OE to R8 and disallow
  // another START until reset. Normal STOP actively drives OE high.
  GPIO9_GDIR &= ~CORE_PIN4_BITMASK;
  CORE_PIN4_PADCONFIG = IOMUXC_PAD_HYS;
  return false;
}

inline bool inputsEnabled() {
  return inputPath == Path::kDirect ||
         (inputPath == Path::kBuffered && controlsMatch(0U));
}

// START runs before the first timer trigger. Keep its setup out of ITCM.
__attribute__((section(".flashmem.carrier.enable"), noinline, noipa))
inline bool enableInputs() {
  if (inputPath != Path::kBuffered) return inputPath == Path::kDirect;
  if (latchedFault != Fault::kNone) return false;
  // Both buffers will drive the Teensy even for GPIO8. Check both fast
  // and DMA-visible aliases, and read back OE high and DIR low on GPIO9.
  if (((GPIO7_GDIR | GPIO2_GDIR) & board::kGpio2PsrCaptureMask) != 0U ||
      ((GPIO6_GDIR | GPIO1_GDIR) & board::kGpio1PsrCaptureMask) != 0U ||
      (GPIO9_GDIR & kControlMask) != CORE_PIN4_BITMASK ||
      (ARM_DWT_CTRL & ARM_DWT_CTRL_CYCCNTENA) == 0U ||
      !controlsMatch(CORE_PIN4_BITMASK)) {
    disableInputs();
    return false;
  }
  CORE_PIN4_PADCONFIG = IOMUXC_PAD_HYS | IOMUXC_PAD_DSE(1U);
  CORE_PIN4_PORTCLEAR = CORE_PIN4_BITMASK;
  delayMicroseconds(10);
  for (unsigned i = 0; i < 4U; ++i) {
    if (!inputsEnabled()) return false;
  }
  CORE_PIN4_PADCONFIG = IOMUXC_PAD_HYS | IOMUXC_PAD_DSE(2U);
  delayMicroseconds(1);
  return inputsEnabled();
}

#else

__attribute__((section(".flashmem.carrier.snapshot"), noinline, noipa))
inline Snapshot snapshot() {
  return {protocol_v3::CarrierMode::kBare, protocol_v3::CarrierPath::kDirect,
          protocol_v3::CarrierProbe::kSkipped, protocol_v3::CarrierFault::kNone};
}

inline void disableInputs() {}
inline bool enableInputs() { return true; }
inline bool inputsEnabled() { return true; }

#endif

}  // namespace thingdaq::carrier

#endif
