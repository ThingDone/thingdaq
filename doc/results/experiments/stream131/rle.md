---
type: report
title: GPIO8 adaptive RLE over USB
created: 2026-12-21
tags: [usb, stream131, gpio]
related: ['[[protocol-v3]]', '[[gpio8-8msps-20261209]]', '[[gpio8]]', '[[rle-encoder-optimization]]', '[[control]]']
---

# GPIO8 adaptive RLE over USB

**Recommendation — defer.**

## GPIO8 delivery and compression

Keep RAW as the default. RLE_AUTO reduces wire traffic for long runs. Dense signals still pay for selection and need full RAW bandwidth. Require independent stimulation, measured USB service and loss-free soaks before raising a supported clock.

**Physical sustained rates and burst tolerance are UNVERIFIED.** The portable C++ pipeline ran synthetic data at virtual 8 and 12 MS/s. Both clocks produced the same byte counts. Neither clock is a measured throughput result.

Tested revision `e5e3e9138798686be5a234754cfa84749bd173c0`, build `thingdaq-887a769da8926c36`, HEX SHA-256 `60ba5205613664539d8960318624fcfb08d618c8369d4e708b96831e3d497caa`. GPIO8 on D6–D13, 600 MHz CPU, ADC off with RAW policy, auxiliary off, Adler-32. Stock page 6 stays RAW-only.

Each arm sent three 4,032-byte pages and a 37-byte tail. The independent decoder verified Adler-32, sequence, position, canonical runs and every sample. The SDK checked each frame against the same source and exact time base. Page 6 advances by one 8 MHz tick per sample. Page 7 carries a 12 MHz sample index.

Each run costs three bytes. A mean run of three samples ties RAW and falls back. Compression requires a mean above three within a frame. Both formats add 60 bytes per frame. Worst-case full frames require 8.119 and 12.179 MB/s at the two clocks.

| Input | Changes / adjacent pairs | RAW bytes | AUTO bytes | AUTO RLE / RAW frames | Physical MS/s |
|---|---:|---:|---:|---:|---|
| constant | 0.0000% | 12,373 | 252 | 4 / 0 | UNVERIFIED |
| long | 0.0907% | 12,373 | 285 | 4 / 0 | UNVERIFIED |
| run-2 | 50.0000% | 12,373 | 12,373 | 0 / 4 | UNVERIFIED |
| run-3 | 33.3333% | 12,373 | 12,373 | 0 / 4 | UNVERIFIED |
| run-4 | 25.0000% | 12,373 | 9,342 | 4 / 0 | UNVERIFIED |
| run-32 | 3.1240% | 12,373 | 1,380 | 4 / 0 | UNVERIFIED |
| sparse | 0.2143% | 12,373 | 330 | 4 / 0 | UNVERIFIED |
| alternating | 100.0000% | 12,373 | 12,373 | 0 / 4 | UNVERIFIED |
| noise | 99.5549% | 12,373 | 12,373 | 0 / 4 | UNVERIFIED |
| last-edge | 0.0577% | 12,373 | 264 | 4 / 0 | UNVERIFIED |

Long runs span 1,024 samples. Sparse pulses occupy one sample every 997. The last-edge pattern changes on each frame’s final sample. Noise uses seed 1221 plus the frame start index. The JSON retains host timing, CPU load, peak queue depth and hashes. Host timings include no target cycle estimates. [[rle-encoder-optimization]] measured GPIO16 separately.

## Simulated USB bursts at 12 MS/s

The portable queue drained continuously at an assumed 10 MB/s. Each point repeated three alternating-byte bursts on a constant background. The acquisition clock stayed at 12 MS/s through recovery. Durations below describe only the dense input. Each transfer kept its front page until the last byte.

| Recovery ms | Longest loss-free burst ms | First loss ms | Third-cycle pages before / dense end / after | Drain ms |
|---:|---:|---:|---:|---:|
| 5.376 | 86.016 | 172.032 | 82 / 113 / 115 | — |
| 43.008 | 172.032 | 344.064 | 0 / 93 / 0 | 38.640 |
| 172.032 | 172.032 | 344.064 | 0 / 93 / 0 | 38.640 |

Queue and drain values refer to the longest passing point. A dash means the backlog persisted through recovery. Three clean cycles with a growing queue cannot establish sustained delivery. Drain is sampled every 336 µs.

The byte-only projection from an empty queue is 371.902 ms. It divides 810,216 wire bytes (200 pages less one scratch and one in flight) by the assumed 2.179 MB/s deficit. Loss occurred sooner. Even a 63-byte background frame needs a page while waiting behind RAW data, and a short recovery carries backlog into the next cycle. The physical bound is unknown.

The overflow sweep was isolated from graded windows. A fresh virtual 12 MS/s RAW run passed afterward. The [[gpio8]] control supplies the clock constraints.

