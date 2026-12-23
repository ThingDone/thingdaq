#include <cassert>
#include <iostream>
#include <string_view>

#define ARDUINO_TEENSY40 1
#define __IMXRT1062__ 1
#define THINGDAQ_HOST_REGISTER_TEST 1
#define USB_THINGDAQ_COMPOSITE 1
#define THINGDAQ_CARRIER_REV_C 0
#ifdef TEST_NO_DRIVE
#define THINGDAQ_STATIC_SERIAL 0U
#define THINGDAQ_STATIC_FIXTURE 0U
#else
#define THINGDAQ_STATIC_SERIAL 123U
#define THINGDAQ_STATIC_FIXTURE 7U
#endif
#include "gpio_registers.h"
#include "board_config.h"

namespace fake_imxrt {
constexpr auto bank_mask = thingdaq::board::kGpio1PsrCaptureMask;
inline std::uint32_t dr{}, latch_at_enable{};
inline unsigned enables{}, direction_reads{}, input_reads{};
inline bool open = true;

struct Direction {
  operator std::uint32_t() const {
    ++direction_reads;
    return gpio1_gdir;
  }
  void operator=(std::uint32_t bits) {
    if (bits & ~gpio1_gdir & bank_mask) {
      latch_at_enable = dr & bank_mask;
      ++enables;
    }
    gpio1_gdir = bits;
  }
  void operator|=(std::uint32_t bits) { *this = gpio1_gdir | bits; }
  void operator&=(std::uint32_t bits) { *this = gpio1_gdir & bits; }
} direction;

std::uint32_t readDr() {
  const auto inputs = bank_mask & ~gpio1_gdir;
  if (inputs) ++input_reads;
  return (dr & ~inputs) | (psr1 & inputs);
}

struct LatchWrite {
  enum Op { Toggle, Set, Clear } op;
  unsigned count = 0;
  std::uint32_t last_direction = 0;
  bool ignore = false;
  void operator=(std::uint32_t bits) {
    assert(!(bits & ~bank_mask));
    last_direction = gpio1_gdir & bank_mask;
    if (op != Toggle) assert(!last_direction);
    ++count;
    if (ignore) return;
    if (op == Toggle) dr ^= bits;
    else if (op == Set) dr |= bits;
    else dr &= ~bits;
  }
} toggle{LatchWrite::Toggle}, set{LatchWrite::Set}, clear{LatchWrite::Clear};
}
#undef GPIO1_GDIR
#define GPIO1_GDIR fake_imxrt::direction
#define GPIO1_DR fake_imxrt::readDr()
#define GPIO1_DR_TOGGLE fake_imxrt::toggle
#define GPIO1_DR_SET fake_imxrt::set
#define GPIO1_DR_CLEAR fake_imxrt::clear
#include "control_state.cpp"
#include "static_bank_teensy.h"
#include "static_bank_teensy.cpp"

namespace thingdaq::usb::vendor {
bool bulkActive() { return fake_imxrt::open; }
bool recoveryPending() { return !bulkActive(); }
}

using namespace thingdaq;
using namespace outputs;

