# Phase 01: Offline Transport Prototype

Create the experimental branch and a hardware-free, end-to-end protocol-v3 acquisition demo that exercises transport fragmentation, decodes real protocol frames, and displays a small digital waveform with stream-health results. This phase establishes reusable experiment configuration and evidence formats without requiring a connected Teensy, rig credentials, browser USB permission, or user decisions. Its output demonstrates protocol and harness correctness; simulated timings are never evidence of USB performance.

## Tasks

- [x] Prepare an isolated execution workspace and reuse the existing project foundation:
  - Read applicable `AGENTS.md` files, inspect Git status and existing branches/worktrees, and locate `daq_api/src/thingdone_daq/{transport,simulator_v3,session_v3,reader,synthetic}.py`, `firmware/tools/{build_firmware,baseline_prototype,experiment_evidence,run_input_isolation}.py`, and their tests before adding equivalents.
  - Use branch `experiment/composite-webusb`; reuse its existing worktree if present, otherwise create an isolated Git worktree under `/home/bill/agents/teensy_daq/.maestro/playbooks/2026-12-02-Teensydaq/Working/composite-webusb/` from the current committed repository revision. Keep the shared checkout and unrelated edits intact. All subsequent phase code paths are relative to this experimental worktree.
  - The user's explicit experimental-branch scope takes precedence over the repository's default `origin/main` checkpoint destination for this playbook: commit and push verified work to `origin/experiment/composite-webusb`, without promoting it to main. Preserve the remaining repository validation and rig rules.
  - Create an isolated Python environment in `Working/`, install the existing SDK and its development extra from `daq_api/`, and record the Python executable, worktree, branch, and base commit in `Working/composite-webusb-session.json`. Resume this file in later phases instead of creating another experiment.
  - Verified at base `251a3c58a0a2`. Maestro registered the experiment worktree under `/home/bill/agents/thingdaq_worktrees/experiment/composite-webusb` and `Working/composite-webusb` links to it. The SDK and dev extra are installed in `Working/venv`. The executable, worktree, branch, and base are recorded in `Working/composite-webusb-session.json`. Dependency checks passed, and the transport reader and v3 simulator suites passed all 103 tests.

- [x] Add executable experiment configuration and the prototype's module/CLI scaffold:
  - Search `experiments/experiment-matrix.json`, existing build manifests, and protocol-v3 fixtures for patterns; add `experiments/composite-usb.json` with a versioned schema, baseline source revision, fixed 600 MHz CPU, 1 MS/s initial GPIO setting, 8/16-input cases, digital-only/combined cases, RAW and compressed policies, deterministic pattern seeds, and bounded host queues.
  - Default to a reproducible patch of Teensy core 1.62.0 with Arm GNU 15.2.1; do not migrate to TinyUSB in this experiment. Preserve protocol-v3 wire framing and existing released builds. Vendor bulk will own acquisition commands and samples; composite CDC initially needs only identification and read-only status. Full composite CDC acquisition remains optional.
  - Create `firmware/tools/composite_usb_probe.py` using existing tool import/CLI conventions, with explicit `--simulate`, `--output`, deterministic seed, frame-count, and queue-capacity options. Simulation must be the runnable mode in this phase and must not discover USB hardware or contact the rig.
  - Alongside this implementation, write `doc/architecture/composite-usb-experiment.md` describing these defaults and evidence semantics. For this and every new knowledge/report Markdown artifact throughout the playbook, use YAML front matter containing `type`, `title`, execution-date `created`, `tags`, and `related`, plus resolvable `[[Document-Name]]` links. Use existing `doc/` conventions, not a parallel `docs/` tree.

  - Added the pinned experiment matrix, simulated CLI preflight, architecture reference, and CLI/configuration tests. The probe resolved all eight settings tuples on the v3 persona and wrote a reproducible run plan. The focused CLI, transport reader, and v3 simulator suites passed (108 tests).

- [x] Implement a bounded simulated bulk adapter using the existing `ByteTransport` contract and `SimulatedV3Device`:
  - Reuse `InMemoryTransport` and the existing parser where possible; add an injectable chunking adapter instead of another protocol implementation. Support reads that split headers/payloads, combine several frames, and return short or empty results, plus partial writes bounded by deadlines.
  - Supply deterministic packet-fragmented and batched policies. Treat 64/512-byte sizes as boundary test inputs, not assumed application-frame sizes; both policies must produce identical decoded samples.
  - Preserve `is_open`, `read`, `write`, `flush`, and idempotent `close` behavior, with bounded storage and explicit queue-overflow/timeout reporting. Keep optional fast paths optional so existing transports remain compatible.
  - Pushed checkpoint `023ee2e` to `origin/experiment/composite-webusb`. The probe now uses the bounded adapter for v3 discovery. Tests decoded identical ADC/GPIO samples under fragmented and batched reads, verified overflow byte accounting, and exercised the SDK write deadline. All 318 focused tests and Ruff checks passed.

