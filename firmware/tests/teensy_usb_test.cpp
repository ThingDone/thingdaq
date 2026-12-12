#include <cassert>
#include <array>
#include <type_traits>
#include <core_pins.h>
#include <imxrt.h>
#include <usb_names.h>
#include <usb_serial.h>

#include "teensy_usb.h"

#if defined(USB_THINGDAQ_COMPOSITE)
extern "C" { volatile std::uint32_t thingdaq_cdc_generation = 0; }
#endif
volatile std::uint8_t usb_cdc_line_rtsdtr = USB_SERIAL_DTR;
usb_string_descriptor_struct usb_string_serial_number{};
int free_bytes = 2048;
int write_result = 24;
unsigned int write_calls = 0U;

int usb_serial_available() { return 0; }
int usb_serial_read(void *, std::uint32_t) { return 0; }

void expectProtected() {
  assert(!NVIC_IS_ENABLED(IRQ_USB1));
  assert(fake_imxrt::interrupts_enabled);
  assert(NVIC_IS_ENABLED(IRQ_DMA_CH0));
  assert(NVIC_IS_ENABLED(IRQ_DMA_CH1));
  assert(NVIC_IS_ENABLED(IRQ_DMA_CH2));
  assert(NVIC_IS_ENABLED(IRQ_DMA_CH3));
  // A timer request arriving in the call must remain pending for later service.
  fake_imxrt::interrupt_pending[IRQ_USB1] = true;
}

int usb_serial_write_buffer_free() {
  expectProtected();
  return free_bytes;
}
int usb_serial_write(const void *, std::uint32_t) {
  expectProtected();
  ++write_calls;
  return write_result;
}

void testAcquisitionProfile() {
  using namespace thingdaq::usb;
  TeensyAcquisitionByteStream selected;
#if defined(USB_THINGDAQ_COMPOSITE)
  static_assert(std::is_same_v<TeensyAcquisitionByteStream, TeensyVendorByteStream>);
  std::uint8_t byte = 0x55U;
  for (auto dtr : {0U, 1U}) {
    usb_cdc_line_rtsdtr = static_cast<std::uint8_t>(dtr);
    assert(!selected.sessionOpen());
    assert(selected.available() == 0);
    assert(selected.read(&byte, 1U) == 0);
    assert(selected.availableForWrite() == 0);
    assert(selected.write(&byte, 1U) == 0);
  }
  assert(write_calls == 0U);
#else
  static_assert(std::is_same_v<TeensyAcquisitionByteStream, TeensyCdcByteStream>);
  usb_cdc_line_rtsdtr = 0;
  assert(!selected.sessionOpen());
  usb_cdc_line_rtsdtr = USB_SERIAL_DTR;
  assert(selected.sessionOpen());
#endif
}

void testVendorBulk();
void testVendorTuning();
void testVendorLease();
void testVendorReconnectWithPendingIrq();

int main() {
  testAcquisitionProfile();
#if defined(THINGDAQ_EP5_SLOTS)
  testVendorTuning();
#elif defined(USB_THINGDAQ_COMPOSITE)
  testVendorBulk();
  testVendorLease();
  testVendorReconnectWithPendingIrq();
#endif
  thingdaq::usb::TeensyCdcByteStream stream;
  std::array<std::uint8_t, 1025U> bytes{};
#if defined(USB_THINGDAQ_COMPOSITE)
  assert(stream.beginQueryVisit() == 0);
  ++thingdaq_cdc_generation;  // close/reopen after dispatch but before writing.
  assert(stream.read(bytes.data(), 64) == 0);
  assert(stream.write(bytes.data(), 64) == 0 && write_calls == 0);
  assert(stream.beginQueryVisit() == 1 && stream.sessionOpen());
#endif
  for (auto irq : {IRQ_DMA_CH0, IRQ_DMA_CH1, IRQ_DMA_CH2, IRQ_DMA_CH3}) {
    NVIC_ENABLE_IRQ(irq);
  }
  for (bool enabled : {true, false}) {
    fake_imxrt::interrupt_enabled[IRQ_USB1] = enabled;
    free_bytes = 2048;
    assert(stream.availableForWrite() == 2048);
    assert(NVIC_IS_ENABLED(IRQ_USB1) == enabled);
    for (int accepted : {24, 7, 0, -1}) {
      write_result = accepted;
      assert(stream.write(bytes.data(), 24U) == accepted);
      assert(NVIC_IS_ENABLED(IRQ_USB1) == enabled);
      assert(fake_imxrt::interrupt_pending[IRQ_USB1]);
    }
    const auto previous_calls = write_calls;
    // Capacity disappeared since the caller's earlier availableForWrite().
    free_bytes = 0;
    assert(stream.write(bytes.data(), 24U) == thingdaq::usb::kWriteWouldBlock);
    assert(write_calls == previous_calls);
    assert(NVIC_IS_ENABLED(IRQ_USB1) == enabled);
    assert(stream.write(bytes.data(), bytes.size()) == -1);
    assert(stream.write(nullptr, 24U) == -1);
    assert(stream.write(bytes.data(), 0U) == -1);
    usb_cdc_line_rtsdtr = 0;
    assert(stream.write(bytes.data(), 24U) == 0);
    assert(stream.availableForWrite() == 0);
    assert(write_calls == previous_calls);
    assert(NVIC_IS_ENABLED(IRQ_USB1) == enabled);
    usb_cdc_line_rtsdtr = USB_SERIAL_DTR;
  }
}
