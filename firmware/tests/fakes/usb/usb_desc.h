#pragma once
#define VENDOR_ID 0x16C0U
#if defined(USB_THINGDAQ_COMPOSITE)
#define PRODUCT_ID 0x04F2U
#define THINGDAQ_BULK_ENDPOINT 5
#else
#define PRODUCT_ID 0x0483U
#endif
