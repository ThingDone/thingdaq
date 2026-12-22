---
type: report
title: Stream131 USB control
created: 2026-12-21
tags: [usb, stream131, gpio]
related: ['[[protocol-v3]]', '[[gpio8-8msps-20261209]]']
---

# Stream131 USB control

**Recommendation — defer.**

The control requests 8 MS/s GPIO8 RAW with a 5 s warmup and eight 16 KiB USB transfers. The frozen Composite image is `thingdaq-786d3f00aba010c3`.

- Tooling revision `c50731f6c8378a04e3018b18d33b7e77ebf0d5c5`
- Firmware revision `fddfd6ad15d01d004cd3942965784223f531aa91`
- HEX SHA-256 `c1a832ebb988abad187f063a0b0b110c9e10db9cad54b0ff596d88e034a56d7a`

The v1.3.1 release delivered 480,037,824 GPIO snapshots in 60.0044 s. This historical window is excluded from the campaign.

Only offline counter fixtures ran. They exercise accounting and cannot establish hardware throughput. No physical result is available for comparison. An authorized board assignment and a rig service are required for the live screen and both repeats.

Each window excludes warmup and STOP. Loss checks span START through drain. Unstimulated inputs leave independent cadence and pin values unverified.

| Attempt | Evidence | Window | Repetition | Fixture | Delivery | Cadence | Pin values | Rankable |
|---|---|---:|---:|---|---|---|---|---|
| attempt-j1f27__7 | simulation | 10 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| attempt-hr2iamkq | simulation | 60 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| attempt-8x9dj404 | simulation | 60 s | 2 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |

## Evidence

### attempt-j1f27__7

- Case `997522e39eafe523a0bbb8f857ace574e221e974c98b7fff38984b599f1f0f03`
- Evidence SHA-256 `df922d6465b87b1697b00b0ca0fc6b5a981f54ea3bc7f6a9e3841f5dc36ab200`
- Native arguments `--transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 10 --repetition 1`
- no authorized board assignment

### attempt-hr2iamkq

- Case `1166239b3211f38bf2e4680f9b30616b190dd281a3e5f239fea0d121e973593c`
- Evidence SHA-256 `4fcde7f2ccf7de6dfe639981802cf4d87da4951cd6789403d0968b63d3fb8e2f`
- Native arguments `--transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 1`
- no authorized board assignment

### attempt-8x9dj404

- Case `c36bfe7c653946e9c61c18d081a2333347ac760e6e52e066077010268813cf79`
- Evidence SHA-256 `aca059c1c249a166d39d54b46f25321f0a9fcd8d14830c7972b2cf58ea94b017`
- Native arguments `--transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 2`
- no authorized board assignment

## Reproduction

Use the recorded tooling revision and set `WORKING` to the campaign directory. Run `report --check` with the same arguments to verify the saved pair. A new run adds attempts.

```bash
python -m firmware.tools.stream131 plan --experiment control
python -m firmware.tools.stream131 run --experiment control --working "$WORKING"
python -m firmware.tools.stream131 report --experiment control --working "$WORKING"
```

Related work includes [[protocol-v3]], [release-1.3.1](https://github.com/ThingDone/thingdaq/blob/70fa15fb20b4daac4cc34cad915a68d52b507203/doc/results/release-1.3.1.md), [[gpio8-8msps-20261209]].
