#if THINGDAQ_PATTERN
#include "pattern_teensy.h"
#include "pattern_engine.h"
#include "gpio_dma_route_teensy.h"
#include "interrupt_vectors_teensy.h"

#define PATTERN_FLASH __attribute__((section(".flashmem.pattern"), noinline, noipa))
namespace thingdaq::pattern {
namespace route = gpio_dma_route;
namespace {
constexpr Byte channel = board::kAuxGpioEdmaChannel;
constexpr Word request = 1U << channel;
constexpr Index lane = XBARA_CTRL_EDGE1(3) | XBARA_CTRL_DEN1 | XBARA_CTRL_IEN1;
constexpr Index enabled = XBARA_CTRL_EDGE1(1) | XBARA_CTRL_DEN1;
constexpr Index terminal = DMA_TCD_CSR_DREQ | DMA_TCD_CSR_INTMAJOR;
constexpr Index linked = DMA_TCD_CSR_ESG | DMA_TCD_CSR_INTMAJOR;
static_assert(channel == 3 && board::kAuxGpioDmamuxSource == 31 &&
              board::kAuxGpioXbarOutput == 1 && board::kXbarPitTrigger1Input == 57);
interrupts::VectorLease vector{IRQ_DMA_CH3};

PATTERN_FLASH bool prioritiesValid() {
  // DCHPRI bytes are reversed within each word. Both groups must be
  // permutations, including disabled channels. GPIO8 already set 2,1,0,3.
  if ((DMA_DCHPRI0 & 15) != 2 || (DMA_DCHPRI1 & 15) != 1 ||
      (DMA_DCHPRI2 & 15) || (DMA_DCHPRI3 & 15) != 3) return false;
  for (unsigned group = 0; group < 32; group += 16) {
    Word used = 0;
    for (unsigned i = group; i < group + 16; ++i) {
#if defined(THINGDAQ_HOST_REGISTER_TEST)
      const auto priority = fake_imxrt::dma_dchpri[i];
#else
      const auto priority = *reinterpret_cast<volatile Byte*>(
          reinterpret_cast<std::uintptr_t>(&DMA_DCHPRI3) + (i ^ 3U));
#endif
      used |= 1U << (priority & 15);
    }
    if (used != 65535) return false;
  }
  return true;
}

PATTERN_FLASH void configure(IMXRT_DMA_TCD_t& t, Byte slot, Index count) {
  t.SADDR = dmaStorage().samples[slot].data;
  t.SOFF = 4;
  t.ATTR = DMA_TCD_ATTR_SSIZE(2) | DMA_TCD_ATTR_DSIZE(2);
  t.NBYTES_MLNO = 4;
  t.SLAST = 0;
  t.DADDR = &GPIO1_DR_TOGGLE;
  t.DOFF = 0;
  t.CITER_ELINKNO = count;
  t.DLASTSGA = 0;
  t.CSR = terminal;
  t.BITER_ELINKNO = count;
}

PATTERN_FLASH bool refill() {
  auto& e = cpu().engine;
  interrupts::Guard lock;
  const Index count = e.reserve();
  if (!count) return false;
  const auto tag = e.generation;
  const Byte slot = e.tail;
  lock.release();
  auto& samples = dmaStorage().samples[slot];
  auto& t = dmaStorage().descriptors[slot];
  e.cursor.expandInto(store().program(), samples, count);
  configure(t, slot, count);
  arm_dcache_flush(&samples, sizeof(samples));
  arm_dcache_flush(&t, sizeof(t));
  route::barrier();
  interrupts::Guard publish;
  return e.publish(tag);
}

// Memory descriptors always terminate with DREQ. Only a live TCD can
// acquire a successor, and only while far from its last transfer.
PATTERN_FLASH void linkNext() {
  auto& e = cpu().engine;
  auto& t = route::auxEdmaTcd();
  cpu().linkedFirst = e.emitted;
  cpu().linkedGeneration = e.generation;
  if (!e.ready || t.CITER_ELINKNO < 32 || (t.CSR & DMA_TCD_CSR_DONE)) return;
  const Byte next = (e.head + 1) % depth;
  const auto& b = e.blocks[next];
  if (b.owner != Ownership::Ready || b.generation != e.generation ||
      b.first != e.emitted + e.blocks[e.head].size) return;
  t.DLASTSGA = static_cast<std::int32_t>(
      reinterpret_cast<std::uintptr_t>(&dmaStorage().descriptors[next]));
  route::barrier();
  t.CSR = linked;
  route::barrier();
}

PATTERN_FLASH Index partial() {
  auto& e = cpu().engine;
  const auto& t = route::auxEdmaTcd();
  const auto size = e.blocks[e.head].size;
  if (!e.generation || e.completion || e.blocks[e.head].owner != Ownership::Active)
    return 0;
  const auto headRemaining = t.CITER_ELINKNO;
  if (DMA_INT & request) {
    // DMA can roll over between the CITER and interrupt reads even with
    // IRQs masked. Only use a post-interrupt sample for the successor.
    const auto remaining = t.CITER_ELINKNO;
    const auto next = (e.head + 1) % depth;
    const auto& b = e.blocks[next];
    if (b.owner == Ownership::Ready && b.generation == e.generation &&
        b.first == e.emitted + size && remaining <= b.size) {
      if (!(t.CSR & DMA_TCD_CSR_DONE)) return size + b.size - remaining;
      // CITER reloads on DONE. Identify which descriptor actually finished.
      if (t.SADDR == dmaStorage().samples[next].data + b.size) return size + b.size;
    }
    return size;
  }
  if (t.CSR & DMA_TCD_CSR_DONE) return size;
  return headRemaining <= size ? size - headRemaining : 0;
}

PATTERN_FLASH void major() {
  if (!(DMA_INT & request)) return;
  DMA_CINT = channel;
  route::barrier();
  auto& c = cpu();
  auto& e = c.engine;
  if (!c.routed || !e.generation || e.completion) return;
  // A pending major still retires on DMA error. Never link more work on fault.
  if (DMA_ERR & request) e.fault = 2;
  auto& t = route::auxEdmaTcd();
  // A terminal block can finish before a foreground refill publishes.
  // A late publication must never resurrect a channel which already stopped.
  const bool terminalHead = (t.CSR & DMA_TCD_CSR_DONE) &&
      reinterpret_cast<std::uintptr_t>(t.SADDR) ==
          reinterpret_cast<std::uintptr_t>(dmaStorage().samples[e.head].data + e.blocks[e.head].size);
  if (!e.advance(c.linkedGeneration, c.linkedFirst, terminalHead)) {
    e.fault = 2;
  } else if (!terminalHead && e.blocks[e.head].owner == Ownership::Active) {
    // The very short final descriptor can already be DONE at IRQ entry.
    const auto first = reinterpret_cast<std::uintptr_t>(dmaStorage().samples[e.head].data);
    const auto address = reinterpret_cast<std::uintptr_t>(t.SADDR);
    const auto size = e.blocks[e.head].size;
    if (address < first || address > first + size * 4U || t.BITER_ELINKNO != size ||
        t.DADDR != &GPIO1_DR_TOGGLE) {
      e.fault = 2;
    } else if (t.CSR & DMA_TCD_CSR_DONE) {
      DMA_CINT = channel;
      if (!e.advance(e.generation, e.emitted, true)) e.fault = 2;
    } else if (!e.fault) {
      linkNext();
    }
  }
  if (e.fault) IMXRT_PIT_CHANNELS[0].TCTRL = 0;
  route::barrier();
}
}  // namespace

Store& store() { return cpu().programs; }
PATTERN_FLASH void resetProgress() { cpu().engine = Engine{}; }

PATTERN_FLASH bool prepare() {
  if (store().phase != Phase::kArmed) return true;
  auto& c = cpu();
  auto& e = c.engine;
  TeensyPins pins;
  if (c.routed || !pins.ready() || pins.direction() != 255 ||
      pins.latch() != store().program().idle || !prioritiesValid() ||
      IMXRT_PIT_CHANNELS[0].TCTRL || (XBARA1_CTRL0 & lane) ||
      (DMA_ERQ & request) || (*route::auxDmamuxChannelRegister() & DMAMUX_CHCFG_ENBL) ||
      (route::auxEdmaTcd().CSR & DMA_TCD_CSR_ACTIVE) || !vector.available()) return false;
  e.prepare(store().program());
  for (Byte i = 0; i < depth && refill(); ++i) {}
  interrupts::Guard guard;
  if (usb::vendor::recoveryPending() || !usb::vendor::bulkActive() ||
      !e.activate() || !vector.claim(major)) return false;
  c.routed = true;
  c.savedSelection = XBARA1_SEL0 >> 8;
  XBARA1_SEL0 = board::replaceXbarSelection(XBARA1_SEL0, 1, board::kXbarPitTrigger1Input);
  XBARA1_CTRL0 = (XBARA1_CTRL0 & ~(lane | XBARA_CTRL_STS0)) | XBARA_CTRL_STS1 | enabled;
  DMA_CINT = channel;
  DMA_CERR = channel;
  DMA_CDNE = channel;
  auto& t = route::auxEdmaTcd();
  configure(t, 0, e.blocks[0].size);
  linkNext();
  NVIC_SET_PRIORITY(IRQ_DMA_CH3, board::kAuxGpioEdmaIrqPriority);
  NVIC_CLEAR_PENDING(IRQ_DMA_CH3);
  NVIC_ENABLE_IRQ(IRQ_DMA_CH3);
  *route::auxDmamuxChannelRegister() = route::kAuxDmamuxConfiguration;
  DMA_SERQ = channel;
  route::barrier();
  store().phase = Phase::kPlaying;
  return (DMA_ERQ & request) && !(DMA_ERR & request) &&
      *route::auxDmamuxChannelRegister() == route::kAuxDmamuxConfiguration &&
      (XBARA1_CTRL0 & lane) == enabled && (XBARA1_SEL0 >> 8) == board::kXbarPitTrigger1Input &&
      t.CSR == (e.ready ? linked : terminal) && t.CITER_ELINKNO == e.blocks[0].size &&
      t.SADDR == dmaStorage().samples[0].data && t.DADDR == &GPIO1_DR_TOGGLE;
}

PATTERN_FLASH bool stop(Byte reason) {
  auto& c = cpu();
  if (!c.routed) {
    if (store().phase == Phase::kArmed) {
      c.engine.stop(0, TeensyPins{}.latch(), reason);
      store().phase = reason ? Phase::kFault : Phase::kHeld;
    }
    return true;
  }
  interrupts::Guard guard;
  DMA_CERQ = channel;
  *route::auxDmamuxChannelRegister() = 0;
  XBARA1_CTRL0 = (XBARA1_CTRL0 & ~(lane | XBARA_CTRL_STS0)) | XBARA_CTRL_STS1;
  route::barrier();
  auto& t = route::auxEdmaTcd();
  if ((DMA_ERQ & request) || (t.CSR & DMA_TCD_CSR_ACTIVE)) return false;
  major();
  if (DMA_ERR & request) reason = 2;
  if (c.engine.completion && TeensyPins{}.latch() !=
      store().program().state[store().program().size - 1]) reason = 2;
  c.engine.stop(partial(), TeensyPins{}.latch(), reason);
  DMA_CINT = channel;
  DMA_CERR = channel;
  DMA_CDNE = channel;
  XBARA1_SEL0 = board::replaceXbarSelection(XBARA1_SEL0, 1, c.savedSelection);
  vector.release();
  c.routed = false;
  store().phase = c.engine.fault ? Phase::kFault : Phase::kHeld;
  return true;
}

PATTERN_FLASH bool service() {
  if (!cpu().routed) return true;
  auto& e = cpu().engine;
  interrupts::Guard guard;
  if (DMA_ERR & request) e.fault = 2;
  if (e.fault) return false;
  if (e.completion) {
    if (TeensyPins{}.latch() != store().program().state[store().program().size-1])
      e.fault = 2;
    return !e.fault && stop(0);
  }
  guard.release();
  refill();
  return true;
}

PATTERN_FLASH void status(protocol::MutableByteView out) {
  using namespace protocol_v3;
  auto& e = cpu().engine;
  const Count n = e.emitted + partial();
  if (store().generation()) {
    const auto& p = store().program();
    protocol::storeU16(out, kPatternResponseSegmentOffset, Engine::segmentAt(p, n));
    protocol::storeU64(out, kPatternResponsePlaysOffset, n / p.total);
  }
  out.data[kPatternResponseReadyOffset] = e.ready;
  out.data[kPatternResponseFaultOffset] = e.fault;
  protocol::storeU16(out, kPatternResponseLeadOffset, e.scheduled - n);
  protocol::storeU64(out, kPatternResponseScheduledOffset, e.scheduled);
  protocol::storeU64(out, kPatternResponseEmittedOffset, n);
  protocol::storeU64(out, kPatternResponseCompletionOffset, e.completion);
}
}  // namespace thingdaq::pattern
#endif
