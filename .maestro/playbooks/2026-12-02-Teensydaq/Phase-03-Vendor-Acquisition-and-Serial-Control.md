# Phase 03: Vendor Acquisition and Serial Control

Connect the vendor endpoints to the existing acquisition pipeline while keeping Serial available for identification and read-only status. Preserve protocol-v3 framing, bounded queues, data ownership, and accurate loss accounting across partial transfers and session changes. This phase delivers firmware that can run the full acquisition lifecycle on the vendor interface and deterministic host-side tests of its lifecycle before physical qualification.

## Tasks

- [x] Resume the experimental worktree and implement a small transport-neutral firmware boundary:
  - Read applicable instructions, Phase 02 artifacts, and `usb_transport`, `teensy_usb`, `firmware_runtime`, `acquisition_controller`, `packet_buffer_pipeline`, `dma_buffer_ownership`, and their tests before changing abstractions.
  - Reuse `CdcByteStream`/`CdcTransport` frame scheduling, response reservations, partial-write handling, and lower-priority data-source behavior. Introduce a generic name/adapter only where needed; retain compatibility aliases if that avoids unrelated churn.
  - Add explicit build/runtime selection for Serial-only acquisition versus composite vendor acquisition. Keep the default released Serial behavior and its USB autoflush race guard. Do not instantiate a second acquisition engine or duplicate the packet pool for the composite profile.

  - Bound the existing runtime and packet pool to one profile-selected byte stream. Serial uses the guarded CDC adapter. Composite selects a closed vendor adapter pending the endpoint driver and session protocol. Both profiles use the same frame scheduler, response reservations, and partial-write path.
  - The pinned Serial and composite builds passed allocation and memory checks. Both retained 33,024 bytes of RAM1 headroom. RAM2 headroom was 4,096 bytes for Serial and 3,968 for composite. Checked adapter selection and single-runtime storage in both ELFs and verified all eight artifact hashes.
  - The full suite passed 2,751 tests and 17,190 subtests, with 27 skipped. Focused coverage included profile selection, CDC DTR, autoflush, partial writes and packet ownership. Build manifests and logs are under `Working/transport-boundary-EUmrfe/`. Physical USB behavior remains unverified.

- [x] Implement the Teensy vendor bulk endpoint driver: <!-- MAESTRO:MODEL tier="high" effort="high" reason="Asynchronous USB DMA, cache coherency, and frame-buffer ownership can silently corrupt samples; the driver requires careful concurrency and lifetime reasoning." -->
  - Reuse verified pinned-core transfer primitives and inspect its existing experimental endpoint callbacks before introducing replacements. Configure the endpoints selected in Phase 02 for both high and full speed, with bounded RX/TX descriptor and buffer pools.
  - Implement the byte-stream adapter's available/read/write/capacity operations as nonblocking or explicitly bounded operations. Queue multiple packets per application transfer where supported; never wait indefinitely in an ISR or the acquisition loop.
  - Place USB DMA buffers/descriptors in accessible memory with correct alignment and cache clean/invalidate operations. Define ownership transitions for CPU, USB DMA, and packet storage; release a source frame after copying into owned TX storage, or only after completion if using direct DMA references.
  - Handle partial writes, busy endpoints, short packets, exact-packet-multiple tails, ZLP/flush policy, endpoint halt, bus reset, deconfiguration, and reconnect. USB transfer boundaries must not become protocol-frame delimiters.

  - Implemented HS/FS EP5 using two 1,024-byte TX and two 512-byte RX DMA pages, reclaimed from composite CDC RX. The adapter copies TX bytes and fences descriptor reuse on completed endpoint flush. The pinned composite build passed memory checks with 33,088 bytes free in RAM1 and 3,968 in RAM2. All 30 focused tests and 14 subtests passed, including delayed completion, fragmented RX, ZLPs, and cancellation at both speeds. Physical USB verification remains pending.

