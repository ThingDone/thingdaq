---
type: report
title: Stream131 USB gpio4
created: 2026-12-21
tags: [usb, stream131, gpio]
related: ['[[protocol-v3]]', '[[gpio8-8msps-20261209]]', '[[gpio8]]', '[[control]]']
---

# Stream131 USB gpio4

**Recommendation — defer.**

## Paired GPIO2 replay

Tested `62f991e002722a4aea7fa39030ad8b1311bdc9f4` with `thingdaq-8209f988e207bb1c`. The direct-input build uses a 600 MHz CPU, GPIO2 PSR DMA, RAW policies and Adler-32. ADC and auxiliary inputs are off. The comparison uses the same seed (1221), source words and exact START-relative positions for both widths.

Each arm passed 12,096 snapshots through portable C++ and the incremental SDK parser. The four lanes matched the upper four bits of every GPIO8 snapshot. Packing loses D6–D9. D10–D13 use GPIO2 bits 0, 2, 1, 3. The D13 LED may load the signal.

Full frames fell from 4,092 to 2,076 bytes including 60 bytes of framing, a 49.27% reduction. Each still occupies one 4,096-byte page. DMA reads a 32-bit word per sample. The 4,048-word raw buffer and the 4,032-snapshot contract rule out a doubled batch.

The first four rate columns use the configured clock. Wire size and occupancy come from serialized frames. Host packing time covers three frames. Decode rates time only the Python payload decoder over 2,048 iterations.

| Width | Target MS/s per pin | Useful Mbit/s | DMA MB/s | Wire MB/s | Page used | Host pack µs | Decode MS/s | Peak traced B |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 8 | 8 | 64 | 32 | 8.1190 | 99.90% | 7.08 | 1014.9 | 4281 |
| 4 | 8 | 32 | 32 | 4.1190 | 50.68% | 32.73 | 314.5 | 10419 |
| 8 | 12 | 96 | 48 | 12.1786 | 99.90% | 5.88 | 1163.9 | 4281 |
| 4 | 12 | 48 | 48 | 6.1786 | 50.68% | 32.01 | 215.7 | 10419 |

Paired evidence SHA-256 `78378c84237aeef1e3b1d6f6e12805ad6b13fbef4ff8a74bb830d61ba46af09a`.

## Delivery and limits

**Physical delivery, cadence, pin order and limiting stage are UNVERIFIED.** The offline host paid an unpacking cost. Target packer cycles, USB service and acquisition headroom require live evidence. An independent stimulus is required to detect swapped pins or missed triggers. Keep GPIO4 experimental.

HEX SHA-256 `0d4074c6905f871526fb766597e898cd67297adaa47bda7b6de3c34b48f7f7c2`. Manifest SHA-256 `f7f56807e6d28b11078202ce9566735d687c283239c5c9f1629de9bc90d9aac9`.

Windows use a 5 s warmup and eight 16 KiB transfers. The 24 MHz PIT admits 8 and 12 MS/s. Higher rates lack an exact supported divider with a proven rearm interval.

All campaign windows used offline counter fixtures. They exercise accounting and cannot establish hardware throughput. No physical result is available for comparison. An authorized board assignment and a rig service are required for the live screen and both repeats.

Each window excludes warmup and STOP. Loss checks span START through drain. Unstimulated inputs leave independent cadence and pin values unverified.