Offline matrix SHA-256 `dc471d7489077cc06969c37db4ccf0cb62910ce1ad7e08c545adb11d2ef10225`.

## Native USB windows

No authorized board assignment was available. Counter fixtures exercised 5 s warmups, 10 s screens, two 60 s repeats and 600 s soak windows. No physical window ran.

Each window excludes warmup and STOP. Loss checks span START through drain. Unstimulated inputs leave independent cadence and pin values unverified.

| Attempt | Evidence | Window | Repetition | Fixture | Delivery | Cadence | Pin values | Rankable |
|---|---|---:|---:|---|---|---|---|---|
| 8 MS/s · RLE_AUTO · attempt-8gvo173k | simulation | 10 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 8 MS/s · RAW · attempt-pky654yz | simulation | 10 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 8 MS/s · RLE_AUTO · attempt-5bqp043v | simulation | 60 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 8 MS/s · RAW · attempt-fanit791 | simulation | 60 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 8 MS/s · RAW · attempt-8t_4nr8z | simulation | 60 s | 2 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 8 MS/s · RLE_AUTO · attempt-soqj1dxn | simulation | 60 s | 2 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 8 MS/s · RAW · attempt-24bmelkj | simulation | 600 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 8 MS/s · RLE_AUTO · attempt-kyjq2kxv | simulation | 600 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 12 MS/s · RLE_AUTO · attempt-p9m6kjmd | simulation | 10 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 12 MS/s · RAW · attempt-t83_rd_c | simulation | 10 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 12 MS/s · RLE_AUTO · attempt-dov7ymkc | simulation | 60 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 12 MS/s · RAW · attempt-qn9tx6p5 | simulation | 60 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 12 MS/s · RAW · attempt-0x9n07zc | simulation | 60 s | 2 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 12 MS/s · RLE_AUTO · attempt-gnb1n7lh | simulation | 60 s | 2 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 12 MS/s · RAW · attempt-_cq6qz8s | simulation | 600 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 12 MS/s · RLE_AUTO · attempt-utzx6vhb | simulation | 600 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |

## Evidence

### attempt-8gvo173k

- Case `15fa799318b7eefad35ab56878a9fad1937534e9ad10cf84e0871d1f1bfbc59d`
- Evidence SHA-256 `1577b78ed8766a4e9768fa1a0b8b4b6bd6b8c600e3acf39ad8af17700252c522`
- Native arguments `--transport usb --source hardware --streams gpio --width 8 --codecs compressed --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 10 --repetition 1`
- no authorized board assignment

### attempt-pky654yz

- Case `80819d834a5b25a49e2dabe2735123331ac72556b9642c2f89e5233783d7857f`
- Evidence SHA-256 `21d41a37d492c8a90c98ce18a76898ba2d0743f0d746537ed20d31d9c5130d9a`
- Native arguments `--transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 10 --repetition 1`
- no authorized board assignment

### attempt-5bqp043v

- Case `98dcd396fc5ebc752f06aa5b0598c177e7d86934e11c06ac53a0f4da66632b81`
- Evidence SHA-256 `d2311c9648a400bac3c3ef0b5d31a1c57092daac48320205e0f3b4fdce09f84a`
- Native arguments `--transport usb --source hardware --streams gpio --width 8 --codecs compressed --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 1`
- no authorized board assignment

### attempt-fanit791

- Case `8f1eb9395d471236c3d697b8b56dc42d1b02bd93673e14ca7a1e686425612e78`
- Evidence SHA-256 `6c5c0aae51e11507ce3bcadea2621ecba3728e8557059692447955ea8d5bf77b`
- Native arguments `--transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 1`
- no authorized board assignment

### attempt-8t_4nr8z

- Case `06245b99ccf68712e985fd374e052fadec06310198d60c6ca29c33abb0810348`
- Evidence SHA-256 `6631358168732455d59f314a385c98c1c546606df4fcbcf6dfdc46720d53bcf2`
- Native arguments `--transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 2`
- no authorized board assignment

### attempt-soqj1dxn

- Case `7c1ca970dcdedd31ef1b1abdbf1ec38783e681d294aa604bf88b0185ff0be891`
- Evidence SHA-256 `a29047e243edd4e87d35ac47e9f37713e213eb81acfd5da0c7e1cf3aeee468c2`
- Native arguments `--transport usb --source hardware --streams gpio --width 8 --codecs compressed --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 2`
- no authorized board assignment

### attempt-24bmelkj

- Case `d23536e63254fc45e239f335a6a9889b76d967a100000be36c0a35545bbfd05e`
- Evidence SHA-256 `ab42cec2952ddc0216bfd1d0b756884b280fb7ccae1f67196f9e62ec27f7d96b`
- Native arguments `--transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 600 --repetition 1`
- no authorized board assignment

