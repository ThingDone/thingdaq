#pragma once
#include "pattern.h"
#include "protocol.h"
#include "static_bank_teensy.h"

namespace thingdaq::pattern {
Store& store();
void status(protocol::MutableByteView);
void resetProgress();

__attribute__((section(".flashmem.pattern.execute"), noinline,noipa)) inline Error execute(Bank& bank, TeensyPins& pins, const Admission& admission,
                     Command c, bool idle, bool compatible, protocol::MutableByteView out) {
  using namespace protocol_v3;
  auto& s = store();
  if (c.op == Action::kStatus) {
    if (c.state || c.index || c.ticket || c.generation || c.arg || c.repeat)
      return Error::kInvalidPayload;
  } else {
    if (c.ticket != bank.ticket || c.ticket == UINT32_MAX ||
        (c.ticket == UINT32_MAX - 1 && c.op != Action::kClear))
      return Error::kInvalidRequestId;
    if (!idle || bank.owner == Owner::Static || s.phase == Phase::kPlaying)
      return Error::kBusy;
    if (c.op == Action::kClear) {
      if (c.generation != s.generation() || c.state || c.index || c.arg || c.repeat)
        return Error::kInvalidPayload;
      if (bank.owner == Owner::Pattern) {
        pins.disable();
        if (pins.direction()) {
          bank.fault = true;
          return Error::kInternalError;
        }
        bank.owner = Owner::Free;
      }
      s.clear();
      resetProgress();
      ++bank.ticket;
    } else if (c.op == Action::kArm) {
      if (!compatible || !bank.advertised(admission)) return Error::kUnsupportedConfiguration;
      if (c.state || c.index || c.repeat || c.generation != s.generation() ||
          s.phase != Phase::kCommitted) return Error::kInvalidPayload;
      // Reuse the static bank's admission, preload, readback and rollback.
      const auto result = bank.execute(pins, admission,
          {Op::kEnable, s.program().idle, 255, 0, c.ticket, c.arg}, idle, compatible);
      if (result != Error::kOk) return result;
      bank.owner = Owner::Pattern;
      s.staging = s.received = 0;
      s.phase = Phase::kArmed;
    } else {
      if (bank.blocksInput()) return Error::kBusy;
      const auto result = s.edit(c);
      if (result != Error::kOk) return result;
      ++bank.ticket;
    }
  }
  out.data[kPatternResponseOpOffset] = static_cast<Byte>(c.op);
  out.data[kPatternResponseAdvertisedOffset] = bank.advertised(admission);
  out.data[kPatternResponsePhaseOffset] = static_cast<Byte>(s.phase);
  out.data[kPatternResponseDirectionOffset] = pins.direction();
  out.data[kPatternResponseLatchOffset] = pins.latch();
  out.data[kPatternResponseLoadingOffset] = s.staging != 0;
  protocol::storeU32(out, kPatternResponseTicketOffset, bank.ticket);
  protocol::storeU32(out, kPatternResponseGenerationOffset, s.generation());
  protocol::storeU32(out, kPatternResponseStagingOffset, s.staging);
  protocol::storeU16(out, kPatternResponseReceivedOffset, s.received);
  protocol::storeU16(out, kPatternResponseCapacityOffset, capacity);
  status(out);
  return Error::kOk;
}
}  // namespace thingdaq::pattern