| Attempt | Evidence | Window | Repetition | Fixture | Delivery | Cadence | Pin values | Rankable |
|---|---|---:|---:|---|---|---|---|---|
| GPIO4 · 8 MS/s · attempt-jfzyczgc | simulation | 10 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| GPIO8 · 8 MS/s · attempt-yq2dp4o5 | simulation | 10 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| GPIO8 · 8 MS/s · attempt-5xoua6jw | simulation | 60 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| GPIO4 · 8 MS/s · attempt-bsvsnhjc | simulation | 60 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| GPIO8 · 8 MS/s · attempt-9v2ho2r9 | simulation | 60 s | 2 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| GPIO4 · 8 MS/s · attempt-_yq3c4jd | simulation | 60 s | 2 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| GPIO8 · 8 MS/s · attempt-8a_lts4r | simulation | 600 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| GPIO4 · 8 MS/s · attempt-d3h3b1b0 | simulation | 600 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| GPIO4 · 12 MS/s · attempt-8ecbobwc | simulation | 10 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| GPIO8 · 12 MS/s · attempt-mxpx461g | simulation | 10 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| GPIO4 · 12 MS/s · attempt-14te018s | simulation | 60 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| GPIO8 · 12 MS/s · attempt-p28ynypu | simulation | 60 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| GPIO8 · 12 MS/s · attempt-_57_n3fr | simulation | 60 s | 2 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| GPIO4 · 12 MS/s · attempt-k1c0js43 | simulation | 60 s | 2 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| GPIO8 · 12 MS/s · attempt-_0w6r1dh | simulation | 600 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| GPIO4 · 12 MS/s · attempt-zt92pt18 | simulation | 600 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |

## Evidence

### attempt-jfzyczgc

- Case `02c1620fc3424073b28732d881aa6fafa8ec0b2874f5b11f79703581373596e5`
- Evidence SHA-256 `bddf774c90e3056e168e754e1da6e2814c2b4e45b847c97a3103ccdede136a4e`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 10 --repetition 1`
- no authorized board assignment

### attempt-yq2dp4o5

- Case `d9da6dd2d9e609c625187db97291cfdb8c4dd3eaabbb26ff1acbb2db5f3600ee`
- Evidence SHA-256 `e9bb80266b3a20276b96f199f73ed092375e65c4ea61ed6379c4c8f8b6c11845`
- Native arguments `--transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 10 --repetition 1`
- no authorized board assignment

### attempt-5xoua6jw

- Case `1c40ac5fe60f06b18d93e2a3f9524d78d6c964eee8cea14e65ff6a170dd35af8`
- Evidence SHA-256 `fbaefc135e00bac7ffd97fddad65a4fb27bebc7a5d986186af6345782d7cab18`
- Native arguments `--transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 1`
- no authorized board assignment

### attempt-bsvsnhjc

- Case `db6ca12af3621326f9ac6b6f7cdd1637030c6f6e573c2e79e94cd86a9db7ccd7`
- Evidence SHA-256 `f5824b56eae90cc56dbcfe2c8685de2fb53e70fb0ec704b944a0a7f82bd424df`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 1`
- no authorized board assignment

### attempt-9v2ho2r9

- Case `d1d2ac8cf39fc6ca381a0ca997007cf777899508e26244a966d76a258faceaf9`
- Evidence SHA-256 `fe8c54c89deb233aa037e210255429c6fd88ee7f6baa55b31e1ab08d3bf72ea6`
- Native arguments `--transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 2`
- no authorized board assignment

### attempt-_yq3c4jd

- Case `03bf321e654450135bbb6624ceed176d5d730a8ceaf4a1491f3daa5b4944b360`
- Evidence SHA-256 `33d3f243f4e7e7c54fcd7d4df8333a5b4740ff78e5c7433eb4b74fd295c95323`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 2`
- no authorized board assignment

### attempt-8a_lts4r

- Case `64bceb232c647a887f62fead22becf718280f7921a54971b06200f0664f6feba`
- Evidence SHA-256 `3a0eb062c608832e2a81c1f4707f331aff42aad0fa18579cc891727c067dc076`
- Native arguments `--transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 600 --repetition 1`
- no authorized board assignment

### attempt-d3h3b1b0

- Case `c6be2bc0881af037118a2f955c1f6e84e9ecddce1ea59da6983b6667758fb0a0`
- Evidence SHA-256 `265c9f39bbd9cc26729161abbb28e1277271b2ce19c63b764c26b34f4761fed6`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 600 --repetition 1`
- no authorized board assignment

### attempt-8ecbobwc

