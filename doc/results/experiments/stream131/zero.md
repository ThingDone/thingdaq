---
type: report
title: GPIO8 RAW with Adler-32 and a zero trailer
created: 2026-12-21
tags: [usb, stream131, gpio]
related: ['[[protocol-v3]]', '[[gpio8-8msps-20261209]]', '[[gpio8]]', '[[control]]']
---

# GPIO8 RAW with Adler-32 and a zero trailer

**Recommendation — defer.**

Keep Adler-32 enabled. Removing the scan saves no wire bytes and permits silent corruption. A throughput benefit would need independent hardware evidence and a separate way to check payloads.

## Wire cost and integrity

Both builds use the same source revision, 600 MHz CPU clock, PIT timing, DMA layout and frame-tail Composite USB. Each RAW frame carries 4,032 samples in 4,092 bytes including the same four trailer bytes. A 37-sample tail occupies 97 bytes in either mode. The target discards unfinished capture batches at STOP.

At wire offset 73, toggling bit 0 changed sample 17 from `0x57` to `0x56`. Adler rejected the frame. Zero mode accepted the altered byte with the original sequence and item count. An independent byte comparison exposed the mismatch. Both modes detected a missing frame and truncation.

The portable C++ probe counted one checksum dispatch on ordinary data and zero on marked data, including reused buffers. Dispatch counts do not measure CPU savings. USB cycle counters cover transport work only.

## Paired windows

A selects Adler-32 and B requests marked zero trailers. The plan uses a 480 Mb/s link, eight 16 KiB transfers, 64 KiB host reads and 5 s warmup. Each rate uses AB for the screen, BA then AB for the repeats and BA for the soak. The next higher PIT setting lacks a proven rearm interval.

| MS/s | Trailer B/s per arm | Eligible 60 s pairs | Host CPU Δ (pp) | Delivery Δ (samples/s) | Wire Δ (MB/s) |
|---:|---:|---:|---:|---:|---:|
| 8 | 7,936.5 | 0 | — | — | — |
| 12 | 11,904.8 | 0 | — | — | — |

All eight planned pairs matched. Ranges show the minimum and maximum paired differences (zero minus Adler). A dash means the two repeats lack eligible measurements.

**Physical delivery and byte fidelity remain UNVERIFIED.** No measured CPU margin, sustained rate change or repeat variability is available. Simulated counter values in the JSON exercise grading only.

## Build identities

- adler32 `thingdaq-74a45a973dcaeb7a` at `adbbcd01791dc2e42604a747fff2e57e2f65319b`
  - HEX SHA-256 `021b961f171d1868e69b741fdd448874f7eed17530e83327b0648a2a3b913b53`
  - Manifest SHA-256 `f5cf2cef18d95fa51823eea584f1bda6f92f62f672e1685d10e5d9c8966c7a38`
- zero `thingdaq-8bf363eed2f5802d` at `adbbcd01791dc2e42604a747fff2e57e2f65319b`
  - HEX SHA-256 `1c9ceba24913716190c51a6d30ccd1ed68995acedd4d5eddea81a6f2d247e9d0`
  - Manifest SHA-256 `c8bda5a74735a68a17a5f0e268df1fea09f241486c856378af19beca666e9ca5`

Set `ADLER` and `ZERO` to the respective build manifests. The paired command uses fixtures when rig admission is unavailable.

The scheduled windows used offline counter fixtures. A live comparison requires a rig service and an authorized board assignment.

Each window excludes warmup and STOP. Loss checks span START through drain. Unstimulated inputs leave independent cadence and pin values unverified.

