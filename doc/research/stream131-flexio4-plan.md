---
type: research
title: Teensy 4.0 FlexIO2 four-input capture plan
created: 2026-12-21
tags: [stream131, imxrt1062, flexio, dma]
related: ['[[gpio4]]', '[[gpio8]]']
---

# FlexIO2 four-input capture plan

**Register feasibility** — FlexIO2 shifter 3 can sample these four pads together
and request DMA directly. Reserve timer 0, pinless shifter 0 with timer 1
held disabled, DMAMUX source 65 and the GPIO capture channel exclusively.
Keep target selection off until the clock, DMA service and STOP accounting
are proven. Physical lane order, cadence and signal integrity remain **UNVERIFIED**.

## Pin assignment

| FlexIO2 input | Teensy | Pad | Mux / pad offsets from 0x401F8000 | GPIO4 wire bit |
|---|---|---|---|---|
| D00 | D10 | GPIO_B0_00 | 0x13C / 0x32C | 0 |
| D01 | D12 | GPIO_B0_01 | 0x140 / 0x330 | 2 |
| D02 | D11 | GPIO_B0_02 | 0x144 / 0x334 | 1 |
| D03 | D13 | GPIO_B0_03 | 0x148 / 0x338 | 3 |

RM Table 10-1 and §§11.6.75–78, 11.6.199–202 give each lane one pad.
Use ALT4 with SION (`0x14`, as in `flex2_hardware`). No FlexIO2 input
daisy exists for these lanes. GPR27 selects the GPIO2/GPIO7 alias for the
ALT5 control path. Leave it alone for ALT4. Disable pad drive and shifter
and timer outputs. Preserve unrelated bits, save the four mux and pad
values and restore the input configuration on every exit.

Use the Phase 06 bare profile. Exclude Rev C shared output enable, SPI
(LPSPI4 PCS0/SDI/SDO/SCK), LED writes on D13 and any competing pad owner.
Leave D6–D9 untouched. The D13 onboard LED remains a potential load.
Keep the generated `kGpio4Map` and SDK `GPIO4_MAP`. Exchange bits 1 and 2
within each raw nibble before low-nibble-first packing. Verify with isolated
D11 and D12 transitions and an independent clocked stimulus.

## Receive and DMA route

- RM §§50.3.3.1–2, 50.6.1.3, 50.6.1.14–16. Check `PARAM=0x02200808`
  at FlexIO2 base `0x401B0000` + `0x004`. Only shifters 3 and 7 support
  parallel pin receive. Use `SHIFTCTL3` (+0x08C) with SMOD=1, PINSEL=0,
  PINCFG=0 and PINPOL=0. Set `SHIFTCFG3` (+0x10C) PWIDTH=3, INSRC=0,
  SSTART=SSTOP=0. This selects D03 through D00 on one edge. Smaller nonzero
  widths mask lanes even though the shift step is still four bits.
- RM Table 4-3, Table 50-4 and §5.6.1.2.4. Requests 0/1 share slot 1 and
  requests 2/3 share slot 65 by OR. The core and `shiftersDMAChannel()`
  expose no direct route for 4–7. Require exclusive use of slot 65, including
  request 2. Enable only bit 3 in `SHIFTSDEN` (+0x030) after arming eDMA.
  Configure channel 2 in normal mode with `CHCFG2=0x80000041`
  (ENBL=1, TRIG=A_ON=0). Reject an occupied channel, TCD, IRQ or shared source.
- RM §50.3.1.2. Read one 32-bit word from fixed `SHIFTBUF3` (+0x20C) per
  eight snapshots into 32-byte-aligned OCRAM. Any buffer read clears SSF3
  in `SHIFTSTAT` (+0x010), so exclude diagnostic reads during DMA. A second
  store before service raises SEF3 in `SHIFTERR` (+0x014). Latch loss before
  clearing the error. A partial shift register is distinct from a stored
  DMA word. Require an exact tail count and proof of its data before use.

## Timer and shared clock

RM §§50.1, 50.3.2, 50.6.1.20–22 allow TIMSEL=0–7. Use timer 0 with
`TIMCFG0` (+0x480) and `TIMCMP0` (+0x500) configured before `TIMCTL0`
(+0x400). Select dual 8-bit baud mode (TIMOD=1), TIMDEC=0, TIMOUT=1
(initial low), TIMPOL=0 in the shifter, PINCFG=0, no reset, start or stop
bit. Gate with the internal shifter 0 flag. No external trigger, XBAR or
clock pin is required. Sample rising edges 1, 3, …, 15 and store on falling edge 16
(TIMCMP high byte 15). The RT1062 cannot shift and store in the same cycle.
Check the first edge, reload and last store independently of USB timing.