- [x] Implement the prototype acquisition and evidence pipeline:
  - Drive INFO/capability discovery, CONFIGURE, START, incremental decoding, STATUS, STOP, tail drain, and close through the real SDK v3 session path. Use deterministic high-transition GPIO data, including 8-bit and 16-bit inputs, and at least one combined ADC/GPIO run.
  - Produce versioned JSON containing `evidence_kind=simulation`, source/configuration hashes, seed, settings, frame and logical-sample counts, checksum/sequence errors, declared loss, host queue high-water bytes, I/O calls, and final stopped state. Distinguish observed host processing time from simulated device time.
  - Implement a deliberate slow-consumer case with deterministic overflow handling, so the report visibly distinguishes healthy acquisition from accurately reported loss. Do not silently discard data or count compressed wire bytes as raw sample throughput.

  - Pushed and verified `621c845` on `origin/experiment/composite-webusb`. All 16 matrix captures matched across transfer policies and reached STOPPED. Both three-frame slow-consumer captures delivered 4,048 GPIO samples and declared the other 8,096 lost. The negative test rejected an omitted loss report. The focused suites passed 858 tests with 6 skipped, and Ruff passed. Evidence from the committed revision is in `Working/acquisition-check/acquisition.json`.

- [x] Add a visible, dependency-light demo result:
  - Have the probe print a concise pass/fail table for each chunking policy and write a standalone HTML report beside its JSON, with a small decoded digital waveform, sample totals, queue occupancy, and error/loss counts. Use plain HTML/SVG and no remote assets.
  - Clearly label every view as simulated and leave hardware USB speed, device CPU load, and physical timing unmeasured. Include the exact reproduction command and source revision.
  - Generate `doc/results/composite-usb-prototype.md` from the same result data using the front-matter convention and links to `[[composite-usb-experiment]]`; make missing/corrupt result fields fail generation instead of inventing values.

  - Generated the standalone waveform and policy table in `Working/demo-result/acquisition.html` and the tracked Markdown summary from source `735d66c`. All 18 simulated captures passed. Each slow-consumer case accounted for 8,096 lost GPIO samples. Verified the files against the JSON, passed 120 focused tests and Ruff, and confirmed checkpoint `6a8aae3` on `origin/experiment/composite-webusb`.

- [x] Write focused prototype tests separately from implementation:
  - Add tests beside the existing transport/simulator tests for split/coalesced frames, partial writes, empty reads, bounded overflow, timeouts, repeatable seeded samples, checksum corruption, sequence gaps, STOP tail handling, and repeated close.
  - Add CLI smoke tests asserting the default documented simulated invocation completes without USB, network, credentials, or a browser, creates parseable JSON/HTML, and returns nonzero for unexpected health failures.
  - Assert fragmentation policies yield identical logical samples, simulation reports cannot claim measured USB gains, and the intentional overflow case passes only when loss is correctly accounted for.

  - Verified test-only checkpoint `a3eed58` on `origin/experiment/composite-webusb`. The CLI produced JSON and a standalone waveform with an empty user environment. Seeded GPIO and ADC digests matched across both transfer policies and on replay. Injected checksum corruption failed the capture, a missing GPIO frame returned CLI status 1, and STOP drained an in-flight ADC frame without loss. All 333 focused tests and Ruff checks passed.

- [x] Run the prototype and fix failures until it is independently reproducible:
  - From the experimental worktree, run the selected environment's Python on `firmware/tools/composite_usb_probe.py --simulate --output <Working/prototype-run>`, using the implemented CLI and explicit v3 simulator persona.
  - Run the newly added tests and existing `daq_api/tests/test_transport_reader.py`, `daq_api/tests/test_simulator_v3.py`, and relevant protocol-v3 parser tests with `python -m pytest`; run `python tools/generate_protocol.py --check` if generator outputs were touched.
  - Verify the generated HTML and JSON using automated structure/content assertions, confirm clean STOP and nonempty decoded waveforms, and rerun once with the same seed to compare deterministic content while excluding timestamps/timing measurements.

  - Ran the default v3 simulation at `a3eed58` and replayed its recorded seed-0 command. Both runs passed all 18 captures, closed the transport, and reached STOPPED with zero pending frames. All four SVG traces matched decoded GPIO samples. The HTML and run plans were byte-identical, and acquisition JSON matched after excluding the creation date, elapsed time, and idle-inclusive read count. Evidence is in `Working/prototype-run` and `Working/prototype-run-first`. The prototype, transport, simulator, codec, parser, and vector suites passed 454 tests and 115 subtests.

- [x] Complete the validated checkpoint and leave a concrete handoff:
  - Update the generated prototype report with exact commands, validation results, changed paths, and explicit limitations. Keep raw scratch output and the environment under `Working/`; commit only intentional source, tests, configuration, and compact structured evidence.
  - Inspect the diff and Git status, stage only this phase's completed work, commit it, and push `HEAD` to `origin/experiment/composite-webusb` without force. Verify the remote branch contains the checkpoint; never bypass a failing required gate or include unrelated changes.
  - Update the local session record with checkpoint hash and reproducible demo command. Phase completion requires a working offline demo and passing local checks; no physical measurement or human action is required.

  - Published the generated capture table, replay and test commands, phase paths, and simulation limits in [[composite-usb-prototype]]. The seed-0 checkpoint capture matched the retained replay for all 18 cases. All 454 focused tests, 115 subtests, and Ruff passed. The local session record in `Working/composite-webusb-session.json` identifies the handoff commit and demo command.
