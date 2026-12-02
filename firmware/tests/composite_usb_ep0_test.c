// Run the pinned SETUP dispatcher and dTD priming code with host-side registers.
#include <assert.h>
#include "imxrt.h"

static volatile uint32_t *prime_register(void);
static void record_flush(const void *buffer, uint32_t length);
static uint32_t control[8], complete, interrupts, usb_status, ep_status;
static volatile uint32_t ep_flush;
static int flush_stuck;
static uint32_t last_flush_mask;
static volatile uint32_t *flush_register(void)
{
	if (ep_flush) last_flush_mask = ep_flush;
	if (!flush_stuck) ep_flush = 0;
	return &ep_flush;
}

#undef USB1_ENDPTPRIME
#undef USB1_ENDPTCOMPLETE
#undef USB1_ENDPTSTATUS
#define USB1_ENDPTSTATUS ep_status
#undef USB1_ENDPTFLUSH
#define USB1_ENDPTFLUSH (*flush_register())
#undef USB1_ENDPTCTRL2
#undef USB1_ENDPTCTRL3
#undef USB1_ENDPTCTRL4
#define USB1_ENDPTCTRL2 control[2]
#define USB1_ENDPTCTRL3 control[3]
#define USB1_ENDPTCTRL4 control[4]
#undef USB1_ENDPTCTRL5
#define USB1_ENDPTCTRL5 control[5]
#undef USB1_ENDPTCTRL0
#undef USB1_USBINTR
#undef USB1_USBSTS
#undef __disable_irq
#undef __enable_irq
#define USB1_ENDPTPRIME (*prime_register())
#define USB1_ENDPTCOMPLETE complete
#define USB1_ENDPTCTRL0 control[0]
#define USB1_USBINTR interrupts
#define USB1_USBSTS usb_status
#define __disable_irq() ((void)0)
#define __enable_irq() ((void)0)
#define arm_dcache_flush_delete record_flush
#include "usb.c"
#include "usb_names.h"

volatile uint32_t systick_millis_count, usb_cdc_line_rtsdtr_millis;
volatile uint8_t usb_cdc_line_rtsdtr;
uint32_t usb_cdc_line_coding[2];
static unsigned configurations;
void usb_serial_configure(void) { ++configurations; }
static unsigned vendor_calls, last_bus_event;
void thingdaq_vendor_bus_event(unsigned reason) { last_bus_event = reason; }
unsigned thingdaq_vendor_request(unsigned code, unsigned token, unsigned length, void *data)
{
	++vendor_calls;
	if (!(code == 0x30 && token == 0 && length == 8) &&
	    !(code == 0x35 && token == 1 && length == 168)) return 0;
	memset(data, 0x5A, length);
	return length;
}

// Exercise both ZLP decisions with a real, max-packet-sized string override.
struct usb_string_descriptor_struct usb_string_product_name = {64, 3, {[30] = 'X'}};

static uint32_t primes[2], lengths[2], prime_count, flushed;

static volatile uint32_t *prime_register(void)
{
	static volatile uint32_t bits;
	if (bits) {
		assert(prime_count < 2);
		assert(bits == 1 || bits == (1u << 16));
		uint32_t next = endpoint_queue_head[bits >> 16].next;
		const transfer_t *td = (const transfer_t *)(uintptr_t)next;
		assert(td == &endpoint0_transfer_data || td == &endpoint0_transfer_ack);
		primes[prime_count] = bits;
		lengths[prime_count++] = td->status >> 16;
		bits = 0; // the controller consumed this prime
	}
	return &bits;
}

static void record_flush(const void *buffer, uint32_t length)
{
	assert(buffer == usb_descriptor_buffer && ((uintptr_t)buffer % 32) == 0);
	assert(length && length <= sizeof(usb_descriptor_buffer));
	flushed = length;
}

static void request(uint16_t type, uint16_t value, uint16_t index, uint16_t length)
{
	setup_t setup = {.wRequestAndType = type, .wValue = value, .wIndex = index, .wLength = length};
	prime_count = flushed = control[0] = 0;
	memset(usb_descriptor_buffer, 0xA5, sizeof(usb_descriptor_buffer));
	endpoint0_setup(setup.bothwords);
}

