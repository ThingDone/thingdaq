// Run the pinned SETUP dispatcher and dTD priming code with host-side registers.
#include <assert.h>
#include <setjmp.h>
static jmp_buf bootloader;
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

static uint32_t setup_status, command, port, device_address;
static unsigned reboots, completions, tripwire_losses;
static int lose_tripwire;
static uint32_t *command_register(void)
{
	if (lose_tripwire && (command & USB_USBCMD_SUTW)) {
		command &= ~USB_USBCMD_SUTW;
		assert(++tripwire_losses <= 32);
	}
	return &command;
}
#undef USB1_ENDPTSETUPSTAT
#undef USB1_USBCMD
#undef USB1_PORTSC1
#undef USB1_DEVICEADDR
#undef ARM_DWT_CYCCNT
#define USB1_ENDPTSETUPSTAT setup_status
#define USB1_USBCMD (*command_register())
#define USB1_PORTSC1 port
#define USB1_DEVICEADDR device_address
#define ARM_DWT_CYCCNT 0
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
#include "host_usb.c"
#include "usb_names.h"

volatile uint32_t systick_millis_count, usb_cdc_line_rtsdtr_millis;
volatile uint8_t usb_cdc_line_rtsdtr;
uint32_t usb_cdc_line_coding[2];
static unsigned configurations;
void usb_serial_configure(void) { ++configurations; }
void usb_serial_reset(void) {}
static unsigned vendor_calls, last_bus_event;
static unsigned resets;
void thingdaq_vendor_bus_event(unsigned reason)
{
	last_bus_event = reason;
	if (reason == 3) ++resets;
}
unsigned thingdaq_vendor_request(unsigned code, unsigned token, unsigned length, void *data)
{
	++vendor_calls;
	if (!(code == 0x30 && token == 0 && length == 8) &&
	    !(code == 0x32 && token == 1 && length == 8) &&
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
	assert(length);
	flushed = length;
}

#ifdef USB_THINGDAQ_COMPOSITE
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

static void check_composite(void)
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
	assert(flushed == 25 && memcmp(usb_descriptor_buffer, "\x19\x03\x01" "daq.thingdone.com/app/", 25) == 0);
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
}
#endif

static void queue_setup(uint16_t type, uint16_t value, uint16_t index, uint16_t length)
{
	setup_t setup = {.wRequestAndType = type, .wValue = value, .wIndex = index, .wLength = length};
	endpoint_queue_head[0].setup0 = setup.word1;
	endpoint_queue_head[0].setup1 = setup.word2;
	setup_status = 1;
	prime_count = flushed = control[0] = 0;
}

static void interrupt(uint32_t flags)
{
	usb_status |= flags;
	if (!setjmp(bootloader)) usb_isr();
	assert(!usb_status && !setup_status && !complete);
}

enum { EP0_IN = 1u << 16, ACTIVE = 1u << 7, IOC = 1u << 15 };

static void check_line_coding(unsigned next, uint32_t data, uint32_t ack,
                              uint32_t pending, unsigned success)
{
	static const uint8_t coding[] = {134, 0, 0, 0, 0, 0, 8};
	usb_configuration = usb_cdc_line_rtsdtr = 1;
	usb_cdc_line_coding[0] = 115200;
	interrupts = sof_usage = usb_reboot_timer = reboots = completions = 0;
	queue_setup(0x2021, 0, CDC_STATUS_INTERFACE, 7);
	interrupt(USB_USBSTS_UI);
	assert(prime_count == 2 && primes[0] == 1 && lengths[0] == 7);
	assert(primes[1] == EP0_IN && lengths[1] == 0 && endpoint0_notify_mask == EP0_IN);
	assert(endpoint0_transfer_data.pointer0 == (uintptr_t)endpoint0_buffer);
	assert(endpoint0_transfer_ack.status == (ACTIVE | IOC));
	memcpy(endpoint0_buffer, coding, sizeof(coding));
	endpoint0_transfer_data.status = data;
	endpoint0_transfer_ack.status = IOC | ack;
	complete = pending;
	unsigned calls = vendor_calls;
	if (next == 0x32C1) queue_setup(next, 1, 2, 8);
	else if (next) queue_setup(next, 0, CDC_STATUS_INTERFACE, 0);
	interrupt(USB_USBSTS_UI);
	assert(!control[0] && !endpoint0_notify_mask);
	assert(completions == success);
	assert(usb_cdc_line_coding[0] == (success ? 134 : 115200));
	if (success) assert(!memcmp(usb_cdc_line_coding, coding, sizeof(coding)));
	assert(usb_cdc_line_rtsdtr == (next != 0x2221));
	if (next == 0x32C1) {
		assert(vendor_calls == calls + 1 && prime_count == 2 && flushed == 8);
		assert(primes[0] == EP0_IN && lengths[0] == 8 && primes[1] == 1 && !lengths[1]);
	} else if (next) {
		assert(prime_count == 1 && primes[0] == EP0_IN && !lengths[0]);
	}
	// A later completion for the next request must not replay the old one.
	if (next) complete = next == 0x32C1 ? 1 : EP0_IN;
	interrupt(USB_USBSTS_UI);
	assert(completions == success && usb_reboot_timer == 80 * success);
	assert(!!(interrupts & USB_USBINTR_SRE) == success);
	for (unsigned i = 0; i < 80; ++i) {
		assert(!reboots);
		interrupt(USB_USBSTS_SRI);
	}
	assert(reboots == success && !usb_reboot_timer && !(interrupts & USB_USBINTR_SRE));
}