- [x] Implement explicit vendor session lifetime and recovery: <!-- MAESTRO:MODEL tier="high" effort="high" reason="Vendor interfaces lack CDC DTR, so process death and reconnect require a bounded ownership state machine that cannot mix runs or replay stale transfers." -->
  - Define an experiment-only interface-scoped control protocol for session open, keepalive, close, and generation query, using request codes distinct from descriptor requests. Keep acquisition commands/data in unchanged v3 frames on bulk endpoints.
  - Default to a 1-second host keepalive and 5-second firmware lease, stored in experiment configuration; validate that bounded control servicing supports them. Scope ownership and stale-request rejection to a session generation/token and reject conflicting opens while a healthy session owns acquisition.
  - Do not treat USB configuration or interface enumeration as an open acquisition session. On explicit close, lease expiry, reset, or disconnect, stop capture safely, cancel outstanding endpoint work, account for incomplete data, clear request/parser state, and start a new generation on the next accepted open.
  - Preserve a way to retrieve the previous session's final loss/stopped summary without accepting its stale commands or emitting its remaining bytes into the new stream. Session transitions must not depend on CDC DTR.

  - Added the interface-2 EP0 session protocol, with generation-scoped open/keepalive/close and a retained final-run summary. Close, lease expiry, bus events and endpoint faults fence a new open until capture, protocol queues and DMA have retired. The experiment configuration sets a 1,000 ms keepalive and a 5,000 ms lease. The wire contract and loss-counter definitions are in [[composite-usb-descriptors]].
  - Both pinned builds and all eight artifact hashes passed verification. Free RAM1/RAM2 was 33,024/4,096 bytes for Serial and 32,992/3,968 bytes for composite. The full suite passed 2,754 tests and 17,192 subtests, with 27 skipped. Logs and manifests are in `Working/vendor-lifecycle-1796229042633/`. Validation used host fakes and target builds. Physical USB qualification remains pending.

- [x] Route vendor acquisition and independent CDC identification/status:
  - Route vendor INFO/capabilities, CONFIGURE, START, STATUS, STOP, and stream data through the existing v3 runtime. Use one acquisition owner and return responses to the requesting channel without interleaving frames.
  - Give composite CDC a bounded independent parser/response queue supporting at least identity and read-only status; reuse INFO/capabilities/settings encoders where practical. Return a defined supported error for mutating/acquisition requests on CDC in this profile.
  - Keep request correlation and any retry/deduplication state scoped to the ingress session. Opening/closing Serial or toggling DTR while vendor acquisition runs must not reset that acquisition, consume its counters, steal its responses, or trigger a watchdog failure.
  - Retain full acquisition on the separate Serial-only build as the baseline/rollback. Leave composite CDC acquisition disabled unless a later optional implementation can pass explicit memory and ownership tests.

  - Kept one vendor acquisition owner. Composite CDC serves v3 INFO, GET_CAPABILITIES, GET_SETTINGS and GET_STATUS through a separate parser, single response slot and session-scoped request-ID window. DTR edges retire only the CDC endpoints. Valid acquisition requests on CDC return `UNSUPPORTED_CONFIGURATION`.
  - Host tests verified continued sample delivery under CDC backpressure, live status, denied mutations, and close/reopen during a partial reply. The full suite passed 2,754 tests and 17,193 subtests with 27 skipped. Final focused checks passed 193 tests and 65 subtests with two skipped.
  - Both pinned builds passed placement and headroom checks. Serial retained 33,024/4,096 bytes free in RAM1/RAM2. Composite retained 32,928/4,256 bytes with all 200 packet frames. One reclaimed 2,048-byte CDC TX page funds 1,760 bytes of query buffers. The manifests and logs are in `Working/serial-queries-zAh4DD/`. Physical USB qualification is pending.

- [x] Add comparable transport and pressure telemetry with checked memory budgets:
  - Extend existing statistics/runtime-health snapshots with vendor queue high-water marks, pending/completed bytes and transfers, short/busy writes, USB servicing cycles, session-generation events, and DMA/packet pool pressure. Read snapshots without resetting another channel's measurements.
  - Preserve the public v3 packet layouts. Carry experimental-only telemetry through a versioned diagnostic control response or existing extensible mechanism; reject unknown diagnostic versions cleanly.
  - Separate captured, queued, accepted-by-USB, completed-by-USB, and host-received counts. Preserve sample-index, checksum, sequence, STOP-tail, and declared-drop semantics even during overflow or disconnect.
  - Extend build memory inspection for additional static storage and IRQ stack use. Reduce redundant control/USB buffering or use bounded copies if needed; do not silently shrink acquisition retention or suppress resource gates. Record every intentional buffer-budget change for later A/B comparisons.

  - Added read-only EP0 request `0x35`, version 1. Its 168-byte reply reports EP5 accepted, pending, completed and unconfirmed transfers/bytes, queue peaks, short/busy writes, foreground and IRQ cycles, and session generations. GET_STATUS and teardown latch capture, transmit-queue and packet/DMA pressure counters. Host-received samples are measured by the host. The wire offsets and A/B budget deltas are in [[composite-usb-descriptors]].
  - Both pinned builds and all eight artifact hashes verified. Free RAM1/RAM2 was 33,024/4,096 bytes for Serial and 32,864/4,160 for composite. All 200 packet frames were retained. The composite diagnostic IRQ stack estimate was 236 bytes against a 256-byte budget. Physical stack usage and USB throughput await hardware qualification.
  - The complete suite passed 2,755 tests and 17,193 subtests, with 27 skipped. Logs and manifests are under `Working/pressure-Ksl8Ek/` (`checkpoint-serial/`, `checkpoint-composite/`, `suite-checkpoint.log`). Verified commit `cd6bba3` on `origin/experiment/composite-webusb`.

