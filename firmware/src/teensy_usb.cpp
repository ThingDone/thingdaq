#include "teensy_usb.h"

#include <limits>

namespace thingdaq::usb {

bool parseDecimalHardwareSerial(const std::uint16_t *code_units,
                                std::size_t code_unit_count,
                                std::uint32_t &hardware_serial) {
  if (code_units == nullptr || code_unit_count == 0U ||
      code_unit_count > 10U) {
    return false;
  }

  std::uint32_t value = 0U;
  constexpr std::uint32_t maximum =
      std::numeric_limits<std::uint32_t>::max();
  for (std::size_t index = 0U; index < code_unit_count; ++index) {
    const std::uint16_t code_unit = code_units[index];
    if (code_unit < static_cast<std::uint16_t>('0') ||
        code_unit > static_cast<std::uint16_t>('9')) {
      return false;
    }
    const std::uint32_t digit =
        static_cast<std::uint32_t>(code_unit -
                                   static_cast<std::uint16_t>('0'));
    if (value > (maximum - digit) / 10U) {
      return false;
    }
    value = value * 10U + digit;
  }
  hardware_serial = value;
  return true;
}

}  // namespace thingdaq::usb

#if defined(ARDUINO_TEENSY40) && defined(__IMXRT1062__)

#include <Arduino.h>
#include <usb_desc.h>
#include <usb_names.h>
#include <usb_serial.h>
#if defined(USB_THINGDAQ_COMPOSITE)
extern "C" volatile std::uint32_t thingdaq_cdc_generation;
#include "vendor_bulk.h"
#include "vendor_session.h"
#endif

static_assert(VENDOR_ID == thingdaq::usb::kTeensyUsbSerialVendorId,
              "pinned Teensy USB Serial VID changed");
#if defined(USB_THINGDAQ_COMPOSITE)
static_assert(PRODUCT_ID == 0x04F2U, "internal composite USB PID changed");
#else
static_assert(PRODUCT_ID == thingdaq::usb::kTeensyUsbSerialProductId,
              "pinned Teensy USB Serial PID changed");
#endif
static_assert(thingdaq::identity::kUsbProductNameUtf16.size() == 8U);

// usb_desc.c publishes this symbol as a weak alias. Supplying the strong
// project definition changes only descriptor index 2. The core's weak serial
// symbol and usb_init_serialnumber() remain untouched and chip-derived.
extern "C" {
struct usb_string_descriptor_struct usb_string_product_name = {
    2U + thingdaq::identity::kUsbProductNameUtf16.size() * 2U,
    thingdaq::usb::kUsbStringDescriptorType,
    {
        thingdaq::identity::kUsbProductNameUtf16[0],
        thingdaq::identity::kUsbProductNameUtf16[1],
        thingdaq::identity::kUsbProductNameUtf16[2],
        thingdaq::identity::kUsbProductNameUtf16[3],
        thingdaq::identity::kUsbProductNameUtf16[4],
        thingdaq::identity::kUsbProductNameUtf16[5],
        thingdaq::identity::kUsbProductNameUtf16[6],
        thingdaq::identity::kUsbProductNameUtf16[7],
    },
};
}

namespace thingdaq::usb {

namespace {

// The pinned core's compiled usb_serial_write reads tx_head/tx_available
// before setting tx_noautoflush. Its timer ISR can flush/advance the ring in
// that window, losing a write and sending stale bytes while returning success.
// Mask only USB1: a global PRIMASK guard would delay acquisition and the core's
// schedule_transfer() unconditionally enables global interrupts anyway.
class UsbIrqGuard final {
 public:
  UsbIrqGuard() : was_enabled_(NVIC_IS_ENABLED(IRQ_USB1) != 0U) {
    NVIC_DISABLE_IRQ(IRQ_USB1);
#if defined(THINGDAQ_HOST_REGISTER_TEST)
    __asm__ volatile("" : : : "memory");
#else
    __asm__ volatile("dsb\n\tisb" : : : "memory");
#endif
  }
  ~UsbIrqGuard() {
    __asm__ volatile("" : : : "memory");
    if (was_enabled_) {
      NVIC_ENABLE_IRQ(IRQ_USB1);
    }
  }
  UsbIrqGuard(const UsbIrqGuard &) = delete;
  UsbIrqGuard &operator=(const UsbIrqGuard &) = delete;

 private:
  const bool was_enabled_;
};

#if defined(USB_THINGDAQ_COMPOSITE)
// Time the foreground EP5 I/O visit while USB1 is masked. Higher-priority
// acquisition IRQs still run. Read and accumulate before restoring USB1.
std::uint64_t vendor_io_cycles;
class TimedVendorIo {
 public:
  ~TimedVendorIo() { vendor_io_cycles += ARM_DWT_CYCCNT - started_; }