void registers() {
  using namespace fake_imxrt;
  TeensyPins pins;
  GPIO9_GDIR = 0x45123456;
  mux[4] = 5;
  mux[5] = 9;
  constexpr unsigned bits[]{23,22,17,16,26,27,24,25};
  Admission a{123,123,7,carrier::snapshot()};
  GPIO1_GDIR = GPIO6_GDIR = 0x80000001U;
  dr = 0x10000002U;
  gpr26 = 0xffffffffU;
  for (unsigned i = 0; i < 256; ++i) {
    Bank bank;
    const Byte value = static_cast<Byte>(i);
    Word expected = 0;
    for (unsigned j=0; j<8; ++j)
      if (i & (1U<<j)) expected |= 1U << bits[j];
    assert(expand(value) == expected && pack(expected) == value);
    Request enable{Op::kEnable,value,255,0,1,7};
    assert(bank.execute(pins,a,enable,false,true) == Error::kInvalidState);
    assert(bank.execute(pins,a,enable,true,false) == Error::kInvalidState);
    const auto count = toggle.count;
    const auto before = enables;
    assert(bank.execute(pins,a,enable,true,true) == Error::kOk);
    assert(enables == before + 1 && latch_at_enable == expected && !bank.fault);
    assert(toggle.count == count && !input_reads);
    assert(dr == (0x10000002U|expected) && gpr26 == ~mask);
    assert(GPIO1_GDIR == (0x80000001U|mask) && GPIO6_GDIR == 0x80000001U);
    const Request write{Op::kWrite,0x5a,0x33,0,2,0};
    assert(bank.execute(pins,a,write,false,true) == Error::kOk);
    assert(toggle.last_direction == mask && toggle.count == count + 1);
    assert(pins.latch() == ((i & 0xccU) | 0x12U));
    assert(bank.execute(pins,a,write,false,true) == Error::kInvalidRequestId);
    TeensyPins cleanup;
    bank.teardown(cleanup);
    assert(GPIO1_GDIR == 0x80000001U && GPIO6_GDIR == 0x80000001U);
    assert(cleanup.latch() == bank.requested);
    assert(bank.execute(pins,a,enable,true,true) == Error::kInvalidRequestId);
    assert(toggle.count == count + 1 && (dr & ~mask) == 0x10000002U);
  }
  Bank bank;
  Request enable{Op::kEnable,0,255,0,1,7};
  bank.owner = Owner::Pattern;
  assert(bank.execute(pins,a,enable,true,true) == Error::kBusy);
  bank.owner = Owner::Free;
  auto denied = a;
  denied.carrier.fault = protocol_v3::CarrierFault::kDir;
  assert(!bank.advertised(denied));
  denied.carrier = {protocol_v3::CarrierMode::kAuto,protocol_v3::CarrierPath::kDirect,
                    protocol_v3::CarrierProbe::kNoMatch,protocol_v3::CarrierFault::kNone};
  assert(bank.execute(pins,denied,enable,true,true) == Error::kUnsupportedConfiguration);
  denied=a;
  denied.serial=124;
  assert(!bank.advertised(denied));
  struct FaultPins : TeensyPins {
    unsigned checks = 0, expire = 0;
    bool leased() { return ++checks != expire; }
    void disable() { if (expire) TeensyPins::disable(); }
  };
  for (unsigned i = 1; i <= 5; ++i) {
    FaultPins failing;
    failing.expire = i;
    Bank attempt;
    const auto clears = clear.count, sets = set.count, before = enables;
    assert(attempt.execute(failing,a,enable,true,true) == Error::kInvalidState);
    assert(!pins.direction() && !attempt.blocksInput() && attempt.ticket == 2);
    assert(clear.count == clears + (i > 2));
    assert(set.count == sets + (i > 3));
    assert(enables == before + (i > 4));
  }
  const Request write{Op::kWrite,1,1,0,2,0};
  for (unsigned i = 1; i <= 2; ++i) {
    FaultPins failing;
    Bank attempt;
    assert(attempt.execute(pins,a,enable,true,true) == Error::kOk);
    failing.expire = i;
    const auto before = toggle.count;
    assert(attempt.execute(failing,a,write,true,true) == Error::kInvalidState);
    assert(toggle.count == before + (i > 1));
    assert(!pins.direction() && !attempt.blocksInput() && attempt.ticket == 3);
  }
  FaultPins stuck;
  Bank failed;
  assert(failed.execute(stuck,a,enable,true,true) == Error::kOk);
  assert(failed.execute(stuck,a,{Op::kRelease,0,0,0,2,0},true,true) == Error::kInternalError);
  assert(failed.fault && failed.blocksInput() && !failed.advertised(a));
  failed.teardown(pins);
  assert(!pins.direction() && failed.fault);
  Bank masks;
  assert(masks.execute(pins,a,enable,true,true) == Error::kOk);
  for (unsigned i = 1; i <= 255; ++i) {
    const auto old = pins.latch();
    const auto value = static_cast<Byte>(~old);
    const Request update{Op::kWrite,value,static_cast<Byte>(i),0,masks.ticket,0};
    assert(masks.execute(pins,a,update,false,true) == Error::kOk);
    assert(pins.latch() == (old ^ i));
  }
  masks.ticket = UINT32_MAX - 1;
  assert(!masks.advertised(a));
  assert(masks.execute(pins,a,{Op::kRelease,0,0,0,masks.ticket,0},true,true) == Error::kOk);
  masks.teardown(pins);
  assert(masks.ticket == UINT32_MAX && !pins.direction());
  assert(masks.execute(pins,a,{Op::kRelease,0,0,0,masks.ticket,0},true,true) == Error::kInvalidRequestId);
  assert(GPIO9_GDIR == 0x45123456 && mux[4] == 5 && mux[5] == 9);
  dr = expand(1);
  clear.ignore = true;
  const auto before = enables;
  assert(bank.execute(pins,a,enable,true,true) == Error::kInternalError);
  assert(enables == before + 1 && latch_at_enable == expand(1));
  assert(!pins.direction() && bank.fault && !bank.advertised(a));
  clear.ignore = false;
  Bank failed_write;
  assert(failed_write.execute(pins,a,enable,true,true) == Error::kOk);
  toggle.ignore = true;
  assert(failed_write.execute(pins,a,write,true,true) == Error::kInternalError);
  assert(!pins.direction() && failed_write.fault && !failed_write.advertised(a));
  toggle.ignore = false;
  assert(!pins.direction() && interrupts_enabled && !input_reads);
}

