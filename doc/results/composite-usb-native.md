---
type: report
title: Native Python USB transport validation
created: 2026-12-02
tags: [python, libusb, simulation, protocol-v3]
related:
  - '[[composite-usb-native-guide]]'
  - '[[composite-usb-firmware]]'
  - '[[composite-usb-prototype]]'
---

# Native Python USB transport validation

At `7058d98`, the SDK's asynchronous USB transport matched the retained Phase 01 byte-stream capture at `0abcc5d` in all 18 cases. The comparison covered applied settings, GPIO and ADC logical SHA-256 digests, stream counters and waveform samples for each case. Both runs used seed 0. [Compact evidence and artifact hashes](composite-usb-native.json)

| Result per chunk policy | Packet-fragmented | Batched |
| --- | ---: | ---: |
| Healthy captures | 8 | 8 |
| GPIO samples / ADC pairs delivered across healthy captures | 582,912 / 64,768 | 582,912 / 64,768 |
| GPIO samples produced / delivered / declared lost in the one-block queue case | 12,144 / 4,048 / 8,096 | 12,144 / 4,048 / 8,096 |
| USB IN completions across all nine captures | 3,828 | 259 |
| USB IN bytes across all nine captures | 874,136 | 874,136 |

Both intentional-loss cases reported exactly two evicted GPIO blocks. All captures reached STOPPED with zero pending frames, checksum errors or sequence errors. After the planning session and each of the 18 captures, the thread set returned to baseline, the fake backend held no claim, and its callback queue was empty. The probe opened and closed 38 fake device handles.

The event worker used four 16 KiB IN buffers and one 16 KiB OUT buffer. The simulated wire queue held 65,536 bytes. The SDK queue held 64 blocks for healthy runs and one block for the slow consumer. Callback counts include timeout completions and can vary with host scheduling.

## Installed wheel and checks

On Linux with CPython 3.12.3, a clean environment outside the experiment checkout ran the wheel example first with pyserial 3.5 alone, then with the USB extra (libusb1 3.4.0, native libusb 1.0.27). Both runs used the fake backend, passed strict health checks, and stopped after four blocks with zero pending frames. Both diagnostics claimed and released simulated interface 2.

The focused suite passed 801 tests and 215 subtests. Its six optional NumPy cases passed in a second run of all 56 stream-consumer tests with NumPy 2.5.2. Ruff lint and format passed for the 19 changed Python files, mypy passed for all 39 SDK modules, and Twine's strict check passed for the wheel and sdist.

## Reproduction and physical status

Run the seeded probe and installed example from [[composite-usb-native-guide]]. The JSON lists the comparison fields in probe case order. To reproduce the comparison digest, project those fields from each case and hash the UTF-8 bytes of Python's `json.dumps(rows, sort_keys=True, separators=(",", ":"))`.

Windows WinUSB/COM binding and Linux vendor/CDC access remain unverified on hardware. Physical speed, throughput and disconnect recovery remain unmeasured.
