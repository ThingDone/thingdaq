---
type: reference
title: Composite USB acquisition experiment
created: 2026-12-02
tags: [usb, protocol-v3, simulation]
related:
  - '[[protocol-v3-upgrade]]'
  - '[[acquisition-pipeline]]'
---

# Composite USB acquisition experiment

Vendor bulk carries acquisition commands, replies, and sample frames. CDC provides identification and read-only status. Full acquisition over CDC is optional. Both interfaces use the existing protocol-v3 framing described in [[protocol-v3-upgrade]]. A USB transfer can contain part of a frame or several frames.

The firmware target is Teensy 4.0 at 600 MHz. The experiment uses the Teensy USB stack. The build design calls for applying a version-controlled patch to a clean, isolated Teensy core 1.62.0 and compiling with Arm GNU 15.2.1. A hardware build manifest must identify the upstream core, patch hash, and compiler. The offline probe requires only the Python SDK.

## Run the simulation preflight

From the experimental worktree, using the Python environment in the playbook session record, run

```bash
python firmware/tools/composite_usb_probe.py --simulate --output "$WORKING/scaffold-run"
```

Set `WORKING` to the playbook's `Working` directory. The command opens the SDK's explicit v3 simulator, reads its capabilities, and writes the eight advertised settings tuples to `run-plan.json`. Each tuple is serialized as the v3 CONFIGURE payload in little-endian hex.

`experiments/composite-usb.json` pins the baseline commit and supplies the defaults. The matrix crosses 8 or 16 digital inputs with GPIO alone or GPIO plus ADC and two encoding policies. RAW selects raw for both streams. The compressed policy permits GPIO RLE with raw fallback and selects PACK12 for ADC. GPIO runs at 1 MS/s and active ADC runs at 1 million pairs/s. Each width has a fixed pattern seed. The probe XORs it with `--seed` (default 0), so both encoding policies use the same seed at a given width.

`--frame-count` defaults to 32 total data frames per case. `--queue-capacity` defaults to 65,536 bytes for the planned host byte queue. The SDK reader also bounds decoded blocks, events, and pending requests separately. The plan records the requested capture budget. Preflight checks device support without starting acquisition.

## Evidence semantics

`evidence_kind=simulation` identifies an in-memory peer. The run plan records configuration discovery. Stream-health evidence requires a capture with observed frame counts, decoded sample counts by stream, checksum errors, sequence gaps, declared loss, queue high-water bytes, and final stopped state. A deliberate overflow case must account for the discarded data. See [[acquisition-pipeline]] for the reader and queues.

Report encoded wire bytes and decoded logical samples separately. Device ticks describe simulated time. Host elapsed time measures host processing. USB link throughput, device CPU load, and physical sample timing require hardware measurements.