### attempt-kyjq2kxv

- Case `debeecc5475bb7ec53f6ba4d70bb62511105e8ce23e9135cc9b62c8bd4731b0d`
- Evidence SHA-256 `e075a9094c8be867a583bfef11ec499fd378341dbe0bb9f75845f42fa13de6b9`
- Native arguments `--transport usb --source hardware --streams gpio --width 8 --codecs compressed --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 600 --repetition 1`
- no authorized board assignment

### attempt-p9m6kjmd

- Case `7987dc5baea48b0096ab49cb119040b197882d0300cf6b6c6a70bdba205d5fad`
- Evidence SHA-256 `6629007f53dd84796240f24c14399d1cea54eb004d9bfc90c5daa8321fe29798`
- Native arguments `--transport usb --source hardware --streams gpio --width 8 --codecs compressed --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 10 --repetition 1`
- no authorized board assignment

### attempt-t83_rd_c

- Case `e00fb30ecb051998338a0a168e5e6c21c2b7b218d493ddc5d182f37f4deac4f5`
- Evidence SHA-256 `84a15b4281d1ffaf959d3daa033dab527527065ad570e9042ea3f93f541d4108`
- Native arguments `--transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 10 --repetition 1`
- no authorized board assignment

### attempt-dov7ymkc

- Case `36163a031edd34b24dc9653d2a89530cc5e41f9a2252ae1b593a652beabc34dc`
- Evidence SHA-256 `e8253e4af69a0d20341378613305ad39dd178600b3297ab713267291414274c7`
- Native arguments `--transport usb --source hardware --streams gpio --width 8 --codecs compressed --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 1`
- no authorized board assignment

### attempt-qn9tx6p5

- Case `649af2e488207402d3ea9f4fe46a5034966831da776e5dbe0d2dc8ee80874e8f`
- Evidence SHA-256 `c6019907d0b30d1b9fe9a0b2cd2057c1b45aaf210a754a3fed57943f29cc0228`
- Native arguments `--transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 1`
- no authorized board assignment

### attempt-0x9n07zc

- Case `35c6ce0007adc3823c8d9deade379bbacf11faeaa6924039c75acd071271e9db`
- Evidence SHA-256 `739d6b84bde9d95f34336f3d256acf10128c751e23cd5eebe2fcae6114930415`
- Native arguments `--transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 2`
- no authorized board assignment

### attempt-gnb1n7lh

- Case `17c0841bce4f37777c9c2dbaf937e1bd0c538cbaddf2d256d8a118f4f8a7af65`
- Evidence SHA-256 `8937ca6d8c82a04bdcd8d974a161d3262ff0ed06e0a5f9f235610e5bd57c4c27`
- Native arguments `--transport usb --source hardware --streams gpio --width 8 --codecs compressed --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 2`
- no authorized board assignment

### attempt-_cq6qz8s

- Case `3c6e07af931d3e6a68683a175267c5fbfce21a61aa5303251ca64a3497f284c8`
- Evidence SHA-256 `41e9722f5682e3290049e319324ce52bafcc6ddb651492873bcc2c347b59ac3b`
- Native arguments `--transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 600 --repetition 1`
- no authorized board assignment

### attempt-utzx6vhb

- Case `bbb74bde224d415f846bb8fc5837d33f56ec5e29faf0237abeb200a6893aa169`
- Evidence SHA-256 `918a05519a7e5e212dd83166855ad69abdf625e8d1127ac98ed0af5a2a6dd514`
- Native arguments `--transport usb --source hardware --streams gpio --width 8 --codecs compressed --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 600 --repetition 1`
- no authorized board assignment

## Reproduction

Use the tested revision for acquisition in a fresh `WORKING` directory. Set `MANIFEST` to the clean build manifest and repeat plan and run for the four distinct `case.cell` objects in the JSON, each saved as `CELL`. The recorded run requested `--live` and fell back to fixtures. Use this report revision to render and verify with `report --check` against the original evidence. Host timings vary on rerun.

```bash
python -m firmware.tools.stream131 build --gpio8-index --gpio8-rle
python -m firmware.tools.stream131 rle-matrix --output "$WORKING/rle-matrix.json"
python -m firmware.tools.stream131 plan --experiment rle --manifest "$MANIFEST" --cell "$CELL"
python -m firmware.tools.stream131 run --experiment rle --manifest "$MANIFEST" --cell "$CELL" --working "$WORKING"
python -m firmware.tools.stream131 report --experiment rle --working "$WORKING"
```

Related work includes [[protocol-v3]], [release-1.3.1](https://github.com/ThingDone/thingdaq/blob/70fa15fb20b4daac4cc34cad915a68d52b507203/doc/results/release-1.3.1.md), [[gpio8-8msps-20261209]], [[gpio8]], [[rle-encoder-optimization]], [[control]].
