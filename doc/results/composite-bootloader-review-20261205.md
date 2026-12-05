---
type: report
title: Composite CDC 134-baud bootloader review
created: 2026-12-05
tags: [usb, firmware, bootloader, code-review]
related: ['[[native-usb-rig-interface-20261205]]', '[[native-usb-retest-20261204]]']
---

# Composite CDC 134-baud bootloader review

**A completed 134-baud request can be lost before the reboot timer is armed.**
Execution of the retained ARM firmware in Unicorn reproduces this when a new
SETUP and the previous line-coding completion are pending together. The same
ordering defect reproduces in the Serial control image: it is an inherited core
bug exposed to additional traffic in the composite design, not proof of a newly
introduced regression or the cause of the rig incident.

A separate composite-only error path discards already-acknowledged bus reset,
port-change and SOF events. Both deserve correction. Neither requires removing
the baud-134 handler to cause trouble.

No rig access, firmware flashing, hardware tests or production firmware changes
were performed. The rig is undergoing an upgrade; physical confirmation remains
pending.

## Scope and identities

- Reviewed `experiment/composite-webusb` at `e9929bd`, against main `48c20a9`.
- Retained composite build: `thingdaq-d95b3ca4a3885a0b`, source `8e11fdd`,
  ELF SHA-256 `a51ab8070d1ef7bb71779ede395dfc55bd78b4376042e6db6a8748aabc5760ae`.
- Retained Serial control ELF SHA-256:
  `0d5bd3512075f6de67edba6b9f7089e9819d7f1322721ec69099c40c22d1d4aa`.
- Firmware sketch, source and core patches have no changes between `8e11fdd`
  and `e9929bd`. Both ELF hashes match their retained manifests.
- Pinned core: Teensy 1.62.0. The patched platform fingerprint is
  `35d821d6f892d3763196d7b5b08e3aea0ebc6b789f448a2331b64ada2993034d`.

Generated-core line references below refer to `cores/teensy4/usb.c` in that
retained patched platform. The local platform is beneath
`.maestro/playbooks/2026-12-02-Teensydaq/Working/phase07-local-8e11fdd/builds/rates/teensy-core-fry6y0ku/data/packages/teensy/hardware/avr/1.62.0`.

## Findings

### P1: Completed SET_LINE_CODING can be silently discarded

**Location:** generated `usb.c:338–358`, `usb.c:992–996`,
`usb.c:1017–1031`; the affected ISR ordering appears in
`firmware/patches/teensy-1.62.0/composite-usb/0003-thingdaq-bulk.patch:44–62`.

The core applies the new baud rate in `endpoint0_complete()`, after the IN status
stage. Its ISR processes SETUP before pending completions. Processing a new
SETUP flushes EP0, clears `endpoint0_notify_mask`, and dispatches the new request.
Priming that request also writes EP0 bits to the W1C completion register. The
later completion check can therefore no longer call the old line-coding handler.

Reproducer state: the 7-byte payload contains `86 00 00 00 00 00 08`, both old
dTDs have completed successfully, EP0 IN completion is pending, and the next
valid CDC SETUP is waiting. The exact composite ELF leaves the stored rate at
115200 and reboot timer at zero. Eighty additional SOFs never reach
`_reboot_Teensyduino_()`. Without the competing SETUP, the same ELF stores 134,
arms 80 ticks, and reaches the bootloader entry function.

The Serial control ELF has the same failure. Composite introduces an independent
vendor control client and additional foreground USB1 masking; these provide
plausible opportunities to coalesce events. The experiment establishes the
failure for the supplied event ordering, not how often that ordering occurs on
the rig. A DTR/RTS change, another line-coding request or a vendor request should
be included in the eventual physical stress cases; the replay uses SEND_BREAK
to isolate the common SETUP ordering without unrelated reconfiguration.

**Correction:** preserve and service a completed old control transaction before
flushing/reusing its descriptors and notification state for a new SETUP. Verify
that the old transfer actually completed without error; do not commit an
aborted or short line-coding payload merely because another SETUP arrived.
Keep bootloader transition deferred until the status stage is acknowledged.