int main(int argc, char** argv) {
  const std::string_view mode = argc > 1 ? argv[1] : "";
  if (mode == "registers") {
    registers();
    return 0;
  }
  if (mode == "pulled-high") fake_imxrt::psr1 = mask;
  control::ControlState state;
  assert(state.completeBoot(123));
  control::DispatchReadiness readiness{};
  readiness.runtime_health = {3, 34000, 28000, 6000, 16, 4000};
  readiness.temperature = {temperature::Status::kValid, 42500};
  protocol::IncrementalCommandParser parser;
  char byte;
  while (std::cin.get(byte)) {
    protocol::ParsedCommand cmd{};
    const auto data = static_cast<Byte>(byte);
    const auto parsed = parser.feed({&data,1},cmd);
    assert(!parsed.rejection_ready);
    if (!parsed.command_ready) continue;
    if (cmd.request.request_id == 90) fake_imxrt::open = false;
    if (cmd.request.request_id == 91) {
      state.endHostSession();
      fake_imxrt::open = true;
    }
    protocol::ControlFrame frame;
    const auto before = fake_imxrt::enables;
    assert(state.dispatch(cmd.request,frame,readiness).responseReady());
    if (fake_imxrt::enables != before) {
      const auto initial = cmd.request.settings[protocol_v3::kStaticBankRequestValueOffset];
      assert(fake_imxrt::enables == before + 1);
      assert(fake_imxrt::latch_at_enable == expand(initial));
    }
#ifdef TEST_NO_DRIVE
    assert(!fake_imxrt::direction_reads && !fake_imxrt::input_reads);
    assert(!fake_imxrt::enables && !fake_imxrt::toggle.count &&
           !fake_imxrt::set.count && !fake_imxrt::clear.count);
#endif
    state.takePendingEvents();
    assert(fake_imxrt::interrupts_enabled);
    std::cout.write(reinterpret_cast<const char*>(frame.data()),frame.size());
  }
#if THINGDAQ_STATIC_BANK
  if (mode == "reserved") {
    // The fixed-rate parser rejects GPIO capture before dispatch. Exercise
    // the reservation guard directly for that diagnostic too.
    assert(state.bankReserved());
    protocol::Request capture{};
    capture.protocol_version = protocol_v2::kProtocolVersion;
    capture.kind = protocol_v1::CommandKind::kGpioCaptureDiagnostic;
    capture.request_id = 44;
    protocol::ControlFrame frame;
    assert(state.dispatch(capture, frame).command_error == Error::kBusy);
  }
#endif
}
