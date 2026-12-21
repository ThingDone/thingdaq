// Count real data checksum dispatches without changing production code.
#include "protocol.h"
#define compute uncountedCompute
#include "checksum.cpp"
#undef compute
#include <cassert>
#include <iostream>

namespace thingdaq::checksum {
unsigned scans = 0;
bool compute(Algorithm a, const std::uint8_t *p, std::size_t n, std::uint32_t &out) {
  ++scans;
  return uncountedCompute(a, p, n, out);
}
}  // namespace thingdaq::checksum

int main() {
  using namespace thingdaq;
  std::array<std::uint8_t, 4096> page{};
  for (const std::uint32_t count : {4032U, 37U}) {
    protocol::DataFrameShape shape{3U, count, 1U, 1U, count + 12U, count + 60U};
    protocol::FrameFields fields{};
    fields.kind = protocol_v1::FrameKind::kGpioData;
    fields.run_id = 13;
    fields.sequence = 1;
    fields.first_sample_ticks = 4032;
    fields.item_count = count;
    protocol::MutableByteView view{page.data(), shape.frame_bytes};
    for (bool zero : {false, true, false}) {
      shape.zero_gpio = zero;
      for (unsigned i = 0; i < count; ++i) page[56 + i] = static_cast<std::uint8_t>(i);
      std::fill_n(page.data() + count + 56U, 5, 0xA5);
      checksum::scans = 0;
      const auto encoded = protocol::encodeDataFrameInPlace(fields, view, shape.payload_bytes, shape);
      if (zero && !THINGDAQ_GPIO8_ZERO) {
        assert(!encoded.ok());
        continue;
      }
      assert(encoded.ok() && checksum::scans == (zero ? 0U : 1U));
      assert(page[shape.frame_bytes] == 0xA5);
      assert(protocol::validV3DataView({page.data(), shape.frame_bytes}, 1U));
      std::cout.write(reinterpret_cast<const char *>(page.data()), shape.frame_bytes);
    }
  }
}
