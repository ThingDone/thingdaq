---
type: reference
title: Composite USB descriptor contract
created: 2026-12-02
tags: [usb, teensy, webusb, winusb]
related:
  - '[[composite-usb-experiment]]'
  - '[[firmware-builds]]'
  - '[[composite-bootloader-review-20261205]]'
---

# Composite USB descriptor contract

Revision 2 of `usb_descriptors` in `experiments/composite-usb.json` defines the wire identity for [[composite-usb-experiment]]. JSON stores descriptor fields as integers. The tables below use hexadecimal for class codes, addresses and setup fields. Native USB capture passed on the release rig. Physical WebUSB remains unverified.

## Device identity and allocation

On 2026-12-23, Bill approved Composite `16c0:04f2` as a **temporary placeholder for ThingDAQ 1.4.0 only**. He plans to replace it about a week after the decision. The [USB release policy](../../experiments/release-1.4.0-usb-policy.json) keeps stock Serial `16c0:0483` unchanged and makes no claim of issuer assignment.

Composite v1.3.1 shares `16c0:04f2` and the chip serial format with 1.4.0. Match the hardware serial to select the board and check the expected INFO build ID to distinguish the images. String indexes 1 and 2 resolve to `Teensyduino` and `ThingDAQ`. The firmware supplies a strong product symbol. The manifest records these under `usb_profile.linked_descriptors.strings`.

The internal experiment used the same Composite pair. The pinned package's board and core definitions and the tracked experiment repository had no matching PID at checkpoint `15c6f8d`. The package's USB Disk personality uses `0484`. The collision check covers these sources only.

