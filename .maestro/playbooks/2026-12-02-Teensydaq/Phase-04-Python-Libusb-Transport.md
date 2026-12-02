# Phase 04: Python Libusb Transport

Extend the existing Python SDK with an optional libusb transport that discovers and claims only the composite vendor function, runs normal v3 acquisition, and preserves Serial access. Use bounded asynchronous USB transfers behind the existing synchronous byte-transport API so the experiment can vary batching without changing decoders. Mock-backed tests and an installed-package demo make this phase runnable without a physical USB device.

## Tasks

- [x] Resume the experimental worktree and add an optional USB backend seam:
  - Read applicable instructions and search `transport.py`, `reader.py`, `client.py`, `discovery.py`, `identity.py`, `session_v3.py`, CLI commands, package configuration tests, and installed-package tests for extension points.
  - Use the maintained Python `libusb1` binding (`usb1` import) as the initial backend, after checking its primary documentation and supported Python/platform versions. Add it to a `usb` optional extra with a tested version range; keep ordinary Serial/simulator installation usable without it.
  - Implement lazy loading and an injectable backend interface in an appropriate SDK module such as `usb_transport.py`. Explain missing binding versus missing native libusb versus permission/claim failures through distinct actionable errors; never install system drivers from an SDK import.
  - Reuse the experiment's descriptor/session contract as a single source for generated host constants or validated metadata. Ensure an installed wheel can discover the device without reading repository-only paths.

  - Pushed `97b7be4` to the experiment branch. Tested the optional extra with libusb1 3.4.0 on CPython 3.12 and native libusb 1.0.27 on Linux. Backend, package configuration, wheel/sdist tests passed (20 tests and 141 subtests), as did Ruff and mypy. The wheel imports the validated descriptor/session constants without loading USB. Upstream documents CPython 3.6+ and Linux, Windows, macOS and BSD support. [Binding documentation](https://pypi.org/project/libusb1/)

- [x] Implement explicit vendor-device discovery and safe interface claiming:
  - Discover only configured VID/PID candidates, inspect the actual configuration and Interface 2 class/alternate-setting/endpoints, and validate IN/OUT bulk directions and negotiated packet sizes. Select by chip-derived serial or an unambiguous stable locator; report multiple matches rather than selecting an arbitrary device.
  - Inspect the active configuration first. Do not reset or reselect an already-active configuration, detach CDC drivers, or claim Interfaces 0/1; only claim Interface 2 and release resources acquired by this instance. Follow the [libusb configuration caveats](https://libusb.sourceforge.io/api-1.0/libusb_caveats.html).
  - Keep CDC identity/status discoverable alongside the vendor function and pair them by hardware serial. Do not confuse USB interface number, endpoint address, Windows device-interface GUID, or Serial port name.
  - Verify the Phase 03 session-control version and open a new vendor session before sending bulk protocol traffic. Surface busy/session conflicts as explicit errors.

  - Pushed and verified `4c744d8` on `origin/experiment/composite-webusb`. Discovery validates the active configuration, vendor alternate setting, endpoint directions and FS/HS packet sizes. Only interface 2 is claimed, then the configuration is rechecked and a fresh generation is opened. CDC ports are paired by serial; one-shot CDC status clients use `close(stop=False)`.
  - Offline regression run passed 2,788 tests and 17,204 subtests (27 skipped). The final focused run passed 69 tests, including CDC status during a vendor session, ambiguous opens, stale generations, failed claims, and cleanup. Ruff, SDK mypy, and plain/USB-extra isolated wheel installs passed. Physical USB behavior is unverified.

- [x] Implement a bounded asynchronous transfer engine behind `ByteTransport`: <!-- MAESTRO:MODEL tier="high" effort="high" reason="Callbacks, cancellation, buffer lifetime, and synchronous callers share USB state; careful concurrency reasoning is required to prevent silent loss, deadlock, or use-after-free." -->
  - Use a fixed transfer pool and one clearly owned event-processing loop, initially defaulting to four 16 KiB IN transfers with configurable bounded alternatives for later measurement. Account for every buffer, including completed transfers waiting for the reader.
  - Implement `read` and optional `readinto` with ordered, lossless handling of arbitrary chunk boundaries; implement partial `write`, bounded `flush`, and idempotent `close` according to the existing transport contract. Never assume one USB completion is one v3 frame.
  - Correctly handle actual lengths on short transfers, packet-aligned tails, timeout completions that include bytes, endpoint stalls, unplug, and cancellation. Preserve byte order even when callback scheduling changes; if byte conservation is uncertain, fail the stream visibly rather than continue with hidden loss.
  - Do not reuse/free submitted buffers until their completion/cancellation is observed. Stop resubmission before close, drain cancellation callbacks, release the interface once, and bound joins without leaving a worker using freed resources.

  - Pushed and verified `756932c` on `origin/experiment/composite-webusb`. The default pool holds four 16 KiB IN buffers and one 16 KiB OUT buffer. Completed IN slots stay in submission order until consumed. The event worker owns cancellation and releases the session after the final callback, including when a close deadline expires.
  - Offline suite passed 2,811 tests and 17,206 subtests (27 skipped). Final focused run passed 128 tests (6 skipped), including short and timeout completions, stalled submissions, delayed cancellation, unplug, and uncertain OUT counts. SDK Ruff and mypy passed. Repository-wide Ruff reported pre-existing findings in unchanged files. Physical USB behavior is unverified.

- [x] Integrate vendor sessions and transport selection into the SDK and CLI:
  - Add explicit transport selection to existing open/discovery/CLI surfaces while preserving current Serial defaults and custom `ByteTransport` support. Selecting USB must never silently fall back to Serial acquisition.
  - Reuse v3 negotiation, model validation, codecs, stream consumers, STOP/tail checks, and strict health behavior. On composite CDC, allow identity/read-only status and expose a clear unsupported-acquisition result.
  - Maintain the configured keepalive independently of sample consumption, close the session on normal exit, and reject stale generation responses. On disconnect/lease loss, terminate the run with explicit status; require a fresh configured run after reconnect instead of stitching streams together.
  - Expose measured USB transfer statistics and firmware diagnostic snapshots separately from logical sample counts, with enough configuration metadata to compare host queue depth and transfer size later.

  - Pushed and verified `fd72fb3` on `origin/experiment/composite-webusb`. SDK discovery, open, and CLI capture support explicit USB selection. Each new vendor generation requires CONFIGURE before START. Composite CDC supports read-only queries during an active vendor run. The USB worker renews the lease with a full receive pool and terminates the stream on stale generation or disconnect. Capture reports host transfer statistics and firmware EP0 diagnostics separately.
  - The full offline suite passed 2,821 tests and 17,206 subtests (27 skipped). The final focused run passed 209 tests and 68 subtests, including a strict mock-backed CLI capture through STOP. Changed-file Ruff and SDK mypy passed. Physical USB behavior is unverified.

- [x] Extend the offline probe and add installed-SDK usage:
  - Add a fake-libusb backend using the Phase 01 simulator so `composite_usb_probe.py` can exercise the actual SDK USB transport/session path offline. Keep it explicitly selected and labeled `evidence_kind=simulation`.
  - Add a concise SDK example for device selection, INFO, configuration, bounded acquisition, health checks, STOP/drain, and close over USB; include a fake-backed invocation that requires no hardware and a separate physical invocation.
  - Implement a diagnostic CLI result that reports descriptor compatibility, backend availability, claimed interface, negotiated USB speed when known, and session state without starting acquisition. Include reproducible commands and platform prerequisites in `doc/guides/composite-usb-native-guide.md` as part of this integration, using YAML metadata and links to `[[composite-usb-experiment]]` and `[[composite-usb-descriptors]]`.

  - Pushed and verified `ea05834` on `origin/experiment/composite-webusb`. The explicit fake-libusb probe matched Phase 01 hashes and loss counters in all 18 cases. The plain installed wheel ran the four-block USB example and EP0-only diagnostic outside the checkout without the optional binding. See [[composite-usb-native-guide]] for offline and physical commands.
  - Full offline suite passed 2,826 tests and 17,214 subtests (27 skipped). Changed-file Ruff and SDK mypy passed. Physical USB remains unverified.

- [x] Write native transport, API, and packaging tests:
  - Cover missing optional dependencies, unavailable libusb, access denied, busy interfaces, ambiguous discovery, incorrect descriptors, stale sessions, partial reads/writes, short completions, timeouts with transferred bytes, bounded receive overflow, and unexpected disconnect.
  - Exercise concurrent read/write/keepalive/close, delayed callbacks after cancellation, repeated open/close, full-speed descriptors, and simultaneous CDC status. Assert neither CDC interface is claimed/detached and an active configuration is not needlessly reset.
  - Run the existing v3 stream consumer behavior against the fake USB path, including RAW/RLE/PACK12 decoding, logical conservation, STOP tails, and compatibility with ordinary Serial/simulator imports.
  - Add installed-wheel tests for the optional extra, public API and CLI selection, package contents, and independence from repository-relative configuration files. Keep platform driver claims outside mocked test results.

  - Pushed and verified `7058d98` on `origin/experiment/composite-webusb`. Shared v3 consumer tests cover RAW/RLE/PACK12 accounting and fragmented STOP tails through fake libusb. A blocked KEEPALIVE test verifies concurrent reads and writes wake on close and callbacks drain before release. Clean wheel installs exercise plain and USB-extra dependencies, CLI selection and two successive acquisition sessions with worker and claim cleanup.
  - Full offline regression passed 2,836 tests and 17,214 subtests (27 skipped). Changed-file Ruff lint and format checks passed. Windows and Linux physical driver behavior remains unverified.

- [x] Run focused checks and the installed-package prototype:
  - Run the new USB tests, affected discovery/CLI/public API tests, transport-reader and v3 streaming regressions, and applicable package/type/lint gates. Build the wheel and run its fake-backed USB example from an isolated environment outside the source tree.
  - Run the Phase 01 probe through the real transport implementation backed by fake libusb, verify identical decoded samples and correct intentional-loss detection, and confirm all workers/handles terminate after STOP/close.
  - Generate `doc/results/composite-usb-native.md` and compact JSON with tested dependency versions, source hashes, installed-package results, callback/queue configuration, and explicit Windows/Linux physical-validation status. Include YAML metadata and links to `[[composite-usb-native-guide]]` and `[[composite-usb-firmware]]`.

  - Pushed and verified `191bc44` on `origin/experiment/composite-webusb`. All 18 fake-libusb captures matched the retained Phase 01 sample hashes and counters. Both intentional-loss cases declared 8,096 lost GPIO samples. The planning session and captures closed all 38 fake handles and left no worker, claim or callback outstanding.
  - The isolated wheel example reached STOPPED with four blocks and zero pending frames with and without the USB extra. Focused checks passed 801 tests and 215 subtests. All six NumPy skips passed in the 56-test stream-consumer rerun. Ruff, mypy and Twine passed. See [[composite-usb-native]] and its compact JSON. Physical Windows and Linux USB remain unverified.

- [x] Commit and push the native-client checkpoint:
  - Inspect and stage only completed SDK, example, probe, configuration, test, and compact evidence changes; keep wheels, environments, and raw output in ignored build/scratch locations.
  - Commit after checks pass, push to `origin/experiment/composite-webusb` without force, verify the remote checkpoint, and update the session record. Do not publish a package release or claim physical compatibility from fake-backed tests.

  - Verified native evidence commit `191bc44467a7c9cf3852da5c6b3d44563640afdb` on `origin/experiment/composite-webusb`. Rechecked the wheel, sdist and capture hashes and matched all 18 decoded cases against the retained Phase 01 capture.
  - Reran the installed wheel with fake libusb. Four blocks reached STOPPED with zero pending frames. The session record in `Working/composite-webusb-session.json` identifies the checkpoint and compact evidence. Windows and Linux hardware validation is pending.
