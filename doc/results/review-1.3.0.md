---
type: report
title: ThingDAQ v1.3.0 review and remediation plan
created: 2026-12-14
tags: [review, firmware, acquisition, usb, python, webusb]
related: ['[[release-1.3.0]]', '[[firmware-review-20261112]]', '[[composite-bootloader-review-20261205]]']
---

# ThingDAQ v1.3.0 review

**A stopped run can report zero drops after losing complete ADC, GPIO8 or
GPIO16 buffers.** The browser can also export a passing result when final
device counters contradict the received data. Prioritize those cases and
the GPIO8 DMA boundary before relying on lossless results under pressure.

Reviewed tag `v1.3.0` at `06ba58cfa8fcd62bb90dde7853cc6455434f1a25`.
The firmware and SDK runtime match `af9f01d`. All nine retained release
files matched SHA256SUMS. Both retained ELF and HEX pairs matched their
[release](release-1.3.0.md) build manifests. Verification used host tests,
register models, ARM emulation, a simulated USB worker and the release wheel.
No hardware was exercised. The reproductions establish specific failure
conditions. Their frequency on real boards is unknown.

## Playbook order

These are task-based templates. Use working copies and keep this baseline
unchanged. Run each series in the listed order. Each phase includes a
regression or documentation check and a validation checkpoint.

| Series | Phases | Findings |
| --- | --- | --- |
| 1 · Acquisition | [01 GPIO8 STOP](review-1.3.0/V130-01.md) · [02 Loss accounting](review-1.3.0/V130-02.md) · [03 DMA faults](review-1.3.0/V130-03.md) · [04 START rollback](review-1.3.0/V130-04.md) | F1–F4 |
| 2 · USB recovery | [05 EP0](review-1.3.0/V130-05.md) · [06 Return to Serial](review-1.3.0/V130-06.md) | U1, U2, D1 |
| 3 · WebUSB and CLI | [07 Browser verdict](review-1.3.0/V130-07.md) · [08 CLI help](review-1.3.0/V130-08.md) | W1, H1, H2 |
| 4 · Rev C diagnostics | [09 Wire contract and firmware](review-1.3.0/V130-09.md) · [10 Host clients](review-1.3.0/V130-10.md) | C1 |

P1 prioritizes silent data loss, DMA integrity and lost acknowledged requests.
P2 covers fault recovery, visibility and installation. P3 covers help text.
The independent release review raised U1, U2, D1, C1, H1 and H2. Additional
checks established F1–F4 and W1. Some issues predate this release.

## Acquisition

Re-ran the four [November probes](experiments/firmware-review-20261112/reproduce.py)
against the tag. The [earlier report](firmware-review-20261112.md) describes
the register fakes and production code under test.

**F1 · P1 · GPIO8-only STOP can lose scatter/gather.**
In `firmware/src/gpio_raw_capture_teensy.cpp:276–303`, setting DREQ on a
live descriptor with DONE set returned success with ESG cleared under
the ADC boundary test's register model. The base and 4,032-sample fast
branches both reproduced it. The ADC implementation guards this write.
Combined acquisition skips the GPIO-only boundary. Actual invalid DMA
writes were not observed.

**F2 · P1 · Final complete raw losses can disappear from v3 STATUS.**
Withhold packer service, complete the indicated DMA blocks, STOP with
zero partial progress and drain the ready buffers through the production
packers and packet pipeline. All three cases lose two complete frames.

| Hardware layout | Completed blocks | Raw captured | Raw lost | Packet items produced | Packet items / frames dropped |
| --- | ---: | ---: | ---: | ---: | ---: |
| ADC RAW, pairs | 10 × 1,008 | 10,080 | 2,016 | 8,064 | 0 / 0 |
| GPIO8 RAW at 8 MS/s | 6 × 4,032 | 24,192 | 8,064 | 16,128 | 0 / 0 |
| GPIO16 RAW at 1 MS/s | 6 × 2,016 | 12,096 | 4,032 | 8,064 | 0 / 0 |

For GPIO8 use `Fixture` in `firmware/tests/gpio_raw_capture_test.cpp` and
`GpioBatchPacker`. For GPIO16 use `JoinFixture`, `reserveGeneration()` and
`completeGeneration()` in `aux_input_portable_test.cpp` with
`AuxiliaryBatchPacker`. Both four-block controls delivered every item.
The packers detect gaps from later retained buffers. No successor exists
here. `acquisition_controller.cpp:668–709` finalizes the packers,
`firmware_runtime.cpp:533–577` copies packet counters and
`control_state.cpp:543–550` uses that data for STATUS. The separate legacy
loss projection in `statistics.cpp` does not repair the v3 fields.

**F3 · P2 · A DMA error can go unnoticed without a completion.**
With ADC1 DMA_ERR set and DMA_INT clear, the service returned success,
the fault latch remained clear and the DMA error count stayed zero.
See `adc_dma_capture_teensy.cpp:643–661,1126–1128`. GPIO adapters also
check errors during completion processing. The direct no-interrupt
reproduction covers ADC1.

**F4 · P2 · Failed arm cleanup is forgotten.**
After both arm and immediate cleanup failed, the next STOP returned
success without a platform retry and the scheduler still reported ready.
See `adc_trigger.cpp:178–202` and `acquisition_controller.cpp:465–510`.
The controller drops ownership even though ADC teardown can refuse
while the trigger is active.

## USB control and installation

