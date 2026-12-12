---
type: report
title: Composite USB local qualification checkpoint
created: 2026-12-02
tags: [usb, simulation, qualification]
related:
  - '[[composite-usb-platforms]]'
  - '[[composite-usb-firmware]]'
---

# Composite USB local qualification checkpoint

All 128 scheduled simulation windows at collector revision `1f68be5` reached STOP with their sample counts reconciled. Each of the 32 cells ran one 30-second screen and three 60-second repetitions, each after a 5-second excluded warmup. Independent simulated boards ran concurrently. Physical binding, throughput and cadence remain unverified. [Build identities and report hashes](composite-usb-local-validation.json)

| Coverage | Cells | Outcome |
| --- | ---: | --- |
| Native Serial and native vendor | 16 | 64 observed windows |
| WebUSB with display off and on | 16 | 64 observed windows |
| Capacity and read-pause | 8 | 32 observed windows across the two requested speed labels |
| Disconnected, static and high-transition pins | 192 | Unverified. These require a declared physical stimulus. |
| Lease expiry and bus reset | 4 | Unverified. These require a physical worker. |

The largest host queues held one block on Serial and three on native vendor, against a 64-block bound. WebUSB peaked at one block and 432 bytes against four blocks and 65,536 bytes. The maximum increase from beginning to ending RSS was 16 KiB on Serial, 56 KiB on native vendor and 11.9 MiB across the Chromium process set. The latter sums per-process RSS and can include shared pages more than once.

The read-pause regression covers a frame queued between the application's final delivery and STOP. It checks device production against delivered samples, host queue evictions and frames discarded at STOP. The native and browser rate measurements here use synthetic producers.

## Builds and replay

Serial and composite compiled from clean firmware inputs at `1f68be5`. Both retained 200 packet frames (819,200 bytes). All four emitted artifact hashes matched each local build manifest. For campaign admission, the separate frozen Serial/composite HEX and manifest pairs from `2131e42`, plus the 1.2.0 release reference, matched the policy hashes and advertised all eight settings.

The playbook retains the sealed inputs, raw observations, logs and replay script under `Working/phase06-local-gate-1IVPNO/`. Two offline replays of each report produced byte-identical JSON and Markdown. The first 64 browser launches failed before acquisition because Chromium's Unix socket path exceeded the platform limit. Their evidence remains in `browser-launch-failures/`. The successful rerun used the shorter shared Working directory as `TMPDIR` and fresh run IDs.

The final regression run passed 2,343 Python tests and 16,408 subtests, with 23 skips, plus 28 JavaScript unit tests and 10 browser tests. The paced producer initially missed both rate thresholds while the simulations were running. The streaming performance suite passed after collection finished.

From the experiment worktree with the session Python environment active and `WORKING` pointing to the dated playbook's Working directory, replay the checks with the following command. The checkpoint JSON records the SHA-256 of each aggregate.

```sh
PYTHONPATH="$PWD/daq_api/src:$PWD" python "$WORKING/phase06-local-gate-1IVPNO/verify.py"
```
