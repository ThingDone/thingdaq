#pragma once

#include "carrier.h"
#include "generated/protocol_constants.h"

namespace thingdaq::outputs {
using Op = protocol_v3::BankOp;
using Error = protocol_v1::ErrorCode;
using Byte = std::uint8_t;
using Word = std::uint32_t;
struct Admission {
  Word serial, assigned, fixture;
  carrier::Snapshot carrier;
  bool permits() const {
    using namespace protocol_v3;
    return serial && serial == assigned && fixture &&
           carrier.mode == CarrierMode::kBare && carrier.path == CarrierPath::kDirect &&
           carrier.probe == CarrierProbe::kSkipped && carrier.fault == CarrierFault::kNone;
  }
};

enum class Owner : Byte { Free, Static, Pattern };
struct Request {
  Op op;
  Byte value, bits, reserved;
  Word ticket, fixture;
};

// Single foreground owner. Hardware changes and the final vendor lease check
// share a critical section. A ticket never wraps within a boot.
struct Bank {
  Word ticket = 1;
  Owner owner = Owner::Free;
  Byte requested = 0;
  bool fault = false;

  bool blocksInput() const { return owner != Owner::Free || fault; }
  bool advertised(const Admission& a) const {
    return a.permits() && !fault && ticket < UINT32_MAX - 1;
  }
  template<class Pins> void teardown(Pins& pins) {
    pins.input_latch = requested;
    if (owner == Owner::Static || fault) {
      pins.disable();
      fault |= pins.direction() != 0;
      owner = Owner::Free;
    }
    if (ticket != UINT32_MAX) ++ticket;
  }

  template<class Pins>
  __attribute__((always_inline)) Error execute(Pins& pins, const Admission& a, Request r, bool idle, bool compatible) {
    if (r.reserved || r.op > Op::kRelease) return Error::kInvalidPayload;
    if (r.op == Op::kStatus) {
      pins.input_latch = requested;
      return (r.value || r.bits || r.ticket || r.fixture) ? Error::kInvalidPayload : Error::kOk;
    }
    if (r.ticket != ticket || ticket == UINT32_MAX) return Error::kInvalidRequestId;
    if (owner == Owner::Pattern) return Error::kBusy;
    if (!a.permits()) return Error::kUnsupportedConfiguration;
    if (r.op == Op::kRelease) {
      if (r.bits || r.value || r.fixture) return Error::kInvalidPayload;
      teardown(pins);
      return fault ? Error::kInternalError : Error::kOk;
    }
    if (!advertised(a)) return Error::kUnsupportedConfiguration;
    if (!compatible) return Error::kInvalidState;
    const Byte next = (requested & ~r.bits) | (r.value & r.bits);
    if (r.op == Op::kEnable) {
      if (!idle || owner != Owner::Free) return Error::kInvalidState;
      if (r.bits != 255 || r.fixture != a.fixture) return Error::kInvalidPayload;
      if (pins.direction()) return Error::kBusy;
      if (!pins.leased()) return lostLease(pins);
      owner = Owner::Static;
      if (!pins.prepare()) return rollback(pins);
      // DR reads pad levels until direction changes. Program both levels
      // absolutely while the drivers are off, even after a previous lease.
      if (!pins.leased()) return lostLease(pins);
      pins.clear(static_cast<Byte>(~next));
      if (!pins.leased()) return lostLease(pins);
      pins.set(next);
      if (!pins.ready() || pins.direction()) return rollback(pins);
      if (!pins.leased()) return lostLease(pins);
      pins.enable();
    } else {
      if (!r.bits || r.fixture) return Error::kInvalidPayload;
      if (owner != Owner::Static) return Error::kInvalidState;
      if (!pins.ready() || pins.direction() != 255 || pins.latch() != requested)
        return rollback(pins);
      if (!pins.leased()) return lostLease(pins);
      pins.toggle(requested ^ next);
    }
    if (pins.direction() != 255 || !pins.ready() || pins.latch() != next)
      return rollback(pins);
    if (!pins.leased()) return lostLease(pins);
    requested = next;
    ++ticket;
    return Error::kOk;
  }

 private:
  template<class Pins> Error lostLease(Pins& pins) {
    teardown(pins);
    return fault ? Error::kInternalError : Error::kInvalidState;
  }

  template<class Pins> Error rollback(Pins& pins) {
    fault = true;
    teardown(pins);
    return Error::kInternalError;
  }
};
}  // namespace thingdaq::outputs
