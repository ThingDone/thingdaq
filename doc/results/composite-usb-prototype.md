---
type: report
title: Simulated composite USB acquisition · PASS
created: 2026-12-02
tags: [usb, protocol-v3, simulation]
related:
  - '[[composite-usb-experiment]]'
---

# Simulated composite USB acquisition · PASS

Hardware USB speed, device CPU load, and physical timing are unmeasured.

GPIO totals count delivered snapshots. ADC totals count delivered pairs. Queue columns give peak occupancy and capacity.

| Chunk policy | Scenario | Passed/runs | GPIO samples | ADC pairs | Byte queue peak/cap | Block queue peak/cap | Checksum errors | Sequence errors | GPIO lost | ADC pairs lost | Result |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| packet-fragmented | healthy | 8/8 | 582912 | 64768 | 513/65536 | 4/64 | 0 | 0 | 0 | 0 | PASS |
| packet-fragmented | slow-consumer | 1/1 | 4048 | 0 | 513/65536 | 1/1 | 0 | 0 | 8096 | 0 | PASS |
| batched | healthy | 8/8 | 582912 | 64768 | 16384/65536 | 4/64 | 0 | 0 | 0 | 0 | PASS |
| batched | slow-consumer | 1/1 | 4048 | 0 | 12324/65536 | 1/1 | 0 | 0 | 8096 | 0 | PASS |

The slow consumer uses a one-block queue. Its verdict includes reconciliation of declared losses against device production.

## Reproduce

Source revision `0abcc5d8dd8943181daa471d05b7f633c1892757`. See [[composite-usb-experiment]] for environment setup.

```bash
WORKING=/home/bill/agents/teensy_daq/.maestro/playbooks/2026-12-02-Teensydaq/Working
cd "$WORKING/composite-webusb"
source "$WORKING/venv/bin/activate"
python firmware/tools/composite_usb_probe.py --simulate --output "$WORKING/checkpoint-run" --seed 0 --frame-count 32 --queue-capacity 65536
```

## Checkpoint validation

All 18 captures reached STOPPED, closed the transport, and drained every pending frame. Each healthy settings tuple produced identical GPIO and ADC digests under both transfer policies. The four traces in `checkpoint-run/acquisition.html` matched bits D0–D3 of the decoded samples in `checkpoint-run/acquisition.json`.

The two seed-0 runs at `a3eed58` produced byte-identical HTML and run plans. Their acquisition JSON matched after excluding the creation date, host elapsed time, and read calls including idle polls. The checkpoint run matched those results after also accounting for the new Git revision and output path. The source and configuration SHA-256 values matched across all three runs.

With the environment above active, the first pytest command passed 343 tests and 115 subtests. The adversarial v3 suite passed another 111 tests. Ruff passed for every changed Python file.

```bash
export TMPDIR="$WORKING/tmp" PYTHONDONTWRITEBYTECODE=1
python -m pytest -q -p no:cacheprovider --basetemp="$(mktemp -d "$WORKING/pytest-handoff-XXXXXXXX")" \
  firmware/tests/test_composite_usb_*.py daq_api/tests/test_transport_reader.py \
  daq_api/tests/test_simulator_v3.py daq_api/tests/test_protocol_v3_codecs.py \
  daq_api/tests/test_parser_adversarial.py daq_api/tests/test_protocol_vectors_exhaustive.py
python -m pytest -q -p no:cacheprovider --basetemp="$(mktemp -d "$WORKING/pytest-v3-handoff-XXXXXXXX")" \
  daq_api/tests/test_python_v3_adversarial.py
python -m ruff check --no-cache daq_api/src/thingdone_daq/simulator_v3.py \
  firmware/tools/composite_usb_*.py firmware/tests/test_composite_usb_*.py
```

The in-memory adapter exercises protocol framing and SDK queue accounting. Device ticks come from the simulator. USB enumeration, browser permissions, firmware execution, and sustained hardware throughput still require a physical device.

## Phase 01 changes

| Paths relative to the experimental worktree | Purpose |
| --- | --- |
| `experiments/composite-usb.json` | Pinned settings, seeds, and queue limits |
| `daq_api/src/thingdone_daq/simulator_v3.py` | Simulator support for acquiring the configured streams |
| `firmware/tools/composite_usb_{probe,transport,capture,report}.py` | CLI, bounded transport, SDK capture, and evidence rendering |
| `firmware/tests/test_composite_usb_{probe,transport,report}.py` | Replay, fault injection, transport boundaries, and report validation |
| `doc/architecture/composite-usb-experiment.md`, `doc/results/composite-usb-prototype.md` | Experiment setup and validated simulation results |
| `.maestro/playbooks/2026-12-02-Teensydaq/Phase-01-Offline-Transport-Prototype.md` | Execution checklist and checkpoint history |