For the i.MX RT1062, [NXP's PID program](https://community.nxp.com/t5/Kinetis-Microcontrollers/NXP-USB-VID-PID-Program/ta-p/1124867) offers free PIDs under its VID for approved products up to 10,000 units. Confirm how downloadable firmware and downstream builds are covered before distribution. [pid.codes](https://pid.codes/howto/) is another application route for open source projects. Neither option allocates an ID automatically.

The [internal 1.4.0 freeze](../results/release-1.4.0-rig.md) remains on **HOLD**. Its contract has `identity_scope=internal-experiment` and `allocation=null`. The [published 1.4.0 pair](../results/release-1.4.0.md) passed a fresh host-delivery qualification under the temporary policy.

For the temporary release, use `firmware.tools.release140_freeze.temporary_usb_release()` to read the digest-pinned policy. Store its result as `usb_release` in both independently sealed records.

| Record | Required USB fields |
|---|---|
| Fresh freeze | Set `production="TEMPORARY"`, `internal=false` and `pending=[]`. Seal the policy under its repository path in `files`. Keep the linked Composite eligibility unchanged in `identity`, including `production=false`. |
| Qualification | Set `production=false` and match the freeze's `usb_release` exactly. Keep the measurement scope in `qualification_scope`. |

The packet builder checks the stock Serial and Composite images and their linked descriptors. A GO verdict carries `usb_release` into both public build manifests, the release manifest and release validation. All physical evidence and restoration checks still apply.

Ordinary production requires a reviewed VID/PID allocation. After vendor approval, review the original record and capture its issuer, reference, product (`ThingDAQ`), scope (`production`), integer vid and pid in `experiments/thingdaq-usb-allocation.json`. Set `allocation.path` to the filename and `allocation.sha256` to its file digest. Explicitly update the scope and all affected firmware and host identifiers, then rebuild and requalify. The check verifies the recorded fields and digest. Vendor authorization requires separate review.

Use `bcdUSB=0210` for BOS discovery and retain the Teensy 4.0 model marker `bcdDevice=0279`. String index 3 comes from the core's `usb_init_serialnumber()`, including its decimal formatting of the chip's OTP value. The device and qualifier describe class/subclass/protocol `EF/02/01`, 64-byte EP0 and one configuration. The qualifier reports the same USB revision for the opposite speed.

| Interface | Class/subclass/protocol | Endpoint address | Transfer | FS / HS max packet (bytes) |
|---|---|---|---|---|
| 0 · CDC ACM control | 02/02/01 | 82 IN | Interrupt | 16 / 16 |
| 1 · CDC data | 0A/00/00 | 03 OUT, 84 IN | Bulk | 64 / 512 |
| 2 · Vendor acquisition | FF/00/00 | 05 OUT, 85 IN | Bulk | 64 / 512 |

USB configuration value 1 contains all three interfaces at alternate setting 0. Its single IAD starts at 0, covers two interfaces and uses `02/02/01`. The CDC Union links control 0 to data 1. Both speeds use this map. A configuration request (type 02) returns the active speed's packet sizes. An other-speed request (type 07) returns the opposite speed's sizes and descriptor type 07.

The i.MX RT core configures endpoint numbers through 7, with separate RX and TX queue heads. Both directions of EP5 are free in Serial. Set the experimental highest endpoint number (`NUM_ENDPOINTS`) to 5 and configure EP5 for bulk RX and TX. This replaces the upstream Interface 2 endpoint pair. EP1 has private queue-head markers and the normal transfer helpers accept only endpoint numbers 2 through `NUM_ENDPOINTS`.

## Discovery on endpoint zero

| Response | bmRequestType | bRequest | wValue | wIndex |
|---|---|---|---|---|
| BOS | 80 | 06 | 0F00 | 0000 |
| WebUSB URL | C0 | 21 | 0001 | 0002 |
| Microsoft OS 2.0 descriptor set | C0 | 22 | 0000 | 0007 |

BOS advertises the WebUSB 1.0 and Microsoft OS 2.0 platform capabilities. Their vendor codes are the corresponding bRequest bytes above. The host can first request a prefix with wLength. URL index 1 encodes `https://daq.thingdone.com/app/` with the three-byte header `19 03 01` (25 bytes total, URL type 3, HTTPS scheme 1) followed by `daq.thingdone.com/app/` without a terminating NUL. The local development server stays at `http://localhost:8000/`. Browser access still requires a user-initiated Connect action. [Chrome device guide](https://developer.chrome.com/docs/capabilities/build-for-webusb)

The OS 2.0 set uses Windows version `06030000` and alternate-enumeration code 0. The configuration subset byte is 0 for the first configuration, as in Microsoft's composite example. The USB SET_CONFIGURATION value is 1. Within that subset, only the function starting at interface 2 gets the compatible ID `WINUSB` and registry property `DeviceInterfaceGUIDs`. Its REG_MULTI_SZ contains the single braced GUID from the JSON. Encode the property name with one UTF-16LE NUL and the value with two. Omit the upstream MS OS 1.0 string at index EE and its F8 handler in this personality. [Microsoft OS 2.0 specification](https://learn.microsoft.com/en-us/windows-hardware/drivers/usbcon/microsoft-os-2-0-descriptors-specification) and [Microsoft configuration subset example](https://learn.microsoft.com/en-us/windows-hardware/drivers/stream/uvc-camera-implementation-guide#bos-and-ms-os-20-descriptor)

## Pinned source

PJRC's `teensy:avr@1.62.0` package has archive SHA-256 `472d0a66708e366bf447c7870032edc549a496d671d651d51e2d3c3f28baffb9`. The build helper fingerprints `boards.txt`, `platform.txt` and `cores/teensy4` together. The individual source hashes below identify the inputs used for the allocation. [Pinned PJRC source archive](https://www.pjrc.com/teensy/td_162/teensy-package-1.62.0.tar.zst)

| File in cores/teensy4 | SHA-256 |
|---|---|
| usb_desc.h | acc73e2bcc279dcc4ef810475438772e40f0804013a2ab81cb0fdd6b13b36170 |
| usb_desc.c | 96394f2b1b26dc7b9b6a9d970f4b396c33575624e02fe00c3e30f0df5eb27fda |
| usb.c | 8cb03e83e90527e5574c7977bc8957edbc16f27c2b210c7949a507158f8bf78c |

## Building and inspecting a profile

Follow [[firmware-builds]] for the current commands. Both CLIs copy the pinned
installation to a fresh workspace, verify the pristine fingerprint, apply
the selected series once and check the resulting fingerprint. The release
record for v1.3.0 predates these corrections.

| Profile | Patches under `firmware/patches/teensy-1.62.0/` in order | Staged platform SHA-256 |
|---|---|---|
| `upstream` (Serial comparison) | None | `36a34f2bc489ed39eafee2e760191ada53fc69e522b28dff8a6eb1aa2008d29e` |
| `serial` (default) | `common/0001` | `6319a53f6918bc71d55f5fcc44509748e682b9b6c7cf46762d64ba330cf4fd1c` |
| `composite` | `composite-usb/0001` through `0007`, then `common/0001` | `aa494ff1b17e12468225436ccf4cba11cf20d1e0237488e9dc6e0b5de2a4be09` |

The manifest records the patch hashes, staged core and sketch compile definitions,
linked descriptors and EP0 allocation. Serial retains the upstream descriptor
bytes. Both builds require 32 KiB free in RAM1. The Serial RAM2 heap floor is
4,096 bytes. Composite reserves another 128 aligned bytes for EP0 and requires
3,968 bytes free. To keep ITCM within one 32 KiB bank, the build places three
functions in flash for decoding and validating checksum benchmark requests
and validating v3 settings.

## Control completion and offline verification

On a USB interrupt the ISR samples SETUP status, then consumes only the
pending EP0 completion bits before flushing or priming a new request.
SET_LINE_CODING requires seven OUT bytes and the IN status completion.
Both dTDs must be inactive, error-free and have zero bytes remaining.
The ISR consumes the notification once. A new SETUP cancels any unfinished
request. A completed 134-baud request arms bootloader entry after 80 SOFs,
including when SEND_BREAK, a DTR change or composite KEEPALIVE follows.

Composite limits the SETUP tripwire to 32 attempts and the EP0 flush to
4,096 polls. Failure stalls EP0. The ISR still handles non-control completions
and the acknowledged reset, port change, timer and SOF events. DTR changes
retire only CDC queues. EP5 ownership stays with the vendor session.

Set `serial` and `composite` to the two printed manifest paths. The descriptor
dump verifies the linked ELF hash against its manifest. Replay requires
`pyelftools` and `unicorn`.

```bash
.venv/bin/python firmware/tools/dump_usb_descriptors.py "$serial"
.venv/bin/python firmware/tools/dump_usb_descriptors.py "$composite"
.venv/bin/python firmware/tools/replay_usb_bootloader.py --corrected \
  --elf "$(dirname "$serial")/firmware.ino.elf"
.venv/bin/python firmware/tools/replay_usb_bootloader.py --corrected --composite \
  --elf "$(dirname "$composite")/firmware.ino.elf"
```

Without `--corrected`, replay expects the historical defects documented in
[[composite-bootloader-review-20261205]]. The emulator runs the ELF's ISR with
modeled registers and stops at `_reboot_Teensyduino_`. Physical timing,
HalfKay enumeration and a successful flash still require hardware verification.

## Vendor session control (experiment version 1)

After claiming interface 2 exclusively, use EP0 vendor IN requests with `bmRequestType=0xC1` and `wIndex=2`. Request codes below are hexadecimal. Fields are little-endian. The firmware stalls malformed requests, stale tokens and conflicting opens. Configuration alone leaves EP5 closed. Host software must cancel and join its outstanding bulk transfers before releasing the interface or opening a new generation. The device fences its own queues and DMA independently.

| bRequest | Operation | wValue | Exact wLength |
|---|---|---|---|
| 30 | Query state | 0 | 8 |
| 31 | Open | Last issued generation + 1 | 8 |
| 32 | Keepalive | Active generation | 8 |
| 33 | Close | Active generation | 8 |
| 34 | Read previous stopped summary | Previous generation | 64 |

The eight-byte reply contains version (u8), state (u8, 0 closed, 1 open, 2 closing), last issued generation (u16), last finalized generation (u16), and two reserved zero bytes. Generation starts at zero. Only a successful OPEN advances it. Query after an interrupted control transfer to reconcile state. Tokens are scoped to one powered device lifetime. At generation 65,535 further opens require a device reboot.

Send a keepalive every 1,000 ms. Firmware checks the 5,000 ms lease in the foreground and on each session request using unsigned elapsed milliseconds. Bulk transfers do not renew it. CLOSE, expiry, bus reset, deconfiguration, disconnect, halt and transfer errors close both EP5 directions. During closing, capture stops, outstanding packet pages are loss-accounted and the host can poll QUERY until cleanup completes. Read the retained summary before the next session finishes. Resetting USB preserves it while firmware remains powered.

The 64-byte reply contains version and close reason (one byte each), generation (u16), unconfirmed bulk IN bytes (u32), final run ID (u32), and a reserved zero u32. The six u64 values at offsets 16 through 56 give ADC pairs accepted into USB storage, GPIO samples accepted, ADC pairs dropped, GPIO samples dropped, raw ADC STOP-tail pairs and raw GPIO STOP-tail samples. The tail counters break out raw STOP losses. The run ID is zero for a session without a run. The loss and sample counters describe the final run. Unconfirmed bytes cover the entire session, including control responses. A canceled dTD with uncertain progress contributes its whole write. Close reasons are 1 explicit, 2 expired, 3 bus reset, 4 configuration change, 5 disconnect, 6 endpoint halt and 7 transfer error.

Bulk OUT and IN carry ordinary v3 byte streams. A host must carry parser state across short transfers and ignore empty transfers. EP5 posts two single-packet OUT buffers at the negotiated speed. Each IN write copies up to 1,024 bytes into one of two DMA buffers and immediately submits it, with automatic ZLP termination enabled. Composite CDC retains two 512-byte RX pages. The six pages reclaimed from the pinned eight-page CDC RX pool fund EP5's two 512-byte OUT and two 1,024-byte IN buffers.

## Composite CDC queries

With DTR asserted, CDC accepts v3 INFO, GET_CAPABILITIES, GET_SETTINGS and GET_STATUS. The replies use the acquisition owner's identity, applied settings, run ID and live counters. CONFIGURE, START, STOP and valid legacy commands receive a correlated `UNSUPPORTED_CONFIGURATION` error. Send acquisition commands and read sample frames on EP5. The separate Serial-only profile retains its full command set.

Each CDC visit reads up to 64 bytes, dispatches at most one request and writes up to 64 bytes. A pending response backpressures CDC parsing. The parser, response slot and 16-entry request-ID window belong to the CDC session. A DTR transition retires the CDC endpoints and invalidates partial requests and replies, including when a close and reopen occur between foreground visits.

Composite CDC uses three 2,048-byte TX pages. The fourth Serial TX page funds the CPU-owned CDC query buffers in OCRAM. The linked build checks the profile-specific TX allocation and both memory headroom floors. The vendor packet pool retains all 200 frames.

## Transport and pressure counters

Read interface 2 with `bmRequestType=0xC1`, `bRequest=0x35`, `wValue=1` and `wLength=168`. Other versions or lengths stall. This read works in open, closing and closed states while configured. It leaves the lease and counters untouched. All multibyte fields are little-endian.

| Byte offsets | Type | Fields in order |
|---|---|---|
| 0, 1 | u8 | Diagnostic version, session state |
| 2, 4 | u16 | Last opened generation, last finalized generation (boot counts of open and finalized sessions) |
| 6, 7 | u8 | Last finalized close reason, run snapshot valid |
| 8 | u64 | Elapsed DWT cycles inside completed USB1 interrupt visits since boot, including CDC and higher-priority preemption |
| 16, 24, 32 | u64 | EP5 IN bytes accepted, confirmed complete, retired with uncertain delivery |
| 40, 48 | u64 | EP5 IN dTDs submitted, confirmed complete |
| 56, 64 | u64 | Positive partial EP5 writes, active endpoint capacity checks that found the next IN slot busy |
| 72, 74 | u16 | Current and peak pending IN bytes |
| 76–79 | u8 | Current and peak pending IN dTDs, peak completed OUT dTDs awaiting consumption (includes ZLPs), reserved zero |
| 80, 84 | u32 | Sampled run ID, statistics generation |
| 88, 96 | u64 | ADC pairs and GPIO sample instants captured by physical DMA |
| 104, 112 | u64 | ADC pairs and GPIO samples promoted to the transmit queue |
| 120, 128 | u64 | ADC pairs and GPIO samples in frames fully accepted by the byte stream |
| 136 | u64 | Packet frames evicted under pressure |
| 144, 148, 152, 156 | u32 | ADC and logical GPIO DMA ready high-water marks, peak packet buffers owned, packet pool exhaustions |
| 160 | u64 | Foreground EP5 available/read/capacity/write DWT cycles since boot, including preempting acquisition IRQs |

Read v3 GET_STATUS on either channel to refresh the run fields before reading EP0. Session teardown also publishes a final sample. Before the first publication the validity byte and run fields read zero. Match the run ID and statistics generation when comparing samples across START or RESET_STATS. The run projection uses the same counters as the Serial profile. USB counters and peaks span all generations since boot. Difference totals between two reads to measure an interval.

The endpoint totals include bulk control replies and data. At each read, accepted bytes equal completed plus pending plus uncertain bytes. A clean dTD that retired before its callback counts once. A flushed dTD with ambiguous progress contributes its whole write to uncertain bytes. The host measures its own received byte count and counts logical samples after v3 checksum and sequence validation. Read STOP-tail and declared losses through STATUS and the previous-session reply.

The pinned composite build adds a 64-byte endpoint counter block, two 8-byte cycle accumulators and an 80-byte CPU-only run snapshot in OCRAM. The EP0 reply reuses the existing 256-byte descriptor buffer. Compared with the preceding CDC query build, linked RAM1 usage grew by 64 bytes and aligned RAM2 usage by 96 bytes. Both profiles retain all 200 packet frames. The build manifest records symbol sizes, placement and the compiler stack frames for the diagnostic IRQ path. Its 256-byte limit includes an extended exception frame with alignment and a 32-byte allowance for the pinned copy/zero routines. The runtime MSP canary covers nesting and foreground stack occupancy during hardware qualification.
