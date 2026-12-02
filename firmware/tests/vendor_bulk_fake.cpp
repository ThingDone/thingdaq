#if defined(USB_THINGDAQ_COMPOSITE)
#include <array>
#include <cassert>
#include <cstring>
#include <usb_dev.h>

#include "teensy_usb.h"
#include "vendor_bulk.h"
#include "vendor_session.h"

extern "C" {
volatile std::uint8_t usb_configuration, usb_high_speed;
volatile std::uint32_t systick_millis_count;
unsigned thingdaq_vendor_request(unsigned, unsigned, unsigned, void *);
void thingdaq_vendor_bus_event(unsigned);
}

namespace {
using namespace thingdaq::usb;
UsbCallback rx_callback, tx_callback;
unsigned mps;
transfer_t *rx[2], *tx[2];
void *last_cache;
unsigned last_size;
}  // namespace

void usb_config_rx(unsigned ep, unsigned size, int zlp, UsbCallback cb) {
  assert(ep == 5 && !zlp && (size == 512 || size == 64));
  rx_callback = cb;
  mps = size;
}
void usb_config_tx(unsigned ep, unsigned size, int zlp, UsbCallback cb) {
  assert(ep == 5 && zlp && size == mps);
  tx_callback = cb;
}
void usb_prepare_transfer(transfer_t *td, void *data, unsigned size, unsigned slot) {
  assert(reinterpret_cast<uintptr_t>(td) % 32 == 0 && slot < 2);
  td->payload = data;
  td->status = (size << 16) | 0x80U;
  td->callback_param = slot;
}
void arm_dcache_delete(void *data, unsigned size) {
  assert(reinterpret_cast<uintptr_t>(data) % 32 == 0 && size > 0);
  last_cache = data;
  last_size = size;
}
void arm_dcache_flush_delete(void *data, unsigned size) { arm_dcache_delete(data, size); }
void usb_receive(unsigned ep, transfer_t *td) {
  assert(ep == 5 && td->payload == last_cache && last_size == mps);
  rx[td->callback_param] = td;
}
void usb_transmit(unsigned ep, transfer_t *td) {
  assert(ep == 5 && td->payload == last_cache && last_size == (td->status >> 16));
  tx[td->callback_param] = td;
}

void testVendorBulk() {
  using namespace vendor;
  TeensyVendorByteStream stream;
  assert(!startBulk());
  usb_configuration = 1;
  std::array<std::uint8_t, 1050> bytes{};
  for (unsigned speed : {0U, 1U}) {
    usb_high_speed = static_cast<std::uint8_t>(speed);
    assert(startBulk() && !startBulk() && stream.sessionOpen());
    assert(mps == (speed ? 512U : 64U));
    for (unsigned i = 0; i < 2; ++i) {
      // Host completes a ZLP followed by a fragmented read of four bytes.
      rx[i]->status = (mps - 4U * i) << 16;
      std::memcpy(rx[i]->payload, "bulk", 4);
      rx_callback(rx[i]);
    }
    assert(stream.available() == 4);
    assert(stream.read(bytes.data(), 1) == 1 && bytes[0] == 'b');
    assert(stream.read(bytes.data(), 8) == 3 && bytes[2] == 'k');
    assert(stream.available() == 0);
    bytes[0] = 72;
    assert(stream.write(bytes.data(), bytes.size()) == 1024);
    bytes[0] = 8;
    assert(static_cast<std::uint8_t *>(tx[0]->payload)[0] == 72);
    assert(stream.write(bytes.data(), 17) == 17);
    assert(stream.availableForWrite() == 0 && stream.write(bytes.data(), 4) == 0);
    tx[0]->status = 0;
    tx_callback(tx[0]);
    assert(stream.availableForWrite() == 1024);
    assert(stream.write(bytes.data(), 7) == 7);
    // A late retire without its IRQ still counts as completed.
    tx[1]->status = 0;
    thingdaq_vendor_bus_event(static_cast<unsigned>(EndReason::kBusReset));
    tx_callback(tx[1]);
    assert(!stream.sessionOpen() && !finishCancel() && !startBulk());
    USB1_ENDPTFLUSH = 0;
    USB1_ENDPTPRIME = 1U << 5;
    assert(!finishCancel() && USB1_ENDPTFLUSH);
    USB1_ENDPTPRIME = USB1_ENDPTFLUSH = 0;
    assert(finishCancel() && !rx_callback && !tx_callback && unconfirmedTxBytes() == 7);
    USB1_ENDPTCTRL5 = USB_ENDPTCTRL_TXS;
    assert(!startBulk());
    USB1_ENDPTCTRL5 = 0;
  }
}

void testVendorLease() {
  using namespace thingdaq::usb;
  TeensyVendorByteStream stream;
  std::array<std::uint8_t, 64> reply{};
  auto request = [&](unsigned code, unsigned token, unsigned size = 8) {
    return thingdaq_vendor_request(code, token, size, reply.data()) == size;
  };
  assert(!request(0x30, 0));  // boot not complete
  assert(!stream.recoveryPending() && request(0x30, 0) && !reply[1]);
  assert(!request(0x31, 0) && !request(0x31, 1, 7) && !stream.sessionOpen());
  systick_millis_count = 0xFFFFFF00U;
  assert(request(0x31, 1) && reply[1] == 1 && reply[2] == 1);
  assert(!request(0x31, 1) && !request(0x31, 2) && !request(0x33, 2));
  for (unsigned i = 0; i < 10; ++i) {
    systick_millis_count += 1000;
    assert(request(0x32, 1) && !stream.recoveryPending());
  }
  systick_millis_count += 4999;
  assert(!stream.recoveryPending());
  ++systick_millis_count;
  assert(!request(0x32, 1) && stream.recoveryPending() && !stream.sessionOpen());
  SessionRunSummary run{37, 0, 8, 16, 2, 3, 1, 0};
  stream.finishRecovery(run);  // DMA flush not done
  assert(!request(0x31, 2) && !request(0x34, 1, 64));
  USB1_ENDPTFLUSH = 0;
  stream.finishRecovery(run);
  assert(request(0x31, 2) && !request(0x32, 1) && !request(0x33, 1));
  assert(request(0x34, 1, 64) && reply[0] == 1 && reply[1] == 2 && reply[8] == 37);
  assert(reply[16] == 8 && reply[24] == 16 && reply[32] == 2 && reply[40] == 3);
  assert(request(0x33, 2) && reply[1] == 2);
  USB1_ENDPTFLUSH = 0;
  stream.finishRecovery(run);  // no run in generation 2
  assert(request(0x34, 2, 64) && reply[1] == 1 && reply[8] == 0);
  for (unsigned event = 3; event <= 6; ++event) {
    assert(request(0x31, event));
    thingdaq_vendor_bus_event(event);
    assert(!stream.sessionOpen() && stream.recoveryPending() && !request(0x32, event));
    USB1_ENDPTFLUSH = 0;
    stream.finishRecovery(run);
    assert(request(0x34, event, 64) && reply[1] == event);
  }
}
#endif