static void expect_stall(uint16_t type, uint16_t value, uint16_t index, uint16_t length)
{
	request(type, value, index, length);
	assert(control[0] == (USB_ENDPTCTRL_RXS | USB_ENDPTCTRL_TXS));
	assert(prime_count == 0 && flushed == 0);
	for (unsigned i = 0; i < sizeof(usb_descriptor_buffer); ++i) {
		assert(usb_descriptor_buffer[i] == 0xA5);
	}
}

static void check_descriptor(uint16_t type, uint16_t value, uint16_t index,
                             const uint8_t *source, unsigned size)
{
	const unsigned requested[] = {0, 1, 5, 64, size, size + 1, 65535};
	for (unsigned i = 0; i < sizeof(requested) / sizeof(requested[0]); ++i) {
		unsigned n = requested[i] < size ? requested[i] : size;
		request(type, value, index, requested[i]);
		assert(!control[0] && flushed == n);
		if (n) {
			assert(prime_count == 2 && primes[0] == (1u << 16) && primes[1] == 1);
			assert(lengths[0] == n && lengths[1] == 0);
			assert(endpoint0_transfer_data.pointer0 == (uintptr_t)usb_descriptor_buffer);
			assert(!!(endpoint_queue_head[1].config & (1u << 29)) == (n == requested[i]));
		} else {
			assert(prime_count == 1 && primes[0] == (1u << 16) && lengths[0] == 0);
		}
		for (unsigned j = 0; j < sizeof(usb_descriptor_buffer); ++j) {
			uint8_t expected = j < n ? source[j] : 0xA5;
			if (value == 0x0700 && j == 1 && j < n) expected = 7;
			assert(usb_descriptor_buffer[j] == expected);
		}
	}
}

