---
type: report
title: Local qualification of the experimental composite USB rate profiles
created: 2026-12-02
tags: [usb, digital-capture, firmware, simulation]
related:
  - '[[composite-usb-baseline]]'
  - '[[composite-usb-experiment]]'
---

# Composite USB rate qualification

All 73 scheduled simulations completed a five-second warmup, a 30-second acquisition and STOP. The 25 series cover native vendor USB, WebUSB with display on and off, GPIO8 and GPIO16, combined ADC/GPIO, RAW high-transition fixtures, compressed static fixtures, and a separate synthetic capacity source. The 72 acquisition windows exported the requested timing and reconciled sample counts at 1, 2 and 4 MS/s. All 73 windows reported zero parser, checksum and sequence errors and zero declared GPIO or ADC drops. Physical cadence, pin values and sustained throughput remain unverified.

## Measurement inputs

Use firmware and collector revision `8e11fdd36912b399cefea2ef1e48166f6e14502b`. The acquisition image is the `rates` entry. The `serial` entry identifies the Serial control. Both HEX files reproduced the earlier capture-path checkpoint byte for byte. Ten pinned-toolchain builds passed linker placement and allocation checks. The rate image has 32,864 bytes free for RAM1 locals and stack, 4,128 bytes free for RAM2 heap, and a 236-byte diagnostic USB IRQ estimate against a 256-byte budget. The JSON records every manifest path relative to the retained directory and its SHA-256 alongside the HEX SHA-256. [Builds, gate counts and report hashes](composite-usb-rate-local-validation.json)

## Recovery and replay

A control-only manifest stopped escalation at 2 MS/s with an unverified result. A simulated request carrying an independent reference was rejected at the same step. Both runs returned to 1 MS/s and passed. A separate wrong-board test retained a failed observation. The collector now gives different rates distinct comparison IDs and assigns the same ID to matched browser display arms.

The full-duration reports replayed byte for byte. The retained directory is `Working/phase07-local-8e11fdd/` under the dated playbook. It contains `scheduled/` for the full screens, `sweeps/` for the shorter CLI checks, `negatives/` for recovery, and `builds/` for firmware. From the experiment worktree, with `WORKING` set to the dated playbook’s Working directory, reproduce the aggregate and artifact checks with the following command.

```sh
PYTHONPATH="$PWD/daq_api/src:$PWD" "$WORKING/venv/bin/python" "$WORKING/phase07-local-8e11fdd/verify.py"
```

An initial native CLI launch supplied the browser simulator serial and failed board-identity admission. Its evidence remains under `Working/phase07-local-db68fde/`. The frozen runs used the serial advertised by each simulator.

The first complete Python run missed the 4 MS/s wall-clock threshold in a paced fake-device test while the browser simulations ran. A second run exposed a mocked retry clock that also advanced during subprocess waits. Test-only revision `e0a7ed5` confines that clock to the worker and runner. The original logs and the final suite log are retained together. The final suite passed 2,993 Python/native tests and 17,267 subtests with 29 skips. All 30 Node tests and 11 browser tests passed. The generator confirmed all 143 outputs.
