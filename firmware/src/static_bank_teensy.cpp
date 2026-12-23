#if THINGDAQ_STATIC_BANK
#include "control_state.h"
#include "static_bank_teensy.h"

namespace thingdaq::control {
__attribute__((section(".flashmem.control.release_bank"), noinline, noipa))
void ControlState::releaseBank() {
  interrupts::Guard guard;
  outputs::TeensyPins pins;
  bank_.teardown(pins);
}

__attribute__((section(".flashmem.control.bank"), noinline, noipa))
DispatchResult ControlState::dispatchBank(const protocol::Request& request,
                                          protocol::ControlFrame& response, bool drained) {
  using namespace protocol_v3;
  using Error = protocol_v1::ErrorCode;
  const auto& b = request.settings;
  outputs::Request r{static_cast<BankOp>(b[kStaticBankRequestOpOffset]),
      b[kStaticBankRequestValueOffset], b[kStaticBankRequestMaskOffset],
      b[kStaticBankRequestReservedOffset], 0, 0};
  protocol::loadU32({b.data(), b.size()}, kStaticBankRequestTicketOffset, r.ticket);
  protocol::loadU32({b.data(), b.size()}, kStaticBankRequestFixtureOffset, r.fixture);
  std::array<std::uint8_t, kStaticBankResponsePayloadSize> ack{};
  Error error = Error::kInvalidState;
  {
    interrupts::Guard guard;
    outputs::TeensyPins pins;
    const outputs::Admission admission{hardware_serial_, THINGDAQ_STATIC_SERIAL,
                                     THINGDAQ_STATIC_FIXTURE, carrier::snapshot()};
    if (pins.leased()) {
      error = bank_.execute(pins, admission, r,
          state_ == protocol_v1::DeviceState::kIdle && drained && !pending_event_mask_,
          settings_known_ && active_settings_.settings[kSettingsGpioWidthBitsOffset] == 8 &&
          (!negotiated_version_ || negotiated_version_ == kProtocolVersion));
    } else {
      bank_.teardown(pins);
    }
    ack[kStaticBankResponseOpOffset] = static_cast<std::uint8_t>(r.op);
    ack[kStaticBankResponseAdvertisedOffset] = bank_.advertised(admission);
    ack[kStaticBankResponseRequestedOffset] = bank_.requested;
    ack[kStaticBankResponseLatchOffset] = pins.latch();
    ack[kStaticBankResponseDirectionOffset] = pins.direction();
    ack[kStaticBankResponseFaultOffset] = bank_.fault;
    ack[kStaticBankResponseHoldOnStopOffset] = 1;
    protocol::storeU32({ack.data(), ack.size()}, kStaticBankResponseTicketOffset, bank_.ticket);
  }
  if (error != Error::kOk) return reject(request, error, response);
  return encoded(request, error, protocol::encodeBank(request, run_id_,
                 {ack.data(), ack.size()}, response), response);
}

}  // namespace thingdaq::control
#endif
