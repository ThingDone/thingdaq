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

## Staged builds

Reproduce with the pinned Arduino CLI 1.4.1, Teensy core 1.62.0 and Arm
15.2.1. Each build patches a private copy. Keep both control images.

```bash
set -eu
mkdir -p benchmark-scratch/release140
root=$(mktemp -d benchmark-scratch/release140/flex.XXXXXX)
mkdir "$root/standard"
python firmware/tools/build_firmware.py --working "$root/serial" >"$root/serial.log" 2>&1
ln -s ../serial "$root/standard/serial"
ln -s ../serial.log "$root/standard/serial.log"
build_composite() {
  dest=$1
  shift
  python firmware/tools/build_composite_usb.py --profile composite \
    --experimental-rates --buffer-profile frame-tail --working "$dest/composite" \
    "$@" >"$dest/composite.log" 2>&1
}
build_composite "$root/standard"
build_composite "$root" --carrier bare --gpio8-index --gpio8-rle --gpio12-rle \
  --static-bank 0 0 --flexio4-mask 31
python firmware/tools/release140_budget.py "$root" --controls "$root/standard"
```

Margins in bytes against one 32,768-byte ITCM bank, 32,768 bytes for
locals, 4,096 bytes free RAM2 for Serial or 3,968 for Composite, and the
256-byte Composite diagnostic IRQ estimate limit.

| Image | ITCM spare | Locals margin | RAM2 margin | IRQ margin | Queue slots |
|---|---:|---:|---:|---:|---:|
| Serial | 1,080 | 1,280 | 0 | n/a | 200 |
| Composite control | 744 | 1,088 | 160 | 20 | 200 |
| Integrated Composite | 1,736 | 32 | 160 | 20 | 200 |

The integrated ELF places packGpio4Batch, consumeAvailable, packetizeOne
and dmaMajorLoopIsr in ITCM. Four raw descriptors cover 672 µs at 24 MS/s.
The 199 available packet slots cover 33.432 ms before host service.
The locals margin is particularly sensitive to vector alignment.

Retained under `benchmark-scratch/release140/`, both `flex.AjFwUQ`
(initial port) and `flex.IsZvcG` (out-of-line tuple scan) failed with
31,776 bytes for locals, 992 short. Sharing the target settings adapter
removed duplicate lookup literals and moved the RAM vector table from
0x20002800 to 0x20002400. Packetization fits in ITCM again.

## Direct USB bench check

Use a flashed bare 600 MHz board with the bank idle and a known walking
pattern on D10–D13. Set LOCATOR from the list command and BUILD_ID from
the integrated manifest. Run locally at the bench. For shared rig HTTP
use only `firmware/tools/run_input_isolation.py` and resume retained jobs.

```bash
export PYTHONPATH=daq_api/src:.
python -m thingdone_daq.cli list --transport usb
for hz in 8000000 12000000 16000000 20000000 24000000; do
  python -m thingdone_daq.cli capture --transport usb --usb-locator "${LOCATOR:?}" \
    --expect-build-id "${BUILD_ID:?}" --source hardware --streams gpio \
    --gpio-width-bits 4 --gpio-policy raw --aux-bank-mode disabled \
    --gpio-sample-rate-hz "$hz" --duration 1 --strict-loss --json || break
done
```

Mask bits 0–4 enable pages 6–10 in ascending order. Page 6 uses ticks,
higher pages use sample indices. Reject a missing page, stale discovery
or settings, wrong backend, non-RAW policy, ADC or auxiliary activity,
bank ownership, unsafe PLL or inexact clock, busy pads or DMA resources.
Verify lane order and rate externally. Reject any overflow, descriptor
fault, unretired STOP word, loss or readback mismatch. A successful CLI
capture alone cannot qualify a rate.
