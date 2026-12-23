---
type: report
title: Packed FlexIO2 input qualification
created: 2026-12-22
tags: [teensy40, flexio, dma, composite]
related: ['[[protocol-v3]]', '[[firmware-builds]]']
---

# Four-lane inputs on bare Teensy 4.0

All rates are modeled. Physical sampling, lane order, signal integrity,
DMA service and STOP timing remain unverified. The GPIO2 comparison is
host-test only. No output mode or new transport is involved.

The port uses 0099052's shifter 3, pinless internal timer gate, DMA source
65 and channel 2. It preserves an exact shared root when available.
Otherwise the FlexIO3 gate must be off before changing the dividers.
A pending DMA18 interrupt, allocated channel, configured shifter or competing
pad owner rejects admission. DMA remains live through the final compare.
Failure to prove a completed word faults the epoch. A still-active channel
retains the lease. See [[protocol-v3]] for separate discovery and readback.

## Replay

Run the following from the repository root with the SDK on PYTHONPATH.

```bash
PYTHONPATH=daq_api/src:. python -m pytest -qs firmware/tests/test_release140_flexio4.py
```

The C++ GPIO packer and packet queue emitted identical GPIO2 and FlexIO2
bytes at 8 and 12 MS/s. Each page passed 12,133 logical positions on all
four lanes. Three full frames and a 37-sample modeled tail used 6,067
sample bytes and 6,307 wire bytes. The tail uses a modeled partial register.
A physical STOP has no readable partial-register count.

| MS/s per pin | Preferred root MHz | TIMCMP0 | FlexIO2 decode ns/sample |
|---:|---:|---:|---:|
| 8 | 96 | 0x0F05 | 27.92 |
| 12 | 120 | 0x0F04 | 22.43 |
| 16 | 96 | 0x0F02 | 24.97 |
| 20 | 120 | 0x0F02 | 25.16 |
| 24 | 96 | 0x0F01 | 25.76 |

GPIO2 used 12,133 source words and measured 16.68 and 18.00 ns/sample.
FlexIO2 used 1,517 modeled words including the partial register. A full
frame needs 504 DMA requests versus 4,032. Decode times are medians of 25
thread CPU measurements on the development host after framing. Both use
the same decoder. Timing variation does not establish a backend advantage.