 private:
  UsbIrqGuard guard_;
  const std::uint32_t started_ = ARM_DWT_CYCCNT;
};
#endif
}  // namespace

#if defined(USB_THINGDAQ_COMPOSITE)
#define THINGDAQ_CDC_CODE FLASHMEM
FLASHMEM std::uint32_t TeensyCdcByteStream::beginQueryVisit() {
  generation_ = thingdaq_cdc_generation;
  return generation_;
}
#else
#define THINGDAQ_CDC_CODE
#endif

THINGDAQ_CDC_CODE bool TeensyCdcByteStream::sessionOpen() const {
#if defined(USB_THINGDAQ_COMPOSITE)
  if (generation_ != thingdaq_cdc_generation) return false;
#endif
  return (usb_cdc_line_rtsdtr & USB_SERIAL_DTR) != 0U;
}

THINGDAQ_CDC_CODE IoCount TeensyCdcByteStream::available() {
  if (!sessionOpen()) {
    return 0;
  }
  return static_cast<IoCount>(usb_serial_available());
}

THINGDAQ_CDC_CODE IoCount TeensyCdcByteStream::read(std::uint8_t *destination,
                                  std::size_t capacity) {
  if (!sessionOpen()) {
    return 0;
  }
  if (destination == nullptr || capacity == 0U ||
      capacity > std::numeric_limits<std::uint32_t>::max()) {
    return -1;
  }
#if defined(USB_THINGDAQ_COMPOSITE)
  UsbIrqGuard guard;
  if (!sessionOpen()) return 0;
#endif
  return static_cast<IoCount>(
      usb_serial_read(destination, static_cast<std::uint32_t>(capacity)));
}

THINGDAQ_CDC_CODE IoCount TeensyCdcByteStream::availableForWrite() {
  if (!sessionOpen()) {
    return 0;
  }
  UsbIrqGuard guard;
  return static_cast<IoCount>(usb_serial_write_buffer_free());
}

THINGDAQ_CDC_CODE IoCount TeensyCdcByteStream::write(const std::uint8_t *source,
                                   std::size_t size) {
  if (!sessionOpen()) {
    return 0;
  }
  if (source == nullptr || size == 0U ||
      size > board::kUsbCdcMaxWriteBytes) {
    return -1;
  }
  UsbIrqGuard guard;
#if defined(USB_THINGDAQ_COMPOSITE)
  if (!sessionOpen()) return 0;
#endif
  // Recheck after masking: autoflush may have run since availableForWrite().
  // Composite reports the immediately writable head span. Serial keeps its
  // pinned free-ring calculation and conservative maximum write size.
  if (usb_serial_write_buffer_free() < static_cast<int>(size)) {
    return kWriteWouldBlock;
  }
  return static_cast<IoCount>(
      usb_serial_write(source, static_cast<std::uint32_t>(size)));
}

#if defined(USB_THINGDAQ_COMPOSITE)
FLASHMEM std::uint64_t vendor::bulkIoCycles() { return vendor_io_cycles; }

FLASHMEM void vendor::publishRunProgress(std::uint32_t run_id, const stats::Snapshot &snapshot) {
  UsbIrqGuard guard;
  storeRunProgress(run_id, snapshot);
}

FLASHMEM bool TeensyVendorByteStream::recoveryPending() {
  UsbIrqGuard guard;
  return vendor::recoveryPending();
}

FLASHMEM void TeensyVendorByteStream::finishRecovery(const SessionRunSummary &summary) {
  UsbIrqGuard guard;
  vendor::finishRecovery(summary);
}

FLASHMEM bool TeensyVendorByteStream::sessionOpen() const {
  UsbIrqGuard guard;
  return vendor::bulkActive();
}

FLASHMEM IoCount TeensyVendorByteStream::available() {
  TimedVendorIo visit;
  return static_cast<IoCount>(vendor::available());
}

FLASHMEM IoCount TeensyVendorByteStream::read(std::uint8_t *destination, std::size_t size) {
  TimedVendorIo visit;
  return static_cast<IoCount>(vendor::read(destination, size));
}

FLASHMEM IoCount TeensyVendorByteStream::availableForWrite() {
  TimedVendorIo visit;
  return static_cast<IoCount>(vendor::capacity());
}

FLASHMEM IoCount TeensyVendorByteStream::write(const std::uint8_t *source, std::size_t size) {
  TimedVendorIo visit;
  return static_cast<IoCount>(vendor::write(source, size));
}
#if defined(THINGDAQ_EP5_FRAME_TAIL)
FLASHMEM IoCount TeensyVendorByteStream::writeFrameChunk(
    const std::uint8_t *source, std::size_t size, bool end_of_frame) {
  TimedVendorIo visit;
  return static_cast<IoCount>(vendor::write(source, size, end_of_frame));
}
#endif
#endif

std::uint32_t hardwareSerialNumber() {
  const std::uint8_t descriptor_bytes = usb_string_serial_number.bLength;
  if (descriptor_bytes < 2U || (descriptor_bytes - 2U) % 2U != 0U) {
    return 0U;
  }
  const std::size_t code_units = (descriptor_bytes - 2U) / 2U;
  std::uint32_t hardware_serial = 0U;
  return parseDecimalHardwareSerial(usb_string_serial_number.wString,
                                    code_units, hardware_serial)
             ? hardware_serial
             : 0U;
}

}  // namespace thingdaq::usb

#endif