| Attempt | Evidence | Window | Repetition | Fixture | Delivery | Cadence | Pin values | Rankable |
|---|---|---:|---:|---|---|---|---|---|
| 8 MS/s · adler32 · attempt-bl3mduho | simulation | 10 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 8 MS/s · zero · attempt-k_pwk1tv | simulation | 10 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 8 MS/s · zero · attempt-y21pheg_ | simulation | 60 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 8 MS/s · adler32 · attempt-9ftomsku | simulation | 60 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 8 MS/s · adler32 · attempt-iipfqz5i | simulation | 60 s | 2 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 8 MS/s · zero · attempt-biaehlp0 | simulation | 60 s | 2 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 8 MS/s · zero · attempt-nvv4m3nq | simulation | 600 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 8 MS/s · adler32 · attempt-1uvptl22 | simulation | 600 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 12 MS/s · adler32 · attempt-zemxh8r7 | simulation | 10 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 12 MS/s · zero · attempt-0ov73ox4 | simulation | 10 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 12 MS/s · zero · attempt-fq91z_f5 | simulation | 60 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 12 MS/s · adler32 · attempt-4oji30wk | simulation | 60 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 12 MS/s · adler32 · attempt-bwo4j_o0 | simulation | 60 s | 2 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 12 MS/s · zero · attempt-3yjeun8d | simulation | 60 s | 2 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 12 MS/s · zero · attempt-eqltq4jy | simulation | 600 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| 12 MS/s · adler32 · attempt-_h3a_01h | simulation | 600 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |

## Evidence

### attempt-bl3mduho

- Case `5f578c2dfc39073e8223769340dc11eed8540e541207ffc71c1617c9c0956bbd`
- Evidence SHA-256 `a7b25ea489e86f342d721c7b5c5603d9540208200ef4fed02665361e56a12ca4`
- Native arguments `--checksum-mode adler32 --transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 10 --repetition 1`
- no authorized board assignment

### attempt-k_pwk1tv

- Case `b26839d8535173d33a1596590f594ef46fd2425b129dd84a49683fde4faefe66`
- Evidence SHA-256 `0da3e1e64462eec18ca8696325a21340a292c5e82f868c96b9ef86b18cefe515`
- Native arguments `--checksum-mode zero --transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 10 --repetition 1`
- no authorized board assignment

### attempt-y21pheg_

- Case `b3a1868d297d6c43a4b8c0a24dd098f45c55c97a6687eea350d14c94cb2b08bf`
- Evidence SHA-256 `8893716bdd2b654600f0394e00591cb38e241d1438bb1d443d44f2cf6a1b14f8`
- Native arguments `--checksum-mode zero --transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 1`
- no authorized board assignment

### attempt-9ftomsku

- Case `06b8d43abb196ca3f10eb3a92969d54a4d996cf8b78e671d7efc5f721e1616eb`
- Evidence SHA-256 `4e3688b504afa0e7b42ccc8b6b6465baedf762a227408a8b3fcf2f463545dafd`
- Native arguments `--checksum-mode adler32 --transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 1`
- no authorized board assignment

### attempt-iipfqz5i

- Case `a10c8e83f6b984eea0b4bb26b799c8eb9fd956b38ec56ca84045d50fa09ddd64`
- Evidence SHA-256 `01665c16cdcceb3fa7182430dfc37b55e872dd2a9ea523bae19b7cf6a2f10cff`
- Native arguments `--checksum-mode adler32 --transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 2`
- no authorized board assignment

### attempt-biaehlp0

- Case `d87ac846bf6f529f8070f5c520c1b2bebb82dbeefb15697182785ca57b0a9862`
- Evidence SHA-256 `a09471ee58b3015f56da762fad71add953926d4994d723538d03c5ddf29e2af4`
- Native arguments `--checksum-mode zero --transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 2`
- no authorized board assignment

### attempt-nvv4m3nq

- Case `0c64dd769f941a9772cf8df23fd98b92e2e2dcec60327db5caac8618a683e7a9`
- Evidence SHA-256 `1e72611a81fd5b2b5457206decf6549158d830ad257ba03cb8da7ce83ccccce0`
- Native arguments `--checksum-mode zero --transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 600 --repetition 1`
- no authorized board assignment

### attempt-1uvptl22

- Case `16ce99a7ef6786ce2028095977bb904ecc794fea339adacc05f6c0da7159b401`
- Evidence SHA-256 `8fa48a6de1b670061b32a53f959758de0c47c76bd18561997c33a95b004b2107`
- Native arguments `--checksum-mode adler32 --transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 600 --repetition 1`
- no authorized board assignment