RM Fig. 14-3, Table 14-5 and §§14.7.8, 14.7.10, 14.7.24, 14.7.28
define one root for FlexIO2 and FlexIO3. `CSCMR2[20:19]` selects PLL4
divided, PLL3 PFD2, PLL5 or pll3_sw_clk respectively. Prefer selector 3
with verified locked 480 MHz PLL3 and no bypass. Divide by each of
`CS1CDR[11:9]` and `[27:25]` plus one (1–8 each). Limit the root to
120 MHz in run mode. Divide again by twice (TIMCMP low byte + 1) for
the sample rate. Use exact arithmetic and check readback. Never retune
USB PLL3, PFDs, audio/video PLLs or core clocks. Reject a required
root change without exclusive ownership of both modules. Preserve SAI
fields and separate gates `CCGR3[CG0]` and `CCGR7[CG6]`. Enable the
functional clock before register access and leave FASTACC clear at
150 MHz IPG (§50.3.6). Avoid module-wide reset with other users.

## Control and test boundaries

`firmware/src/board_config.h` and `gpio_dma_route_teensy.h` assign PIT0,
XBARA1 request 30 and eDMA channel 2 to the GPIO2 control. The alternative
must lease channel 2 and its completion vector mutually exclusively with
that control. Leave PIT/XBAR and ADC channels 0/1 and auxiliary channel 3
alone. Keep ADC and auxiliary capture off. Reuse the GPIO DMA barriers,
priority handling and channel cleanup, keeping the source-specific enable
separate. No FlexIO ownership is registered at the base revision.

Extend `firmware/tests/fakes/teensy40/{gpio_capture,dma_capture,imxrt}.h`
for timer events, W1C flags, read-to-clear data and DMA completion races.
The base fake placed ENBL at bit 7, which is reserved. The corrected
control regression checks the literal `0x8000001E` independently of the
fake mask. Fake register tests cannot measure cache coherency or bus latency.

## Source revisions

- `experiment/stream131-flexio4` starts at Phase 06 `packed_base`
  `62f991e002722a4aea7fa39030ad8b1311bdc9f4`. Compare [[gpio4]] and [[gpio8]]
  from their respective report branches.