- [x] Write firmware transport and lifecycle tests:
  - Add fake-controller tests for DMA ownership, transfer completion ordering, partial/zero writes, delayed completions, queue exhaustion, RX fragments, packet-multiple tails, and cache/alignment preconditions.
  - Extend portable runtime tests to exercise vendor START/STOP, simultaneous CDC identity/status, denied CDC mutations, duplicate request IDs on different channels, lease expiry, crash/reopen, reset during a partial frame, and stale completion callbacks after reconnect.
  - Assert bounded service work, response priority at frame boundaries, no duplicated/interleaved samples, no frame reuse before DMA release, and exact conservation between accepted logical samples and transmitted/discarded tails.
  - Keep the existing Serial autoflush regression, v3 control/layout/codec tests, and pressure-recovery coverage active.

  - Exercised delayed EP5 completion interrupts across lease expiry and bus reset, reversed descriptor callbacks, cache operations, fragmented reads and packet-multiple writes with the fake controller. Checked that each CDC query visit makes at most one read and one write of up to 64 bytes while vendor acquisition owns the runtime.
  - At both 450 and 600 MHz, the SDK decoded 4,032 ADC pairs and 4,032 GPIO samples before reset. Each source generated 8,064 items and the final summary accounted for the other 4,032 as dropped. The old stream ended with 112 partial frame bytes. A fresh parser decoded the next run from byte zero using the same request IDs.
  - Verified test commit `2131e42` on `origin/experiment/composite-webusb`. The full suite passed 2,757 tests and 17,193 subtests, with 27 skipped. Focused and full logs are in `Working/lifecycle-tests-Ad9dSg/`. These are portable results. Physical USB qualification remains pending.

- [x] Run the new lifecycle tests and build both profiles:
  - Run focused firmware tests plus `firmware/tests/test_usb_transport.py`, relevant runtime/pressure/v3 suites, and Phase 02 descriptor tests; fix failures before proceeding.
  - Build Serial-only and composite artifacts using the isolated pinned toolchain and verify manifest, placement, allocation, and memory/headroom checks. Exercise the composite lifecycle through portable fakes without assuming a rig is available.
  - Generate `doc/results/composite-usb-firmware.md` and compact JSON evidence with source/artifact hashes, resource deltas, test results, supported CDC commands, session timing, and remaining hardware checks. Use YAML metadata and links to `[[composite-usb-experiment]]` and `[[composite-usb-descriptors]]`; label portable tests separately from physical USB evidence.

  - Built both profiles from clean source `2131e42`. All eight artifact hashes, both source fingerprints, linked descriptors, managed allocations and headroom gates verified. Free RAM1/RAM2 was 33,024/4,096 bytes for Serial and 32,864/4,160 for composite. Both retained 200 packet frames.
  - The focused suite passed 452 tests and 43 subtests with two skips. The full suite passed 2,757 tests and 17,194 subtests with 27 skips. At 450 and 600 MHz, the portable reset test accounted for all 8,064 items per source. Physical USB measurements are pending Phase 06.
  - Published [[composite-usb-firmware]] and its JSON evidence in `9a08931`, verified on `origin/experiment/composite-webusb`. The manifests, rollback HEX and logs are retained in `Working/firmware-checkpoint-HNOLpZ/`.

- [x] Commit and push the firmware checkpoint:
  - Stage only validated firmware/core patch, configuration, tests, and compact structured evidence. Commit and push to `origin/experiment/composite-webusb` without force and verify the remote contains the commit.
  - Update the session record with both build manifests and artifact hashes. Preserve the Serial rollback artifact and leave physical throughput claims pending Phase 06.

  - Verified firmware evidence commit `9a0893148ff4d1eedf91fd7716bd396f69dcccd5` on `origin/experiment/composite-webusb`. Rehashed both build manifests, all eight artifacts and both portable test logs against the committed evidence.
  - Updated `Working/composite-webusb-session.json` with the source and evidence commits, manifest paths and artifact hashes for both profiles, and the retained Serial rollback HEX path. Physical throughput qualification remains pending Phase 06.