Replayed [the ISR scenarios](../../firmware/tools/replay_usb_bootloader.py)
on the manifest-matched Serial ELF (`c3be272130e84538…`) and composite
ELF (`15ad2efff83f614d…`). The replay CLI intentionally asserts historical
fault behavior. Its zero exit code means the reproduction succeeded.

**U1 · P1 · An acknowledged CDC line-coding change can be lost.**
Both images applied 134 baud and reached bootloader entry after 80 SOFs
in the completion-only control. With a subsequent SETUP pending at the
same interrupt, both stayed at 115200, timer zero, with no entry. The
core clears the old EP0 notification before completion dispatch.
The existing `firmware/tests/composite_usb_ep0_test.c:244–250` calls
the handler directly and misses this ordering. See the
[original replay design](composite-bootloader-review-20261205.md).

**U2 · P2 · Composite EP0 failure discards unrelated USB events.**
In `0003-thingdaq-bulk.patch:39,49`, both early returns follow USBSTS
acknowledgement. Replayed a stuck flush and independently forced SUTW
(bit 13 of USBCMD) clear on all 32 attempts in the same register model.
Each left USBSTS zero, configuration 1, high-speed flag 0, no reset
callback and timer 80. The successful control yielded 0, 1, one reset
callback and 79 respectively for the last four observations. Tripwire
exhaustion also left EP0 unstalled. Subsequent SOFs resumed the countdown.

**D1 · P2 · The installation guides omit the return to Serial.**
The [platform notes](../guides/composite-usb-platforms.md) describe a
specific rig recovery. The README, quickstart and native/browser setup
paths lack general instructions. [Linux loader 2.2](https://github.com/PaulStoffregen/teensy_loader_cli/blob/2.2/teensy_loader_cli.c#L311-L322)
selects PID 0483 for soft reboot. The composite image uses 04f2. Document
[PJRC's wait mode and PROGRAM button](https://www.pjrc.com/teensy/loader_cli.html).
A 134-baud retry can also encounter [Linux CDC line-coding caching](https://github.com/torvalds/linux/blob/master/drivers/usb/class/cdc-acm.c#L1073-L1081)
and U1. No GUI failure or physical timeout was established in this review.

## WebUSB and Python CLI

**W1 · P1 · Browser exports can pass contradictory or faulty runs.**
Using `webusb/test/protocol.test.js`'s healthy fixture, worker and session,
intercept the final STATUS in `transferIn`, change fields with `writeFields`
and recompute Adler-32 with `sealFrame`. With two ADC pairs and four GPIO
words received, each independent injection below exported `passed=true`
and zero loss, as did the unchanged control.

- Report three ADC pairs and three GPIO words produced.
- Set the ADC DMA error validity bit and `adc_dma_error_events=1`.
- Declare one dropped GPIO frame and four dropped GPIO items.

`webusb/public/capture.js:282–284` combines unlike stream counts.
`evidence.js:46` omits the final per-stream counters and device faults.
The benchmark has separate per-stream checks. These results concern the
monitor export.

**H1/H2 · P3 · CLI help obscures aliases and rate availability.**
The released wheel's `capture --help` prints `usage: thingdone-daq monitor`.
Both commands are valid aliases. The shared rate list mixes legacy and
v3 choices without labeling them. With simulated GPIO the legacy
`adc_500khz_gpio_2mhz` succeeded on v2 and returned unsupported capability
(exit 7) on v3. The optional v3 4 and 8 MS/s pages yielded two and one
ticks respectively. Preserve these runtime checks and clarify the text.
See `daq_api/src/thingdone_daq/cli.py:280–285,391–418,563–590`.

## Rev C

**C1 · P2 · Hosts cannot distinguish detection outcomes or lockout.**
The register fake verified that no pull match permits direct GPIO in
auto mode and rejects GPIO in strict mode. A stable match across 48 reads
made D4 an output, high at idle and low for capture. A DIR mismatch
released D4 and blocked retry after the fault cleared. Neither the v3
schema nor the host clients expose the selected path or latch reason.
The manifest records build policy only. See
`firmware/src/carrier_teensy.h:21–108` and
`firmware/tests/gpio_register_configuration_test.cpp:33–150`.

The proposed remedy is an optional read-only query. Its candidate IDs
0x1E/0x9E are free in the tagged schemas. Keep existing INFO and STATUS
layouts, automatic selection and passive bare mode. Both shipped images
use auto. External wiring can mimic the pull pattern, a documented
[pin-use constraint](../reference/hardware-safety.md#rev-c-carrier-j4).
No actual contention, electrical fault rate or sample corruption on Rev C
was established.

## Excluded hypotheses and validation

- A simulated 50 ms IN timeout recycled the slot and kept the transport
  open. An explicitly injected sibling cancellation closed it as designed.
  No evidence established that normal Windows or macOS timeouts generate
  that cancellation. [Darwin bulk timeout handling](https://github.com/libusb/libusb/blob/v1.0.29/libusb/os/darwin_usb.c#L2102-L2119)
  and [Windows cancellation](https://github.com/libusb/libusb/blob/v1.0.29/libusb/os/windows_common.c#L714-L729)
  differ. Keep the fail-closed policy for uncertain transfers.
- The repository's uaccess rule alone sets no ModemManager exclusion.
  [PJRC's rule](https://www.pjrc.com/teensy/00-teensy.rules) matches
  16c0:04* including 04f2. No unwanted modem probe was observed.
- Three focused pytest runs covered firmware, protocol, CLI and USB
  behavior with 782 passes, 5 skips and 264 passing subtests. All 30
  WebUSB Node tests passed. All 143 generated protocol files were current.
  Hardware qualification and the corrective work remain open.