#ifdef USB_THINGDAQ_COMPOSITE
static unsigned bulk_calls;
static transfer_t bulk;
static void bulk_done(transfer_t *transfer)
{
	assert(transfer == &bulk);
	++bulk_calls;
}

static void check_bus_events(int stuck, int tripwire)
{
	resets = bulk_calls = tripwire_losses = 0;
	usb_configuration = 1;
	usb_high_speed = 0;
	port = USB_PORTSC1_CCS | USB_PORTSC1_HSP;
	usb_reboot_timer = 80;
	usb_start_sof_interrupts(NUM_INTERFACE);
	usb_config_rx(5, 512, 0, bulk_done);
	bulk.next = 1;
	endpoint_queue_head[10].first_transfer = endpoint_queue_head[10].last_transfer = &bulk;
	complete = 1u << 5;
	flush_stuck = stuck;
	lose_tripwire = tripwire;
	queue_setup(0x2321, 0, CDC_STATUS_INTERFACE, 0);
	interrupt(USB_USBSTS_UI | USB_USBSTS_URI | USB_USBSTS_PCI | USB_USBSTS_SRI);
	assert(tripwire_losses == (tripwire ? 32 : 0));
	assert(control[0] == ((stuck || tripwire) ? (USB_ENDPTCTRL_RXS | USB_ENDPTCTRL_TXS) : 0));
	assert(prime_count == ((stuck || tripwire) ? 0 : 1));
	assert(resets == 1 && last_bus_event == 3 && bulk_calls == 1);
	assert(!usb_configuration && usb_high_speed && usb_reboot_timer == 79);
	flush_stuck = lose_tripwire = 0;
	interrupt(0);
	assert(resets == 1 && bulk_calls == 1 && usb_reboot_timer == 79);
}
#endif

int main(void)
{
#ifdef USB_THINGDAQ_COMPOSITE
	check_composite();
	check_bus_events(0, 0);
	check_bus_events(1, 0);
	check_bus_events(0, 1);
	check_line_coding(0x32C1, 0, 0, EP0_IN, 1);
#endif
	check_line_coding(0, 0, 0, EP0_IN, 1);
	check_line_coding(0x2321, 0, 0, EP0_IN, 1);
	check_line_coding(0x2221, 0, 0, EP0_IN, 1);
	check_line_coding(0x2321, 0, 0, 1, 0); // OUT only, no status ACK
	check_line_coding(0x2321, 0, ACTIVE, 0, 0); // aborted by SETUP
	const uint32_t invalid[] = {1u << 16, ACTIVE, 1u << 6, 1u << 5, 1u << 3};
	for (unsigned i = 0; i < sizeof(invalid) / sizeof(invalid[0]); ++i) {
		// Residual length, active, halted, data buffer error, transaction error.
		check_line_coding(0x2321, invalid[i], 0, EP0_IN, 0);
		check_line_coding(0x2321, 0, invalid[i], EP0_IN, 0);
		check_line_coding(0, invalid[i], 0, EP0_IN, 0);
	}
	return 0;
}
