---
type: result
title: Firmware correctness and C versus C++ review
created: 2026-11-12
tags:
  - firmware
  - review
  - correctness
  - performance
related:
  - '[[firmware-resource-map]]'
  - '[[m7-performance-experiments]]'
  - '[[protocol-v3-dma-recovery]]'
---

# Firmware correctness and C versus C++ review

Reviewed revision: `251a3c58a0a23435631cabaff6c1063995d10d12`.
Target: supported Teensy 4.0, public v3, 600 MHz, GCC 15.2.1, `-O2`, no LTO.
Firmware source was unchanged. This review adds evidence, not fixes or a newly
qualified image. No board was flashed and no shared-rig job was submitted.

**Four correctness findings remain open. A wholesale C rewrite is not justified
by the compiler evidence.** The useful simplification is to reduce runtime
indirection, copied telemetry and duplicated ownership/lifecycle logic while
retaining fixed storage, typed interfaces and portable tests.

## Findings, in priority order

### F1 — P1: GPIO-only STOP can disable scatter/gather

Location: [gpio_raw_capture_teensy.cpp](../../firmware/src/gpio_raw_capture_teensy.cpp),
`waitForCompleteStopBoundary()`, lines 265–282, especially 272.

The 8-input GPIO-only path writes `CSR |= DREQ` to a live DMA TCD without
clearing DONE or excluding a descriptor-retirement window. On RT1060, writing
CSR with DONE set forces ESG low. At the next completion, DLASTSGA is then a
destination adjustment instead of the next descriptor address. The ADC path
already addresses this exact mechanism with a headroom check and `DMA_CDNE`.
The GPIO path was missed. The register behavior is specified in the
[NXP RT1060 reference manual, eDMA TCD CSR description](https://www.pjrc.com/teensy/IMXRT1060RM_rev3.pdf).

The deterministic probe executes the actual GPIO boundary function with the
same DONE/ESG register rule used by the existing ADC regression test. It returns
success with **ESG cleared**. Expected effects include an invalid DMA destination,
a hardware fault and incorrect STOP-boundary accounting; this review does not
claim an observed arbitrary memory write or a measured hardware failure rate.
Combined acquisition uses `stopAfterTriggers()` and does not take this branch.

Fix: apply the ADC coherency protection to this boundary, including protection
against DONE becoming set between the read and write. Prefer one reviewed
register-level primitive shared by both paths. Test DONE already set, retirement
between accesses, pending IRQ, timeout and ordinary completion, then qualify
GPIO-only STOP/restart on the board.

### F2 — P1: complete trailing raw losses disappear from public v3 counters

Locations: [adc_frame_packer.cpp](../../firmware/src/adc_frame_packer.cpp),
`consume()` lines 173–180 and `stopProduction()` lines 80–85;
[acquisition_controller.cpp](../../firmware/src/acquisition_controller.cpp),
`adcPathDrained()` lines 668–675;
[firmware_runtime.cpp](../../firmware/src/firmware_runtime.cpp),
`publishPacketStatistics()`.

Raw ADC losses become packet-level losses only when a later retained buffer
reveals a gap in `first_pair`. If DMA fills the ring, loses complete generations
to the overflow sink, and then stops before another retained generation, the
packer never sees that gap. Drain simply stops the packer. Public v3 produced/
dropped counters come from the packet pipeline, and its health diagnostics do
not include raw-ring overruns or `pairs_lost`.

The probe uses the production DMA ring and packer with the public 1008-pair
layout. Ten complete generations arrive before servicing; eight are retained
and two are lost. STOP contributes **zero partial pairs**. Results:

| Measurement | Observed |
| --- | ---: |
| Raw pairs captured | 10,080 |
| Raw pairs lost | 2,016 |
| Packet items produced | 8,064 |
| Packet items dropped | **0** |
| Packet frames dropped | **0** |
| DMA / invariant errors | 0 / 0 |

The surviving frames form a contiguous prefix, so sequence checking cannot
expose the missing suffix either. This is complete-frame loss, independent of
any policy allowing partial STOP tails to be discarded. It can make a final
v3 health assessment appear lossless.

Fix: reconcile the terminal raw production position with the packer's consumed/
projected position before closing packet production. Account each complete lost
interval once; keep partial-tail semantics separate. Inspect the equivalent
GPIO/paired-GPIO paths as well: their gap projection also depends on a successor.
The numerical reproduction here establishes the ADC case only.

### F3 — P2: DMA failure detection depends on an interrupt the failure may prevent

Locations: [adc_dma_capture_teensy.cpp](../../firmware/src/adc_dma_capture_teensy.cpp),
`servicePendingDmaPair()` lines 643–657 and `serviceOwnership()` lines 1126–1128;
[gpio_raw_capture_teensy.cpp](../../firmware/src/gpio_raw_capture_teensy.cpp),
`dmaMajorLoopIsr()`;
[gpio_dual_bank_capture_teensy.cpp](../../firmware/src/gpio_dual_bank_capture_teensy.cpp),
`publishCompletion()`.

The ADC service returns success immediately if the ADC1 completion bit is clear,
before checking DMA_ERR. Only ADC1's DMA completion NVIC line is enabled.
Main-loop service does not poll DMA_ERR, and runtime fault checks read only the
software fault latch. The project does not enable/handle the DMA error interrupt.
GPIO DMA errors are likewise tested from completion processing.

A channel failure before its next major completion need not supply another
completion wakeup. The probe sets `DMA_ERR=2`, `DMA_INT=0`; even explicitly
calling the ADC service reports **success, faulted=false, zero recorded DMA
errors**. Normal main-loop service has less opportunity to detect it. Acquisition
can remain logically RUNNING with no forward progress. ADC_ETC diagnostics may
subsequently show an error; they do not repair this missing DMA fault transition.

Fix: check owned-channel DMA errors independently of completion bits, through a
bounded cooperative poll or a deliberately owned DMA error IRQ, and latch the
fault before teardown. Test an error with no pending completion and loss of the
sole enabled completion channel. Hardware fault injection remains outstanding.

### F4 — P2: failed arm cleanup is forgotten

Locations: [adc_trigger.cpp](../../firmware/src/adc_trigger.cpp),
`Scheduler::arm()` lines 182–187 and `stop()` lines 194–201;
[acquisition_controller.cpp](../../firmware/src/acquisition_controller.cpp),
`rollbackStart()` lines 459–509.

An arm operation can fail its final readback after enabling hardware. The
scheduler calls `platform_.stop()` but ignores failure and leaves `running_`
false with its earlier ready snapshot intact. A subsequent `stop()` returns true
without invoking the hardware. Controller rollback checks `running()`, ignores
DMA teardown results, stops packers and clears its run state even when cleanup
was not verified. The target ADC teardown explicitly refuses to stop while
triggers are still enabled.

The existing trigger fake reproduces this: arm fails, cleanup fails, cleanup
then becomes possible, but explicit STOP reports **success with zero retry
calls** and readiness remains true. This establishes the state-machine defect;
it does not assert that ordinary peripheral writes spontaneously fail.

Fix: retain a cleanup-pending/fault state until hardware stop is verified; have
controller rollback retain ownership and retry failed cleanup. Also drain or
explicitly discard buffers captured before an arm readback failure. Test failure
of rollback itself, not only failure of each forward START step.

## C++ architecture and performance assessment

The current design is closer to embedded C with typed module boundaries than
to an allocation-heavy object framework. Acquisition uses fixed arrays and
explicit buffer states. Samples are processed in batches. No project heap
allocation was found in the reviewed acquisition path; the `new (storage)`
expressions construct objects in existing fixed memory. The pinned build disables
exceptions, RTTI and thread-safe static guards. RAII interrupt guards preserve
PRIMASK across nesting; replacing those with scattered manual restore calls
would increase correctness risk without an inherent speed benefit.

There is nevertheless measurable architectural overhead:

| Current implementation | Evidence from this build | Preferred simplification |
| --- | --- | --- |
| Full snapshot just to read a fault bit | `Controller::activePathFaulted()` reserves 704 bytes including saved LR and calls virtual `rawSnapshot()`; reached twice per running loop | Narrow fault/progress query; construct coherent full snapshots only for telemetry |
| Control objects initialized on every loop | `FirmwareRuntime::service()` reserves 4,336 bytes including saved registers; before `takeCommand()`, it clears 376-byte report, 184-byte parsed command and 1,540-byte response | Move response initialization and command scratch into a cold command-handling path; retain explicit initialization of every transmitted byte |
| Virtual critical-section/cache adapters | M7 disassembly retains vtable loads and `BLX` in ring acquisition/release; adapters are forced out of line in flash | Compile-time platform binding or direct inline target primitives for hot ownership operations; retain host fakes |
| Runtime polymorphic tables | 23 project vtables occupy **780 bytes of DTCM**, excluding object vptrs; deleting destructors also retain `operator delete`/`free` symbols | Use runtime polymorphism only where needed; function-pointer tables in C have similar indirect-call costs |
| Packet bookkeeping scans 200 records | `beginFill()` updates high water by scanning ownership; publication scans READY records; pressure eviction validates/scans candidates | Maintain counts on transitions and an explicit free-index structure; retain invariant checks in tests/debug |
| Generic fairness arithmetic | Public-v3 `coverageFrames()` calls `__aeabi_uldivmod` | Precompute the supported 1:4 or 1:2 coverage ratio; specialize the common schedule without losing loss/fairness invariants |
| Repeated payload work | RAW checksum before deferred compression, another checksum afterward; ADC 12-bit validation before framing and again before packing; GPIO scratch-to-source copy | Establish one validation/publication boundary and checksum the final representation; evaluate swapping scratch ownership instead of copying |
| Generic GPIO8 RLE emitter | `equalItem()` and `writeRecord()` are explicitly `noinline,noipa` in flash; general encoder calls them inside its loop | Specialize the 8-bit emitter or selectively inline these helpers, then measure mixed-run data as well as constant/RAW fallback cases |

These are code-generation and algorithmic observations, **not measured CPU
percentages or promised speedups**. In particular, snapshot construction and
repeated payload passes are stronger initial candidates than changing class
syntax. A C `struct` plus functions can express a simpler design, but the same
simplification is available in C++ without losing compile-time checks or tests.

The actual acquisition architecture should retain three clear boundaries:
DMA ownership/publication; cooperative packing/codec/USB; cold control/diagnostic
handling. Avoid generic cross-layer snapshots as hot-path dependencies. Isolate
legacy/private experiment selection from the common v3 execution path where
feasible. ADC, GPIO and paired GPIO need different hardware scheduling, but
shared register invariants should not be independently reimplemented: F1 is a
concrete consequence of the current duplication.

### Fresh C versus C++ compiler comparison

Reran `firmware/tools/m7_performance.py --objects` with the pinned ARM compiler.
The same kernel compiled as C11 and C++17 is byte-identical in all eight matched
optimization/placement pairs:

| Optimization | C bytes | C++ bytes |
| --- | ---: | ---: |
| `-Os` | 214 | 214 |
| `-O1` | 206 | 206 |
| `-O2` | 218 | 218 |
| `-O3` | 218 | 218 |

Flash versus ITCM placement also leaves the kernel bytes identical. The current
production dual-bank C++ kernel is 240 bytes at `-O2`; the experimental source is
218 bytes in either language. That difference is the expression/layout choice,
not a C-language advantage. This is a controlled kernel comparison, not proof
that every C and C++ program has equal performance.

### Memory placement limits the optimization budget

Fresh normal build: build ID `thingdaq-e0c750868be7c5c2`.

| Region | Bytes |
| --- | ---: |
| ITCM code | 32,504 |
| Current ITCM-bank padding | **264** |
| RAM1 variables | 458,496 |
| RAM1 stack/locals available | 33,024 |
| RAM2 allocated | 520,192 |
| RAM2 heap margin | 4,096 |

Only 256 bytes of stack/locals headroom remain above the required 32 KiB floor.
Crossing the next ITCM bank boundary consumes another 32 KiB of FlexRAM,
leaving approximately 256 bytes for locals if data is unchanged. Blanket `-O3`,
large template specializations, or moving whole subsystems into ITCM therefore
needs a new placement budget. Many functions called "cold" actually execute
every loop or ISR, and `noipa` prevents the compiler from simplifying across
those boundaries. Recover code space before selectively moving measured hot
functions. Keep the existing build gates.

## Validation and limitations

- Firmware suite: **1,458 passed, 12 skipped, 838 subtests passed**.
- Supported firmware build: passed existing identity/resource gates, no upload.
- Existing pressure/recovery test plus all six public-v3 portable regression
  scenarios: passed under Clang AddressSanitizer and UndefinedBehaviorSanitizer.
  GCC 13 sanitizer compilation rejected existing constexpr pointer assertions;
  Clang was used without modifying those assertions. Clang ignores the two GCC
  per-function `optimize` attributes, so this is host correctness evidence only.
- Four additional deterministic probes reproduce the findings above. They reuse
  existing fakes and production code; the register probes extract the actual
  functions, following the existing interrupt-order test approach.
- C/C++ object comparison: all eight matched pairs have equal machine-code hashes.

Manual review concentrated on runtime/control dispatch, acquisition lifecycle,
DMA rings and target adapters, packing/codecs, packet admission/loss/fairness,
USB ownership/backpressure, synchronization, and linked-code/resource costs.
The approximately 31,000-line production source inventory is not claimed to have
received formal verification. Portable tests cannot establish DMA bus timing,
cache coherency on silicon, analog accuracy, interrupt WCET or thermal margin.
The historical qualification remains evidence for its tested workloads; it does
not cover these newly identified failure combinations.

Reproduce the additional probes from the repository root:

```bash
python3 doc/results/experiments/firmware-review-20261112/reproduce.py
```

The script writes generated headers/executables only to ignored
`firmware/build/review-20261112/probes/`. It prints observations and is deliberately
not a new passing regression gate for known-bad behavior. Fixes should turn these
scenarios into normal assertions of the corrected behavior in the existing tests.
See the retained [evidence snapshot](experiments/firmware-review-20261112/evidence.json)
and [probe source](experiments/firmware-review-20261112/reproduce.py).

Recommended order: fix F1 and F2, close F3/F4 recovery gaps, add the corresponding
regression gates, then measure the narrow snapshot/initialization/codec changes
on the rig. Preserve wire compatibility and requalify the exact changed artifact.
