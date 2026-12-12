#if defined(ARDUINO_TEENSY40) && defined(__IMXRT1062__) && defined(USB_THINGDAQ_COMPOSITE)
#include <Arduino.h>
#include "firmware_runtime.h"
#include "teensy_usb.h"

namespace thingdaq::usb {
namespace {
static_assert(sizeof(runtime::SerialQueryBuffers) <= 2048, "CDC query storage exceeds reclaimed TX page");
DMAMEM runtime::SerialQueryBuffers query_buffers;
runtime::SerialQueryPort query_port{query_buffers};
TeensyCdcByteStream serial_stream;
}  // namespace

FLASHMEM void serviceSerialQueries(runtime::FirmwareRuntime& runtime) {
  query_port.service(runtime, serial_stream, serial_stream.beginQueryVisit());
}
}  // namespace thingdaq::usb
#endif
