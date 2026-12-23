"""Installed host projection of experiments/composite-usb.json (verified by tests)."""

REVISION = 2
LANDING_URL = "https://daq.thingdone.com/app/"
# v1.3.1 shares the pair. Recovery also checks the assigned serial and INFO build.
V131_COMPOSITE = (0x16C0, 0x04F2)
VID = 0x16C0
PID = 0x04F2
CONFIGURATION = 1
INTERFACE = 2
ALTERNATE = 0
CLASS_CODES = (0xFF, 0, 0)
BULK_IN = 0x85
BULK_OUT = 0x05
FULL_SPEED_PACKET = 64
HIGH_SPEED_PACKET = 512
SESSION_VERSION = 1
KEEPALIVE_MS = 1000
LEASE_MS = 5000
