#include <cassert>
#include <iostream>

#define ARDUINO_TEENSY40 1
#define __IMXRT1062__ 1
#define THINGDAQ_HOST_REGISTER_TEST 1
#define USB_THINGDAQ_COMPOSITE 1
#define THINGDAQ_CARRIER_REV_C 0
#define THINGDAQ_STATIC_SERIAL 123U
#define THINGDAQ_STATIC_FIXTURE 7U
#include "gpio_registers.h"

namespace fake_imxrt {
inline std::uint32_t dr{}, toggles{}, previous_direction{};
inline bool ignore_toggle{}, open = true;
struct Toggle {
  void operator=(std::uint32_t bits) {
    assert(!(bits & ~0x0fc30000U));
    previous_direction = GPIO1_GDIR & 0x0fc30000U;
    if (!ignore_toggle) dr ^= bits;
    ++toggles;
  }
} toggle;
}
#define GPIO1_DR fake_imxrt::dr
#define GPIO1_DR_TOGGLE fake_imxrt::toggle
#include "control_state.cpp"

namespace thingdaq::usb::vendor {
bool bulkActive() { return fake_imxrt::open; }
bool recoveryPending() { return !bulkActive(); }
}

using namespace thingdaq;
using namespace outputs;

void registers() {
  using namespace fake_imxrt;
  TeensyPins pins;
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
    const auto count = toggles;
    assert(bank.execute(pins,a,enable,true,true) == Error::kOk);
    assert(previous_direction == 0 && toggles == count+1);
    assert(dr == (0x10000002U|expected) && gpr26 == ~mask);
    assert(GPIO1_GDIR == (0x80000001U|mask) && GPIO6_GDIR == 0x80000001U);
    const Request write{Op::kWrite,0x5a,0x33,0,2,0};
    assert(bank.execute(pins,a,write,false,true) == Error::kOk);
    assert(previous_direction == mask && toggles == count+2);
    assert(pins.latch() == ((i & 0xccU) | 0x12U));
    assert(bank.execute(pins,a,write,false,true) == Error::kInvalidRequestId);
    bank.teardown(pins);
    assert(GPIO1_GDIR == 0x80000001U && GPIO6_GDIR == 0x80000001U);
    assert(bank.execute(pins,a,enable,true,true) == Error::kInvalidRequestId);
    assert(toggles == count+2 && (dr & ~mask) == 0x10000002U);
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
  ignore_toggle = true;
  assert(bank.execute(pins,a,enable,true,true) == Error::kInternalError);
  assert(!pins.direction() && bank.fault && !bank.advertised(a));
  ignore_toggle = false;
  dr = 0;
  assert(!pins.direction() && interrupts_enabled);
}

#if THINGDAQ_PATTERN
#include "pattern_register_test.h"
int main(int argc, char** argv) {
  if (argc>1 && std::string(argv[1])=="trace") {
    fake_imxrt::dr=0x10000002U;
    return pattern::trace();
  }
#else
int main() {
#endif
  registers();
  control::ControlState state;
  assert(state.completeBoot(123));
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
    const auto writes = fake_imxrt::toggles;
    const auto result = state.dispatch(cmd.request,frame);
    assert(result.responseReady());
    if (!result.commandAccepted()) assert(fake_imxrt::toggles == writes);
    state.takePendingEvents();
    assert(fake_imxrt::interrupts_enabled);
    std::cout.write(reinterpret_cast<const char*>(frame.data()),frame.size());
  }
}