- NXP [IMXRT1060RM Rev. 3, July 2021](https://www.pjrc.com/teensy/IMXRT1060RM_rev3.pdf#page=2956),
  local PDF SHA-256 `a2e342e492eded2a1d626cf955de953ca28d8db8675b10937a5176fd6f2c9200`.
- Teensy AVR 1.62.0, Arm GNU 15.2.1, Teensy 4.0 definitions in
  `cores/teensy4/core_pins.h` (SHA-256 `c7f002d6763f05fd0ec68ebb879220baee79b48f6a22dd45de0ce88ae0e0e5bc`),
  `imxrt.h` (`0f90606d1b460d8ac80ee2c1e87abbed9bb3746b1d7be4bce1e07a271123b6d2`),
  `pins_arduino.h` and `startup.c`.
- Bundled FlexIO_t4 1.0.0, `libraries/FlexIO_t4/src/FlexIO_t4.cpp`
  (SHA-256 `b25f3059ac1ec202917830e06d6b1acaf1e76ec24ef42e73b5f42e5e69b27272`).
  Check the pad table, DMA table, `usesSameClock()` and `setClockSettings()`.
  The library's nominal PFD2 constant and integer clock division are
  insufficient for exact rate admission.

## Offline planner and register trace

Run from the experiment root with a C++17 host compiler.

```bash
mkdir -p benchmark-scratch
g++ -std=c++17 -O2 -Ifirmware/src firmware/tools/stream131_flexio4.cpp -o benchmark-scratch/plan
benchmark-scratch/plan > benchmark-scratch/flexio4-registers.jsonl
```

`firmware/src/flexio4_plan.h` accepts a request and a stopped resource
snapshot. The adapter must supply actual ownership and readback. In particular,
`source65_free` covers **every** channel using that DMAMUX slot and `irq_free`
covers DMA2 and DMA18. The model assumes an idle bare board, a locked PLL3,
150 MHz IPG and exclusive access to both FlexIO modules for the matrix.
It prefers an existing exact selector-3 root, then the fastest safe exact
root. A changed root requires FlexIO3 gated off and exclusively owned.
The returned CCM images retain unrelated fields. No clock or pin is written.

| MS/s | Root MHz | PRED × PODF divisors | TIMCMP0 | Request interval in root cycles | Read before (ns) |
|---:|---:|---:|---:|---:|---:|
| 8 | 96 | 1 × 5 | 0x0F05 | 96 | 1000 |
| 12 | 120 | 1 × 4 | 0x0F04 | 80 | 2000/3 |
| 16 | 96 | 1 × 5 | 0x0F02 | 48 | 500 |
| 20 | 120 | 1 × 4 | 0x0F02 | 48 | 400 |
| 24 | 96 | 1 × 5 | 0x0F01 | 32 | 1000/3 |
| 32 | — | — | — | — | rejected |

For 32 MS/s the required product of the two divisors and half-period is
480/(2 × 32) = 15/2. Even the stock PLL3 PFD2 (`startup.c`, FRAC=17)
would require 135/17. Both are nonintegral. The planner uses only the
verified PLL3 main output and excludes shared PLL retuning.

The JSONL trace records modeled rising edges relative to timer enable and
two consecutive stores. Each input enters bits 31–28 and shifts toward
bit 0. D10, D11, D12, D13 walking high therefore gives low halfword
`0x8241` before wire permutation. One 32-bit DMA read is due every eight
samples. The model services the first word one cycle before the second
store and separately models a missed deadline with SEF3 latched. A
coincident read is conservatively counted as late. A rejected case
returns a reason without a register image. Physical timing, synchronization
latency, bus service and the lane map remain **UNVERIFIED**.

## Target adapter checkpoint

`THINGDAQ_FLEXIO4=1` selects FlexIO2 for the Phase 06 `startGpio4` entry
point only. It requires the bare Teensy 4.0 packed Composite configuration.
With the switch omitted the same entry point uses GPIO2. The research builder requires
`--gpio8-index --gpio4-packed --flexio4` for FlexIO2. The packed control
omits the last switch. No production build option enables this switch.

`flexio4_teensy.h` checks the stopped register image under the capture
interrupt guard. Channel 2 must be unclaimed in the Teensy DMA allocator,
both TCDs on IRQ 2 must be idle and empty, and no DMAMUX slot may select
source 65. Reuse an exact root or gate FlexIO2 before changing the shared
dividers with FlexIO3 off. The adapter refuses a non-GPIO mux or an output
on either GPIO alias. It disables pad drive before selecting ALT4 with SION.
FLEXEN is the final write after descriptor cache maintenance, eDMA request
readback and SHIFTSDEN readback.

The ring counts 4,032 snapshots per block. Its active and queued descriptors
each transfer 504 words (2,016 bytes). The foreground expands completed
blocks backwards in the leased buffer for the existing GPIO2 packer. This
adds CPU work and must be included in throughput comparisons. Profiles 6 and 7 are matched
controls. Only FlexIO2 exposes packed pages 8, 9 and 10 at 16, 20 and
24 MS/s. These use the same sample-index time unit as page 7. The
capture controller leaves PIT scheduling alone on this path. Delivery, physical timing, gate
operation and pin order remain **UNVERIFIED**.

## STOP and DMA retirement

RM §§50.3.1.1–2, 50.3.2.4–6 and 50.6.1.6 describe a stored word and
flags. Software cannot read the in-flight nibble count. STOP therefore
finishes the current word. Its last sample is the eighth real rising edge
of the final word. No zero fill, software sampling or per-sample IRQ is
involved. The portable receiver also exposes the exact count before the
store for partial-word replay. Only those high nibbles are valid.

- Configure shifter 0 in transmit mode with no output, no DMA and timer 1
  disabled (`SHIFTCTL0=0x01000002`). Its initial empty flag SSF0 serves as
  a constant enable. Timer 0 selects SSF0 internally (`TIMCTL0=0x01400001`).
  Enable on high and disable on compare with trigger low
  (`TIMCFG0=0x01003200`). The divider and shift edges are unchanged.
- Under the interrupt guard, clear the old compare flag, then clear SSF0
  while DMA remains enabled. Allow two word periods for a coincident
  compare. Require a fresh compare, a changed DMA destination, empty SSF3
  and an idle channel within the bounded poll. Stop FLEXEN, requests and
  DMAMUX. Retain the lease while HRS, ACTIVE or an enable remains set.
- Validate CITER against DADDR and the expected active or reloaded buffer.
  Consume a pending major completion once. Publish only a verified tail
  to the existing READY queue. Its lease carries the exact sample count.
  Count SEF3 and descriptor faults separately. Both invalidate the run.
  A missed link lands on the existing single-transfer DREQ scratch TCD.
  Older READY and PACKING buffers remain owned until drained.
- A failed arm or rollback skips tail publication. Session disconnect
  reaches the same standalone STOP through `endAcquisitionSession`.
  Retire the descriptor, clear pending IRQ state, restore the saved mux,
  pad, peripheral, priority and clock fields, and release the channel.
  The register fake exercises each functional clock position in a 96-cycle
  word. Confirm the final edge and coincident compare on the rig before
  making a physical claim.

## Research metadata and matched comparison

The generated capability byte at offset 7 distinguishes GPIO2 (4) from
FlexIO2 (5). Both use identical settings bytes on the shared pages.
Only a packed hardware run tags STATUS with validity bit 37. The first
five inactive ADC codec fields then carry the capability ID, verified
START root frequency and compare register, shifter overflows and descriptor
errors. The SDK exposes these as separate GPIO fields through STOP.
The PIT control reports 24 MHz and LDVAL. A reused FlexIO2 root may
differ from the preferred generated clock. Verify its exact PLL3 division
and TIMCMP against the requested rate. Readback cannot establish cadence.

The minimum DMA traffic counts one peripheral read and one memory write
per 32-bit word. Descriptor fetches, cache operations and foreground
expansion are additional costs. The control transfers 4,032 words and
FlexIO2 transfers 504 per full frame. Both have a 2,076-byte USB frame.
The packed images keep planner rejection strings, synthetic generation and
descriptor setup in flash to preserve ITCM for completion and packing.

Run `python -m firmware.tools.stream131 flexio4-pairs --output pairs.json`
with the branch SDK to compare three full frames and a partial model
register through the C++ packer, packet pipeline and existing SDK decoder.
Physical STOP still completes a full word. The modeled tail exercises
the high-nibble validity rule without claiming it can be read on target.
