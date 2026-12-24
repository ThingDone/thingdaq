---
type: report
title: ThingDAQ 1.4.0 USB fixture isolation at 8 MS/s
created: 2026-12-24
tags: [thingdaq, usb, rig, diagnostics]
related:
  - '[[composite-usb-platforms]]'
  - '[[gpio8-8msps-20261209]]'
---

# USB fixture isolation at 8 MS/s

**The per-job voltage logging pause removed periodic USB traffic from
both hub adapters.** The first release attempt's 60 s GPIO8 RAW final
remains **FAIL**. A transfer completed with `ERROR` during a measured read.
There was no end snapshot or STOP accounting. The kernel disconnect came
414 ms after the board follower paused for rollback. The original record
lacks the endpoint, controller status and timing needed to establish a
physical cause.

## What changed

Both Modbus adapters share the Teensy's upstream USB hub. The fixture
normally reads one voltage register per hub each second. Fixture revision
`7cd540d` lets a job pause those reads from pickup through cleanup. The
[native runner](../guides/composite-usb-platforms.md#shared-rig-recovery-on-port-15)
at `e7aff8f` checks for `vcc_logging` in live job options and binds a JSON
false to the request. Both diagnostics returned `requested: false` and
`enabled: false`. Fixture logs bracketed capture and Serial recovery.

During the longer diagnostic we sampled Linux USB `urbnum` counters at
2 Hz without opening the devices. The same host boot and monotonic clock
linked the counters to the worker's measurement boundaries.

| Observation | Interval | Hub 0 adapter Δ | Hub 2 adapter Δ |
| --- | ---: | ---: | ---: |
| Logging active before admission | 30.0 s | 60 | 60 |
| Logging paused, bracketing measurement | 120.5 s | 0 | 0 |
| Logging active after cleanup | 30.0 s | 60 | 60 |

The Composite counter advanced by 238,787 in the middle interval. These
counts do not measure bytes or bus occupancy. The pause also
leaves a gap in voltage history. Display updates and other clients' health
checks can still cause traffic.

## Independent diagnostics

Both jobs used the normal untraced worker, unchanged short cable, board,
port and Composite image `thingdaq-a988efdd5f700748`. Each used 5 s warmup,
eight 16,384-byte bulk IN transfers and a 65,536-byte reader at 480 Mb/s.

| Measured time | Measured samples | Frames through STOP | Samples through STOP | Logging pause |
| ---: | ---: | ---: | ---: | ---: |
| 60.003632892 s | 480,029,760 | 128,988 | 520,079,616 | 86.378 s |
| 120.004185838 s | 960,035,328 | 248,039 | 1,000,093,248 | 148.656 s |

Neither measurement added a USB timeout or lost a frame. Production,
receipt and decode counts agreed through STOP with zero tail loss.
Both jobs restored the original Serial image `thingdaq-acb3141726af7859`
and verified same-board CDC INFO.

The 60 s worker request matched the failed final. The 120 s request
matched an earlier untraced probe that passed with default logging.
Traced 180 s and 600 s probes had also passed. The host revision changed
between groups. These observations verify the fixture mitigation only.
They establish neither a lower failure rate nor the cause of the earlier
error. Inputs were unstimulated. Pin values and physical cadence remain
unverified. All diagnostics are excluded from qualification.

## Evidence SHA-256

| Private record | Digest |
| --- | --- |
| 60 s raw result | `5ad0a511ae354660e3d6ee3030ee16b1320f54cab7e4b337215c933f5f96675b` |
| 120 s raw result | `831103fefe68d7103b3029e4b4a7b8188843bf8ba2069f4d94b5acca681fcb1c` |
| Passive counter samples | `ec570378a2c86b9c985d05ec509bb2d7f460964f2a25a430d9cfc91ad6b87898` |