### P2: Composite EP0 failure returns drop unrelated USB events

**Location:** `0003-thingdaq-bulk.patch:39,49`; generated `usb.c:330,340`.

The ISR reads USBSTS and acknowledges the entire snapshot before processing
SETUP. The composite additions return from the entire interrupt service on
SETUP-tripwire exhaustion or EP0 flush timeout. URI, PCI, SRI and timer events
already present in that snapshot are then skipped, despite having been cleared
in hardware. Reset cleanup and speed/session state can remain stale.

With an injected stuck EP0 flush and simultaneous UI/URI/PCI/SRI, exact-ELF
execution returns with configuration still 1, high-speed state still 0, no reset
callback, and the reboot timer still 80. The successful-flush control clears
configuration, updates speed, calls the reset callback and decrements to 79.
USBSTS is zero in both cases: the missed events cannot be recovered by rereading
that register.

**Do not overstate the reboot effect:** a single lost SOF delays an already-armed
reboot. The replay proves subsequent SOFs still reach the bootloader. A permanent
failure needs additional conditions, such as repeated failures, lost reset
recovery, or the unarmed timer in the first finding.

**Correction:** abort/stall the failed EP0 operation but continue handling the
remaining status snapshot. Retain bounded waits; an unbounded polling loop
would reintroduce an ISR hang.

### P2: Current baud-134 test bypasses the failure boundary

**Location:** `firmware/tests/composite_usb_ep0_test.c:244–250`.

The test submits a valid SET_LINE_CODING setup, writes 134 into the buffer, then
calls `endpoint0_complete()` directly. It proves handler behavior but never
executes ISR completion dispatch, coalesced SETUP processing, the SOF countdown,
or the final bootloader call. Its passing result cannot establish reliable
134-baud reboot. The existing descriptor suite still passes all eight tests
with the failures above present.

Extend coverage through the ISR, including completed versus aborted old
transactions, successive SETUPs, pending non-control events on error exits, and
the bootloader call after SOF ticks. The retained ELF replay supplies immediate
diagnostic coverage without touching hardware.

## What the review rules out, and what remains uncertain

The composite defines CDC control interface 0 and accepts the standard
`bmRequestType=0x21`, `bRequest=0x20`, `wValue=0`, `wIndex=0`, `wLength=7`
request. The stored baud comparison remains 134. With three interfaces, the
reserved SOF usage bit is bit 3 and fits the byte mask. Vendor requests use
different request/type pairs, so WebUSB request number `0x21` and Microsoft
request number `0x22` do not collide with CDC requests.

The reboot handler does not depend on application CDC query handling, DTR,
vendor ownership or the acquisition loop. The guarded foreground writes check
immediate buffer capacity; the reviewed vendor paths do not show an obvious
new indefinite wait with USB1 disabled. Hardware interrupt starvation or timing
failures remain unmeasured. The 4096-iteration EP0 timeout and DTR-triggered CDC
queue retirement merit timing instrumentation, but source inspection alone
does not prove they expire during normal operation.

