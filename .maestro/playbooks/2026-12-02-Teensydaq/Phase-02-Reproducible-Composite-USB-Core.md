# Phase 02: Reproducible Composite USB Core

Build a reproducible experimental Teensy core with CDC on Interfaces 0/1 and a correctly described vendor bulk function on Interface 2. Add BOS, WebUSB, and interface-scoped Microsoft OS 2.0 discovery while preserving a clean Serial-only build. The deliverable is an identified composite firmware artifact and automated inspection of its actual descriptors; acquisition over the new endpoints is integrated in Phase 03.

## Tasks

- [x] Resume the Phase 01 worktree/session and establish an isolated core build:
  - Read `AGENTS.md`, the Phase 01 experiment configuration/report, `firmware/tools/build_firmware.py`, `firmware/src/teensy_usb.{h,cpp}`, existing build/resource tests, and the installed Teensy 1.62.0 core's `usb_desc.h`, `usb_desc.c`, `usb.c`, and experimental-interface callbacks.
  - The inspected 1.62.0 Serial personality already defines `NUM_INTERFACE=3`, `EXPERIMENTAL_INTERFACE=2`, vendor endpoint descriptors, and an older Microsoft compatible-ID response. Verify those details against the pinned files and adapt the existing function rather than append a duplicate Interface 2 or assume it is active and usable.
  - Add a build helper that copies/stages the pinned core into `Working/`, gives Arduino CLI isolated configuration/cache/build directories, and applies repository-owned patches only there. Do not edit the shared Arduino package installation or download an unpinned latest core.

  - Resumed Phase 01 checkpoint `03690a2`. Verified the installed USB and platform definitions against the SHA-256-pinned 1.62.0 package archive. Serial declares three interfaces, CDC 0/1 and vendor 2. Interface 2 advertises EP1 IN/OUT at 512 bytes HS and 64 bytes FS, with different protocol bytes at each speed. Its MSFT100 string advertises request 0xF8, and the compatible-ID response names WINUSB on interface 2. SET_CONFIGURATION seeds EP1 queue heads, but the core's normal configuration and transfer helpers reject EP1. Adapt this existing interface in the descriptor task.
  - Added `firmware/tools/build_composite_usb.py --working <Working>`. It fingerprints the staged Teensy 4 core and board/platform files before applying repository patches. Arduino CLI builds from private package, tool, config, cache and output paths. The unpatched Serial baseline passed the existing artifact and memory gates with 33,024 bytes free in RAM1 and 4,096 bytes in RAM2. Evidence: `Working/teensy-core-mjb5x8vm/artifacts/build-manifest.json`. Staging, build, identity and USB transport checks passed (29 tests and 15 subtests). Hardware enumeration is unverified.

