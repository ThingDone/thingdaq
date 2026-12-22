// Included by the static-bank register peer to share its fake GPIO and lease.
#include <functional>
#include <utility>
#include "gpio_dma_route_teensy.h"

// DMA can advance once during a guarded STATUS read, without running the ISR.
namespace fake_imxrt {
static std::function<void()> onDmaIntRead;
static std::uint32_t readDmaInt() {
  if (onDmaIntRead) std::exchange(onDmaIntRead, nullptr)();
  return dma_int;
}
}
#pragma push_macro("DMA_INT")
#undef DMA_INT
#define DMA_INT fake_imxrt::readDmaInt()
#include "pattern_teensy.cpp"
#pragma pop_macro("DMA_INT")
namespace thingdaq::pattern {
Cpu testCpu{};
Dma testDma{};
Cpu& cpu() { return testCpu; }
Dma& dmaStorage() { return testDma; }

// Independent observer. No board map, cursor, scheduled counts or pack helper.
Word observedMask(Byte value) {
  constexpr unsigned pins[] = {23,22,17,16,26,27,24,25};
  Word bits = 0;
  for (unsigned i=0; i<8; ++i) if (value & (1U << i)) bits |= 1U << pins[i];
  return bits;
}

int trace() {
  using namespace fake_imxrt;
  Count stopAt;
  Word repeat, idle, mode, count, total = 0, duration[1024], values[1024];
  assert(std::cin >> stopAt >> repeat >> idle >> mode >> count);
  assert(count && count <= capacity);
  for (Word i=0; i<count; ++i) {
    assert(std::cin >> duration[i] >> values[i]);
    total += duration[i];
  }
  auto& s = store();
  assert(s.edit({Action::kBegin,Byte(idle),Index(count),1,1,total,repeat}) == Error::kOk);
  for (Word i=0; i<count; ++i)
    assert(s.edit({Action::kAppend,Byte(values[i]),Index(i),2+i,1,duration[i],0}) == Error::kOk);
  assert(s.edit({Action::kCommit,0,0,2+count,1,s.checksum,0}) == Error::kOk);
  Bank bank{};
  TeensyPins pins;
  Admission a{123,123,7,carrier::snapshot()};
  Byte ack[64]{};
  const Command arm{Action::kArm,0,0,1,1,7,0};
  assert(execute(bank,pins,a,arm,true,true,{ack,64}) == Error::kOk);
  for (unsigned i=0;i<32;++i) dma_dchpri[i]=i%16;
  edma_priority::configureReservedChannels(false);
  XBARA1_SEL0=0xaa38;
  constexpr Index peer = XBARA_CTRL_EDGE0(1) | XBARA_CTRL_DEN0;
  XBARA1_CTRL0=peer;
  if (mode==4) dma_dchpri[31]=0;
  if (mode==5) DMA_ERQ=8;
  if (mode==6) open=false;
  if (mode>=4 && mode<=6) {
    assert(!prepare() && !cpu().routed && XBARA1_SEL0==0xaa38);
    assert(stop(3) && s.phase==Phase::kFault);
    std::cout<<"denied";
    return 0;
  }
  assert(prepare() && XBARA1_SEL0==0x3938 && (XBARA1_CTRL0&255)==peer);
  assert(dmamux_chcfg[3]==(DMAMUX_CHCFG_ENBL|31U));
  auto& e=cpu().engine;
  assert(!e.advance(2,0) && !e.advance(1,1));
  auto& t=dma_tcd[3];
  Count tick=0;
  Word segment=0,left=duration[0];
  Word expected[256];
  for (unsigned i=0;i<256;++i) expected[i]=observedMask(i);
  Count digest=14695981039346656037ULL;
  IMXRT_PIT_CHANNELS[0].TCTRL=1;
  auto transfer = [&](Count until) {
    const auto* src=static_cast<const volatile Word*>(t.SADDR);
    assert(t.DADDR==&GPIO1_DR_TOGGLE && t.SOFF==4 && t.DOFF==0 && t.NBYTES_MLNO==4);
    assert(t.CITER_ELINKNO);
    const Index n=Index(std::min<Count>(t.CITER_ELINKNO,until-tick));
    for (unsigned i=0;i<n;++i) {
      GPIO1_DR_TOGGLE=src[i];
      assert((dr & 0x0fc30000U)==expected[values[segment]]);
      assert((dr & ~0x0fc30000U)==0x10000002U);
      digest=(digest ^ values[segment])*1099511628211ULL;
      if (!--left) {
        segment=(segment+1)%count;
        left=duration[segment];
      }
    }
    tick+=n;
    t.SADDR=src+n;
    t.CITER_ELINKNO-=n;
    if (t.CITER_ELINKNO) return false;
    if (t.CSR & DMA_TCD_CSR_ESG) {
      auto& next=testDma.descriptors[(e.head+1)%depth];
      assert(Word(t.DLASTSGA)==Word(reinterpret_cast<std::uintptr_t>(&next)));
      t=next;
    } else {
      assert(t.CSR & DMA_TCD_CSR_DREQ);
      DMA_ERQ &= ~8U;
      t.CSR |= DMA_TCD_CSR_DONE;
      t.CITER_ELINKNO=t.BITER_ELINKNO;
    }
    DMA_INT |= 8;
    return true;
  };
  if (mode==11) {
    auto progress = [&]() {
      interrupts::Guard guard;
      const Command status{Action::kStatus,0,0,0,0,0,0};
      assert(execute(bank,pins,a,status,false,true,{ack,64})==Error::kOk);
      Count emitted{};
      assert(protocol::loadU64({ack,64},protocol_v3::kPatternResponseEmittedOffset,emitted));
      return emitted;
    };
    assert(stopAt==1024 && !transfer(stopAt-1));
    assert(t.CITER_ELINKNO==1 && (t.CSR & DMA_TCD_CSR_ESG) && !(DMA_INT & 8));
    const auto before=progress();
    onDmaIntRead=[&]() {
      assert(!interrupts_enabled);
      assert(transfer(stopAt));
    };
    const auto during=progress();
    assert(!onDmaIntRead && tick==stopAt && (DMA_INT & 8));
    const auto after=progress();
    std::cerr<<before<<" "<<during<<" "<<after<<std::endl;
  }
  while (tick<stopAt && (DMA_ERQ & 8)) {
    if (!transfer(stopAt)) break;
    // Defer all major IRQs until STOP, including a terminal successor.
    if (mode==9 || mode==10) continue;
    if (mode==7 && (DMA_ERQ & 8)) continue;
    if (mode==8 && tick==stopAt) break;
    interrupt_vectors[3]();
    if (mode!=1) assert(service());
  }
  if (mode==2 || mode==10) { DMA_ERR|=8; assert(!service()); }
  if (mode==9 || mode==10) assert(e.emitted+partial()==tick);
  if (mode==1) assert(!IMXRT_PIT_CHANNELS[0].TCTRL);
  IMXRT_PIT_CHANNELS[0].TCTRL=0;
  if (mode==3) {
    t.CSR|=DMA_TCD_CSR_ACTIVE;
    assert(!stop(3) && cpu().routed);
    t.CSR&=~DMA_TCD_CSR_ACTIVE;
  }
  assert(stop(mode==3?3:0));
  assert(!cpu().routed && XBARA1_SEL0==0xaa38 && (XBARA1_CTRL0&255)==peer);
  assert(!dmamux_chcfg[3] && !(DMA_ERQ&8) && pins.direction()==255);
  assert(e.held==pins.latch());
  if (e.emitted!=tick) std::cerr<<"observed="<<tick<<" retired="<<e.emitted<<std::endl;
  assert(e.emitted==tick && !e.advance(1,0));
  assert(tick==(repeat?std::min(stopAt,Count(total)*repeat):stopAt));
  std::cout<<"["<<tick<<","<<unsigned(e.held)<<","<<e.completion<<","
           <<unsigned(e.fault)<<","<<digest<<"]";
  assert(execute(bank,pins,a,{Action::kClear,0,0,2,1,0,0},true,true,{ack,64})==Error::kOk);
  assert(!pins.direction() && !s.generation());
  // Reuse the same CPU and descriptor banks after both faults and clean STOP.
  // An old callback cannot retire even the first block of the next generation.
  assert(s.edit({Action::kBegin,5,1,3,3,1,1}) == Error::kOk);
  assert(s.edit({Action::kAppend,42,0,4,3,1,0}) == Error::kOk);
  assert(s.edit({Action::kCommit,0,0,5,3,s.checksum,0}) == Error::kOk);
  assert(execute(bank,pins,a,{Action::kArm,0,0,3,3,7,0},true,true,{ack,64})==Error::kOk);
  assert(prepare() && !e.advance(1,0) && !e.fault && !e.emitted);
  assert(t.CITER_ELINKNO==1 && t.CSR==terminal);
  GPIO1_DR_TOGGLE = *static_cast<const volatile Word*>(t.SADDR);
  t.SADDR = testDma.samples[0].data + 1;
  t.CSR |= DMA_TCD_CSR_DONE;
  DMA_INT |= 8;
  DMA_ERQ &= ~8U;
  interrupt_vectors[3]();
  assert(service() && e.emitted==1 && e.held==42 && e.completion==8);
  assert(execute(bank,pins,a,{Action::kClear,0,0,4,3,0,0},true,true,{ack,64})==Error::kOk);
  assert(!pins.direction());
  return 0;
}
}  // namespace thingdaq::pattern