- Case `a969f871882e38181b58883c7e5e9cd31315e883fc0f63ac19dbaa0a41b05b87`
- Evidence SHA-256 `01c18948b191810ec06b4b20ffe59cf5f684add900337b5f2adb9e138c3df735`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 10 --repetition 1`
- no authorized board assignment

### attempt-mxpx461g

- Case `64781ef228429a243a04551c29cff592a16f236ff5a6598d565aaf5ef57d29fc`
- Evidence SHA-256 `ea9d0efb60133bb247a7a8c06b39e84367b7e65b7323021726f8e91914ed053b`
- Native arguments `--transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 10 --repetition 1`
- no authorized board assignment

### attempt-14te018s

- Case `979d9faea8f9a665e05b334d9dca3731e867b20a97cfcd50b7cf155e11665451`
- Evidence SHA-256 `09ad6e727b2c0fc82608f752fad664ff1166f3437197bf5527b3e0e2bac4dce5`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 1`
- no authorized board assignment

### attempt-p28ynypu

- Case `862caa964b6b10c943e72cd6ddcaec11a1ef2e4d6ac2d88ff9dbba25e236e633`
- Evidence SHA-256 `ef6a8e47a5fbafc9b28a27c51ec81676c8a3de35486dc4076818e51595c2596f`
- Native arguments `--transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 1`
- no authorized board assignment

### attempt-_57_n3fr

- Case `88a375596b6dfd631724d629ab224ffeacdb669c36989b6b868cdd00052c515f`
- Evidence SHA-256 `711ad2bc0c9d6d82bb7c4ee4c8f0b3758adec2773afcf2f822617d64da368c9b`
- Native arguments `--transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 2`
- no authorized board assignment

### attempt-k1c0js43

- Case `4e19e86a7a4cffc42996f06afe7bd49e1133b47b82057231de155bcb55b9f46f`
- Evidence SHA-256 `f34f0d0ad16802a8b0207ae3b5c372bd3661ade60207811881f14ce35d1ca5e0`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 2`
- no authorized board assignment

### attempt-_0w6r1dh

- Case `a66fe12b193a721a8db586f274fa3d531908c8ac4cef14f06ff92b55bdce9ac2`
- Evidence SHA-256 `c42e6858a107ee3ecc1234be2c3f162f6705f1e62fae41d616a9ef44cbe049b4`
- Native arguments `--transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 600 --repetition 1`
- no authorized board assignment

### attempt-zt92pt18

- Case `8dfb51cacf6a32020326492a60a310fbcf3c1b8af2944b4e501f5ca337c01725`
- Evidence SHA-256 `4df35117064b76a09993cbe89d441a415689441e28765198bc7513ceb5f0b783`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 600 --repetition 1`
- no authorized board assignment

## Reproduction

For GPIO4, build and capture at the tested SHA in a fresh campaign directory. Set `MANIFEST` to the clean build manifest and repeat plan and run with each of the four `CELL` files. Add `--live` for board admission with offline fallback. Omit that flag for offline replay. Use the report commit for rendering and verification. For saved evidence, run only the report command with `--check`.

```bash
python -m firmware.tools.stream131 build --gpio8-index --gpio4-packed
python -m firmware.tools.stream131 gpio4-pairs --output "$WORKING/gpio4-pairs.json"
python -m firmware.tools.stream131 plan --experiment gpio4 --manifest "$MANIFEST" --cell "$CELL"
python -m firmware.tools.stream131 run --experiment gpio4 --manifest "$MANIFEST" --cell "$CELL" --working "$WORKING"
python -m firmware.tools.stream131 report --experiment gpio4 --working "$WORKING"
```

Related work includes [[protocol-v3]], [release-1.3.1](https://github.com/ThingDone/thingdaq/blob/70fa15fb20b4daac4cc34cad915a68d52b507203/doc/results/release-1.3.1.md), [[gpio8-8msps-20261209]], [[gpio8]], [[control]].
