#pragma once
#include <cstdint>

// Native fake keeps full-width pointers and a cache-line-sized dTD.
struct alignas(32) transfer_t {
  void *payload;
  std::uint32_t status, callback_param;
};
using UsbCallback = void (*)(transfer_t *);
#define FLASHMEM
#define USB_ENDPTCTRL_TXS (1U << 16)
#define USB_ENDPTCTRL_RXS 1U
inline unsigned USB1_ENDPTFLUSH, USB1_ENDPTPRIME, USB1_ENDPTSTATUS;
inline unsigned USB1_ENDPTCTRL5;
// Hardware raises bits on retirement. CPU writes acknowledge only the set bits.
struct FakeEndpointComplete {
  unsigned pending = 0;
  void operator=(unsigned mask) { pending &= ~mask; }
};
inline FakeEndpointComplete USB1_ENDPTCOMPLETE;
void usb_config_rx(unsigned, unsigned, int, UsbCallback);
void usb_config_tx(unsigned, unsigned, int, UsbCallback);
void usb_prepare_transfer(transfer_t *, void *, unsigned, unsigned);
void usb_receive(unsigned, transfer_t *);
void usb_transmit(unsigned, transfer_t *);
void arm_dcache_delete(void *, unsigned);
void arm_dcache_flush_delete(void *, unsigned);
