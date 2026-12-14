#pragma once

#include "generated/protocol_v3_constants.h"

namespace thingdaq::carrier {

struct Snapshot {
  protocol_v3::CarrierMode mode;
  protocol_v3::CarrierPath path;
  protocol_v3::CarrierProbe probe;
  protocol_v3::CarrierFault fault;
};

using Reader = Snapshot (*)();

}  // namespace thingdaq::carrier