### attempt-zemxh8r7

- Case `aa24f88276eae1853898a0b1bcd39a85af4a3374c8ef00eea45acc92d9b6b7ae`
- Evidence SHA-256 `e7217f2dccd3a91d162a70feafe777582015ea768473429ff9ae06cb186cf172`
- Native arguments `--checksum-mode adler32 --transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 10 --repetition 1`
- no authorized board assignment

### attempt-0ov73ox4

- Case `13625f8af95c5e743bcf79830b6a66168fce2b4e43b4336bc4a0850e2fdc4a35`
- Evidence SHA-256 `4dacb19e796f6c1044602f347b577ceace38cdbf447e95066437734dac78c9ab`
- Native arguments `--checksum-mode zero --transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 10 --repetition 1`
- no authorized board assignment

### attempt-fq91z_f5

- Case `eda2f4fa9cede4ac17b535debf7c23ac1232e3d14277a11a7d72594e43d20c86`
- Evidence SHA-256 `e443730d96d2ed945d777952156155356a1d8f322766481921f5535685d014c4`
- Native arguments `--checksum-mode zero --transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 1`
- no authorized board assignment

### attempt-4oji30wk

- Case `03b3c7880964a630bd994383197036a001b8bec5b8e95cb4ab5621a843d85e27`
- Evidence SHA-256 `58fdfad50b48e9c008dc33462a4a02442e8c36ecd008d0d070f4bf3567ed833c`
- Native arguments `--checksum-mode adler32 --transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 1`
- no authorized board assignment

### attempt-bwo4j_o0

- Case `f1a386c471621dee86654d7cb3ee5e8ce849221ad955dd3129643cc56d8d7a14`
- Evidence SHA-256 `7fe3baafcf50f962fc7796a03d39685db275bf31cc4c7a13055230a1601d99a8`
- Native arguments `--checksum-mode adler32 --transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 2`
- no authorized board assignment

### attempt-3yjeun8d

- Case `410bd537ad25a11e6eb00bda96c036da9962f3d917fcf9854279cb35cfb80e93`
- Evidence SHA-256 `63ac2646362141dcd1fb7e6ef82355107a7fc0546e3241bfc86281fd6d1fbe3f`
- Native arguments `--checksum-mode zero --transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 2`
- no authorized board assignment

### attempt-eqltq4jy

- Case `b3075109a706246eb6b9e9bcdd4302aae8b14e6a10c1c1459c57b5a232c281bc`
- Evidence SHA-256 `a49bd5bf33a405cbf7c5bf4bfb3735f85b3aab5388a8a926fc5cca3497cd085b`
- Native arguments `--checksum-mode zero --transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 600 --repetition 1`
- no authorized board assignment

### attempt-_h3a_01h

- Case `ca360e0439a8cc71f652249ea72e427a30e9f5e1cb57254bc3ec80ffe34400db`
- Evidence SHA-256 `ee753090243256293cc8ec857355c9b04999be7a5eca45ba0cc083a1f7ce6de0`
- Native arguments `--checksum-mode adler32 --transport usb --source hardware --streams gpio --width 8 --codecs raw --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 600 --repetition 1`
- no authorized board assignment

## Reproduction

Use the recorded tooling revision and set `WORKING` to the campaign directory. Run `report --check` with the same arguments to verify the saved pair. A new run adds attempts.

```bash
python -m firmware.tools.stream131 build --gpio8-index
python -m firmware.tools.stream131 build --gpio8-index --gpio8-zero
python -m firmware.tools.stream131 paired --manifest "$ADLER" --zero-manifest "$ZERO" --working "$WORKING" --live
python -m firmware.tools.stream131 report --experiment zero --working "$WORKING"
```

Related work includes [[protocol-v3]], [release-1.3.1](https://github.com/ThingDone/thingdaq/blob/70fa15fb20b4daac4cc34cad915a68d52b507203/doc/results/release-1.3.1.md), [[gpio8-8msps-20261209]], [[gpio8]], [[control]].