int main(void)
{
	expect_stall(0x30C0, 0, 2, 8);
	expect_stall(0x3041, 0, 2, 8);
	expect_stall(0x30C1, 0, 1, 8);
	expect_stall(0x30C1, 0, 0x102, 8);
	expect_stall(0x30C1, 0, 2, 257);
	assert(vendor_calls == 0);
	request(0x30C1, 0, 2, 8);
	assert(vendor_calls == 1 && flushed == 8 && lengths[0] == 8);
	expect_stall(0x35C1, 1, 1, 168);
	expect_stall(0x35C1, 2, 2, 168);
	request(0x35C1, 1, 2, 168);
	assert(prime_count == 2 && flushed == 168 && lengths[0] == 168);
	expect_stall(0x31C1, 2, 2, 8);
	flush_stuck = 1;
	expect_stall(0x0900, 1, 0, 0);
	flush_stuck = 0;
	assert(!configurations && !usb_configuration);
	ep_status = 1 << 5;
	expect_stall(0x0900, 1, 0, 0);
	assert(!configurations && !usb_configuration);
	ep_status = 0;
	request(0x0900, 1, 0, 0);
	assert(configurations == 1 && usb_configuration == 1);
	request(0x0900, 0, 0, 0);
	assert(last_bus_event == 4 && !usb_configuration && !control[5]);
	request(0x0900, 1, 0, 0);
	assert(configurations == 2 && usb_configuration == 1);
	request(0x0302, 0, 0x85, 0);
	assert(last_bus_event == 6 && (control[5] & USB_ENDPTCTRL_TXS));
	request(0x0102, 0, 0x85, 0);
	assert(!(control[5] & USB_ENDPTCTRL_TXS) && (control[5] & USB_ENDPTCTRL_TXR));
	request(0x0680, 0x0F00, 0, 65535);
	assert(flushed == 57 && usb_descriptor_buffer[1] == 15);
	// Issue the same setup packets a host constructs from the two BOS capabilities.
	assert(usb_descriptor_buffer[0] == 5);
	const uint8_t *web = usb_descriptor_buffer + usb_descriptor_buffer[0];
	assert(web[0] == 24);
	const uint8_t *ms = web + web[0];
	assert(ms[0] == 28);
	uint16_t get_url = (web[22] << 8) | 0xC0;
	uint16_t landing_page = web[23];
	uint16_t get_os_set = (ms[26] << 8) | 0xC0;
	uint16_t set_length = ms[24] | (ms[25] << 8);
	assert(get_url != get_os_set && landing_page != 0);
	request(get_os_set, 0, 7, 65535);
	assert(flushed == set_length && usb_descriptor_buffer[0] == 10);
	request(get_url, landing_page, 2, 65535);
	assert(flushed == 18 && usb_descriptor_buffer[1] == 3);
	request(0x0680, 0x0302, 0x0409, 65);
	assert(flushed == 64 && !(endpoint_queue_head[1].config & (1u << 29)));
	unsigned entries = 0;
	for (const usb_descriptor_list_t *d = usb_descriptor_list; d->addr; ++d) {
		uint16_t type = d->vendor_request ? (d->vendor_request << 8 | 0xC0) : 0x0680;
		unsigned size = d->length ? d->length : d->addr[0];
		for (usb_high_speed = 0; usb_high_speed <= 1; ++usb_high_speed) {
			const uint8_t *src = d->addr;
			if (d->wValue == 0x0200 || d->wValue == 0x0700) {
				src = ((d->wValue == 0x0200) == usb_high_speed)
					? usb_config_descriptor_480 : usb_config_descriptor_12;
			}
			check_descriptor(type, d->wValue, d->wIndex, src, size);
		}
		++entries;
	}
	assert(entries == 11);
	expect_stall(0x0681, 0x0F00, 0, 32);
	expect_stall(0x0680, 0x0F01, 0, 32);
	expect_stall(0x0680, 0x0F00, 1, 32);
	expect_stall(0x0680, 0, 7, 32);
	expect_stall(0x22C0, 0x0F00, 0, 32);
	expect_stall(0x2240, 0, 7, 32);
	expect_stall(0x22C1, 0, 7, 32);
	expect_stall(0x22C0, 1, 7, 32);
	expect_stall(0x22C0, 0, 0x107, 32);
	expect_stall(0x21C0, 0, 7, 32);
	expect_stall(0x21C0, 0x0101, 2, 32);
	expect_stall(0x21C0, 1, 3, 32);
	expect_stall(0xF8C0, 0, 4, 32);
	expect_stall(0x21C0, 1, 7, 0);
	expect_stall(0x23C0, 0, 7, 65535);
	expect_stall(0x2221, 3, 2, 0);
	expect_stall(0x2221, 3, CDC_STATUS_INTERFACE, 1);
	expect_stall(0x2321, 1, 2, 0);
	expect_stall(0x2321, 1, CDC_STATUS_INTERFACE, 1);
	expect_stall(0x2021, 0, 2, 7);
	expect_stall(0x2021, 1, CDC_STATUS_INTERFACE, 7);
	expect_stall(0x2021, 0, CDC_STATUS_INTERFACE, 6);
	expect_stall(0x2021, 0, CDC_STATUS_INTERFACE, 65535);
	assert(usb_cdc_line_rtsdtr == 0 && usb_reboot_timer == 0);

	request(0x2321, 1, CDC_STATUS_INTERFACE, 0);
	assert(!control[0] && prime_count == 1 && primes[0] == (1u << 16) && lengths[0] == 0);

	// EP5 can stay primed across a CDC epoch. Flush only CDC directions.
	ep_status = (1u << 5) | (1u << 21);
	unsigned old_generation = thingdaq_cdc_generation;
	unsigned old_configurations = configurations;
	request(0x2221, 3, CDC_STATUS_INTERFACE, 0);
	assert(usb_cdc_line_rtsdtr == 3 && prime_count == 1 && primes[0] == (1u << 16));
	assert(thingdaq_cdc_generation == old_generation + 1 && configurations == old_configurations + 1);
	assert(last_flush_mask == ((1u << CDC_RX_ENDPOINT) | (1u << (16 + CDC_TX_ENDPOINT))
	                  | (1u << (16 + CDC_ACM_ENDPOINT))));
	request(0x2221, 1, CDC_STATUS_INTERFACE, 0); // RTS only
	assert(thingdaq_cdc_generation == old_generation + 1 && configurations == old_configurations + 1);
	request(0x2221, 0, CDC_STATUS_INTERFACE, 0);
	request(0x2221, 1, CDC_STATUS_INTERFACE, 0);
	assert(thingdaq_cdc_generation == old_generation + 3 && configurations == old_configurations + 3);
	assert(last_bus_event == 6 && ep_status == ((1u << 5) | (1u << 21)));
	request(0x2021, 0, CDC_STATUS_INTERFACE, 7);
	assert(prime_count == 2 && primes[0] == 1 && lengths[0] == 7);
	assert(primes[1] == (1u << 16) && lengths[1] == 0);
	endpoint0_buffer[0] = 134;
	endpoint0_complete();
	assert(usb_cdc_line_coding[0] == 134 && usb_reboot_timer == 80);
	assert(interrupts & USB_USBINTR_SRE);
	return 0;
}