- [ ] Define the experiment's USB identity and descriptor contract in executable configuration: <!-- MAESTRO:MODEL tier="high" effort="high" reason="Interface grouping and Windows binding interact with existing Teensy descriptors; careful byte-level design prevents losing Serial or binding the entire device to WinUSB." -->
  - Extend `experiments/composite-usb.json` with the chosen VID/PID, descriptor revision, configuration number, interfaces, endpoint directions/addresses, stable device-interface GUID, and distinct vendor request codes. Select a fixed experimental PID higher than and different from current `0x0483`, checking the pinned core and repository for conflicts; do not blindly choose `0x0484`, which may identify another personality. Record it as an internal experiment identity, not a new public VID/PID allocation.
  - Preserve the chip-derived serial number and CDC Interface Association Descriptor covering only 0/1. Make the composite device class/subclass/protocol and interface descriptors consistent with the chosen IAD layout; vendor Interface 2 is class `0xFF`, alternate setting 0, with one bulk IN and one bulk OUT endpoint.
  - Allocate endpoints after checking controller limits, existing endpoint 1 hooks, direction sharing, and CDC endpoint usage. Require 512-byte high-speed bulk packets and valid 64-byte full-speed bulk descriptors, including device qualifier and other-speed configuration consistency.
  - Capture these decisions alongside the implemented configuration in `doc/architecture/composite-usb-descriptors.md`, with YAML metadata, `[[composite-usb-experiment]]`, and primary-source links: [Chrome device guide](https://developer.chrome.com/docs/capabilities/build-for-webusb), [Microsoft OS 2.0 specification](https://learn.microsoft.com/en-us/windows-hardware/drivers/usbcon/microsoft-os-2-0-descriptors-specification), and the exact pinned core source identity. Verify request details against those sources during execution.

- [ ] Implement the opt-in descriptor patch under `firmware/patches/teensy-1.62.0/composite-usb/`:
  - Patch `usb_desc.h` and `usb_desc.c`, plus required core build configuration, behind a distinct experimental build selection. Ensure the compiler actually selects that personality and all descriptor length/count fields are derived consistently.
  - Add a BOS descriptor with WebUSB and Microsoft OS 2.0 platform capabilities and a suitable USB revision so hosts discover BOS. Advertise only implemented capabilities.
  - Add a Microsoft OS 2.0 set header, configuration subset, and function subset with `bFirstInterface=2`; place the `WINUSB` compatible ID and a stable `DeviceInterfaceGUIDs` registry property inside that function subset only. Validate UTF-16LE lengths, MULTI_SZ termination, subset lengths, and total lengths.
  - Reconcile or remove the old experimental Microsoft OS 1.0 response in the new personality so it cannot conflict with OS 2.0 or bind CDC. Keep the unmodified Serial personality's descriptors intact.
  - Add the WebUSB URL descriptor using a documented development landing URL if enabled; keep landing-page discovery separate from the later page's permission/Connect flow.

- [ ] Implement and bound endpoint-zero request handling: <!-- MAESTRO:MODEL tier="high" effort="high" reason="USB setup dispatch, DMA-visible descriptor storage, and truncated transfers cross core boundaries; deep reasoning is needed to prevent enumeration faults and unintended driver binding." -->
  - Patch `usb.c` or its verified extension points to serve BOS through standard GET_DESCRIPTOR, the OS 2.0 set through its advertised vendor request with `wIndex=0x0007`, and the WebUSB URL through its advertised GET_URL request.
  - Validate direction, recipient, request code, index/value, supported descriptor index, and requested length. Bound every copy to both source and staging-buffer capacity; handle truncated requests and necessary control-transfer termination correctly.
  - Preserve CDC class requests, bootloader/reboot behavior, and standard enumeration. Reject unsupported requests consistently; do not let legacy experimental callbacks intercept unrelated requests or send diagnostic bytes into acquisition data.
  - Keep descriptor storage/alignment/cache handling compatible with the i.MX RT USB controller and the pinned core's EP0 staging rules, including descriptor sets larger than the previous configuration buffer.

- [ ] Integrate reproducible composite and Serial build profiles:
  - Extend existing build helpers or add `firmware/tools/build_composite_usb.py` as a thin wrapper reusing their checks. Verify upstream file hashes before patching; accept an already-correct staging tree idempotently and reject mismatched/partially patched inputs with a concrete error.
  - Include upstream core hashes, patch hashes, descriptor configuration, actual compile definitions, compiler version, source identity, output hashes, and memory inspection in the build manifest. Include patched core inputs in build identity and cache invalidation.
  - Update hard-coded VID/PID assertions and identity tests only through explicit build-profile selection. Preserve the default Serial build and its existing memory/resource gates; add separate experimental thresholds where its new static storage differs.
  - Add a descriptor-dump command that extracts/decodes the generated descriptor bytes or linked symbols from this build, emitting machine-readable interface, endpoint, BOS, and OS-subset summaries.

- [ ] Write descriptor and patch regression tests:
  - Test patch application twice, wrong upstream hashes, incomplete patches, isolated core selection, manifest/hash drift, and a clean Serial-only build selection.
  - Parse actual compiled/preprocessed descriptor arrays, not just a hand-written expected fixture. Assert three distinct interfaces, CDC association 0/1, vendor 2, unique endpoint allocation, packet sizes at both speeds, all descriptor lengths, BOS UUIDs, request-code consistency, and WinUSB/GUID scope exclusively on function 2.
  - Exercise EP0 setup handlers with short/zero/oversized `wLength`, bad indices, unsupported requests, and existing CDC requests using the repository's fake-core test patterns. Verify no buffer overrun or unintended response.

- [ ] Run build and descriptor validation, then produce identified artifacts:
  - Run the new focused tests and the existing build-configuration/USB identity tests; fix failures. Build both the unchanged default Serial profile and the experimental composite profile with the pinned toolchain into separate output directories.
  - Execute the descriptor inspector against the resulting composite build and compare its decoded interface/endpoint map to the experiment configuration. Run applicable allocation, alignment, stack/headroom, and manifest checks rather than weakening them to fit the new build.
  - Generate `doc/results/composite-usb-descriptor-build.md` and compact JSON evidence with exact commands, toolchain/source/patch/artifact hashes, descriptor summaries, memory deltas, and explicit `hardware_enumeration=unverified`. Use the structured Markdown conventions and links to `[[composite-usb-descriptors]]` and `[[composite-usb-prototype]]`.

- [ ] Commit and push the completed descriptor/build checkpoint:
  - Inspect the diff, keep generated build/cache/core copies in `Working/` or ignored build directories, and stage only intentional patch, helper, configuration, test, and compact evidence changes.
  - Commit validated work and push to `origin/experiment/composite-webusb` without force; verify the remote checkpoint and update the session record. Do not label successful compilation as real Windows/Linux enumeration or promote this profile to main.