The host-side PID mismatch remains an independent explanation for the prior
loader failure: upstream Linux `teensy_loader_cli` opens `16c0:0483` in
`soft_reboot()`, then sends the 134-baud request. It will not target composite
PID `04f2` through that path. This says nothing about a separately issued tty
134 request reaching the firmware. [Upstream loader source](https://github.com/PaulStoffregen/teensy_loader_cli/blob/master/teensy_loader_cli.c#L311)

The prior [native retest report](native-usb-retest-20261204.md) and retained
[December 4 peer review](native-usb-review-20261204.txt) described the firmware
path as intact. That was valid about the handler's presence, but too broad as
an end-to-end reliability conclusion. This review narrows that claim.

## Independent review and host-side amplification

Consulted the requested peer, registered as `thingdaq_opusz`. Their independent
host C harness executes the real generated `usb_isr` with fake registers. It
reproduces the lost completion with a following `SET_CONTROL_LINE_STATE(0)` in
both personalities and with vendor KEEPALIVE in composite. It also reproduces
the composite early-return loss and confirms countdown resumes on the next SOF.
This independently corroborates the ARM ELF replay using a different harness.
The peer also reviewed the ELF replay itself and confirmed its queue-head
offset, W1C modeling, valid competing SETUP and completion-only control.
Their retained scratch harness is
`.maestro/playbooks/2026-12-02-Teensydaq/Working/native-retest-20261204/opusz-ep0-race/race.c`.

We agree the handler and interrupt-mask restoration are present, the
lost-completion mechanism is real, and the observed rig incident still lacks
proof that a 134 request reached the device. The peer rates the event-ordering
bug medium/intermittent and the timeout exits low robustness risk, noting that
host re-enumeration and SET_CONFIGURATION can recover reset cleanup. The P1
above prioritizes correcting silently acknowledged bootloader requests before
qualification; it does not assert frequent failures.

The peer also raised Linux line-coding caching. Primary-source verification
confirms that upstream `acm_tty_set_termios()` only sends SET_LINE_CODING when
the coding changes, updates its cache before sending, and does not check the
send result there. Consequently an unchanged 134 setting can produce no new
request after a failed or device-side-discarded attempt. This can make a single
lost request appear persistent. Retry by changing to another rate first, then
134, and verify the transfer on the bus. The rig's installed kernel version
was not inspected. [Linux CDC ACM source](https://github.com/torvalds/linux/blob/master/drivers/usb/class/cdc-acm.c#L1073)

The peer's separate suggestion that a DTR-control stall necessarily prevents
tty open is not established: current upstream `acm_port_dtr_rts()` only logs
the failure. Composite DTR queue retirement remains a timing/error-path test
target, not a confirmed bootloader blocker.

## Local reproduction and limitations

[Replay tool](../../firmware/tools/replay_usb_bootloader.py),
[recorded output](composite-bootloader-review-20261205.json).

```bash
W=.maestro/playbooks/2026-12-02-Teensydaq/Working/phase07-local-8e11fdd/builds
.venv/bin/python firmware/tools/replay_usb_bootloader.py \
  --elf "$W/rates/teensy-core-fry6y0ku/artifacts/firmware.ino.elf" --composite
.venv/bin/python firmware/tools/replay_usb_bootloader.py \
  --elf "$W/serial/teensy-core-7ovzckhx/artifacts/firmware.ino.elf"
```

The tool requires `unicorn` and `pyelftools`, already present in the local
environment. It follows the existing `replay_usb_autoflush.py` approach: load
the ELF's actual instructions/data, model USB W1C registers and immediate
controller handshakes, inject event state, then execute `usb_isr`. The vendor
bus-event callback is recorded and stubbed; endpoint cleanup is outside this
experiment. Execution stops at `_reboot_Teensyduino_`, without emulating the
physical programming chip or ROM. There is no hardware, bus timing, NVIC
scheduling, or full USB-controller simulation. The replay injects the completed
line-coding state rather than driving its initial SETUP and data stages;
the peer C harness separately exercises the initial setup dispatcher.
Retained ELFs are local build artifacts, not newly committed binaries.

Six scenarios pass their diagnostic assertions: two on Serial and four on
composite. The reproduced failures are expected observations, not passing
firmware qualification. Existing descriptor/EP0 tests: eight passed. Ruff and
diff checks cover the new replay tool and report changes. Documentation
integrity: seven tests and 1,424 subtests passed.

## First physical checks after the upgrade

1. Capture USB control traffic while requesting 134 on the owned composite
   tty, first changing to 115200 to defeat a cached 134 setting. Confirm the
   exact seven bytes, interface 0, successful status stage, subsequent control
   requests and whether HalfKay appears.
2. Compare an idle, open tty held through reboot with immediate close and with
   concurrent vendor KEEPALIVE/query traffic. Repeat during acquisition and
   after STOP; stop other clients for the idle control.
3. Instrument counters for SET_LINE_CODING setup/completion, reboot arm,
   remaining SOF ticks, EP0 timeout and reset handling. Avoid debug printing
   through the USB path under diagnosis.
4. Prove the unattended composite-to-Serial flash round trip on the upgraded
   rig before resuming acquisition qualification. Keep these recovery checks
   separate from throughput claims.
