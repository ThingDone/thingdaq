---
type: report
title: Stream131 USB flexio4
created: 2026-12-21
tags: [usb, stream131, gpio]
related: ['[[protocol-v3]]', '[[gpio8-8msps-20261209]]', '[[gpio4]]', '[[gpio8]]', '[[control]]']
---

# Stream131 USB flexio4

**Recommendation — defer.**

Keep GPIO2 as the default. FlexIO2 needs an independently clocked four-lane pattern and a lossless rig comparison before promotion.

## Capture and transfer budget

On bare Teensy 4.0, FlexIO2 lanes 0–3 read D10/D12/D11/D13. Swap bits 1 and 2 to restore D10/D11/D12/D13. SHIFTBUF3 presents the oldest nibble first in bits 3–0. Shifter 3 uses DMAMUX source 65 and eDMA channel 2.

Projected exact clocks use PIT LDVAL or FlexIO2 TIMCMP with the preferred root. An existing shared root must divide exactly. CPU figures give the entire 600 MHz cycle budget per snapshot. Wire demand counts 2,076 bytes per 4,032 snapshots against nominal 480 Mbit/s USB before link overhead.

| Capture | MS/s | Root MHz | Compare | Requests/sample | DMA MB/s | Cycles/sample | Wire MB/s | USB demand |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| GPIO2 | 8 | 24 | 0x0002 | 1/1 | 32 | 75 | 4.12 | 6.87% |
| FlexIO2 | 8 | 96 | 0x0F05 | 1/8 | 4 | 75 | 4.12 | 6.87% |
| GPIO2 | 12 | 24 | 0x0001 | 1/1 | 48 | 50 | 6.18 | 10.30% |
| FlexIO2 | 12 | 120 | 0x0F04 | 1/8 | 6 | 50 | 6.18 | 10.30% |
| FlexIO2 | 16 | 96 | 0x0F02 | 1/8 | 8 | 37.5 | 8.24 | 13.73% |
| FlexIO2 | 20 | 120 | 0x0F02 | 1/8 | 10 | 30 | 10.30 | 17.16% |
| FlexIO2 | 24 | 96 | 0x0F01 | 1/8 | 12 | 25 | 12.36 | 20.60% |

The 24 MHz PIT has no integral divisor for 16 or 20 MS/s. Its 24 MS/s zero reload lacks a qualified rearm path. GPIO2 admits only 8 and 12 MS/s here. FlexIO2 rejects 32 MS/s because 480 / (2 × 32) = 7.5 requires a fractional divider.

At both common rates, FlexIO2 reduces DMA requests and raw bytes by **87.5%** (504 versus 4,032 words per frame). Minimum bus traffic is twice the listed DMA volume for read plus write. Descriptor fetches, cache maintenance and CPU expansion cost extra. Both use the same 2,016 sample bytes and 60 framing bytes per full frame. Both fill 50.68% of a 4 KiB page. Wire savings are zero.

## Evidence and bounds

Tested revision `4a2275d3841d9054ea0989ec63e17fd5f8b36820`. Both arms use GPIO-only RAW, ADC off, Adler-32 and eight 16 KiB USB reads in flight. Each window follows a 5 s warmup.

- FlexIO2 `thingdaq-76c271dba52aca38` has 32,800 B for locals, 4,128 B for heap and 236/256 B USB IRQ. Confirmed delivery lower bound is UNVERIFIED.
- GPIO2 `thingdaq-6c1efea6bf962696` has 32,832 B for locals, 4,128 B for heap and 236/256 B USB IRQ. Confirmed delivery lower bound is UNVERIFIED.

The C++ packer and SDK agreed on 12,133 synthetic snapshots per case across all seven profiles. The final 37 snapshots exercise a modeled partial word. Target STOP waits for a whole word.

No authorized board assignment was available. The 10 s screen, two 60 s repeats and 600 s window at each setting are simulations. The fixture injects 50% host CPU utilization. No physical pass or failure bound, CPU usage, throughput gain or limiting stage was measured. Timing, lane order, STOP gating and signal integrity remain UNVERIFIED.

For a fresh replay use the tested revision and an empty WORKING directory. Set MANIFEST to each admitted build and CELL to its case’s cell JSON. Repeat plan and run for pages 6–7 with GPIO2 and 6–10 with FlexIO2. Use the report revision for the final render and check.

All campaign windows used offline counter fixtures. They exercise accounting and cannot establish hardware throughput. No physical result is available for comparison. An authorized board assignment and a rig service are required for the live screen and both repeats.

Each window excludes warmup and STOP. Loss checks span START through drain. Unstimulated inputs leave independent cadence and pin values unverified.

| Attempt | Evidence | Window | Repetition | Fixture | Delivery | Cadence | Pin values | Rankable |
|---|---|---:|---:|---|---|---|---|---|
| FlexIO2 · 8 MS/s · attempt-1czd9zby | simulation | 10 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| GPIO2 · 8 MS/s · attempt-ckfiqcj4 | simulation | 10 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| FlexIO2 · 8 MS/s · attempt-n3tpllyb | simulation | 60 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| GPIO2 · 8 MS/s · attempt-vnlw4e4f | simulation | 60 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| FlexIO2 · 8 MS/s · attempt-d4e0sgth | simulation | 60 s | 2 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| GPIO2 · 8 MS/s · attempt-p8d3802p | simulation | 60 s | 2 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| FlexIO2 · 8 MS/s · attempt-21ks0dqg | simulation | 600 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| GPIO2 · 8 MS/s · attempt-v1_sl6qe | simulation | 600 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| FlexIO2 · 12 MS/s · attempt-4o1jpw9e | simulation | 10 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| GPIO2 · 12 MS/s · attempt-7dzy_bpk | simulation | 10 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| FlexIO2 · 12 MS/s · attempt-b4iqwhqd | simulation | 60 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| GPIO2 · 12 MS/s · attempt-kygohicm | simulation | 60 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| GPIO2 · 12 MS/s · attempt-kh29fe25 | simulation | 60 s | 2 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| FlexIO2 · 12 MS/s · attempt-sli_wpcn | simulation | 60 s | 2 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| FlexIO2 · 12 MS/s · attempt-mutduare | simulation | 600 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| GPIO2 · 12 MS/s · attempt-ztb7b6mv | simulation | 600 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| FlexIO2 · 16 MS/s · attempt-kfmdlodn | simulation | 10 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| FlexIO2 · 16 MS/s · attempt-tng0m_yo | simulation | 60 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| FlexIO2 · 16 MS/s · attempt-br1y110b | simulation | 60 s | 2 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| FlexIO2 · 16 MS/s · attempt-zl66b6zs | simulation | 600 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| FlexIO2 · 20 MS/s · attempt-4fk10n0e | simulation | 10 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| FlexIO2 · 20 MS/s · attempt-gul6fpj5 | simulation | 60 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| FlexIO2 · 20 MS/s · attempt-wtch3oyf | simulation | 60 s | 2 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| FlexIO2 · 20 MS/s · attempt-1u3zuj8e | simulation | 600 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| FlexIO2 · 24 MS/s · attempt-yd1qvc1p | simulation | 10 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| FlexIO2 · 24 MS/s · attempt-xaw8y064 | simulation | 60 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| FlexIO2 · 24 MS/s · attempt-dxcpb4w_ | simulation | 60 s | 2 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| FlexIO2 · 24 MS/s · attempt-evnulp5x | simulation | 600 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |

## Evidence

### attempt-1czd9zby

- Case `b63db8f1066f2ad5917b2e417731d357eb10c941b84e8621c1273e7f1e878e2e`
- Evidence SHA-256 `c79c218e46dded1c5b82f9afba4c806e005ddf3fc106668d843a2d4a93abe139`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 10 --repetition 1`
- no authorized board assignment

### attempt-ckfiqcj4

- Case `890405d4bc4aa507e4dd939c493c6717b5d48a65aa89c41a9271204f0b4897d6`
- Evidence SHA-256 `382f80fdb840e7e0ee2db466f71bcfa5ab911d41b2252835e81b68a1000c71be`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 10 --repetition 1`
- no authorized board assignment

### attempt-n3tpllyb

- Case `80b911bae49a7e0438c732c024dab69e3dbfff4c9584cd10fe585c4cf21148c4`
- Evidence SHA-256 `93ad315c8f76401c24dcd8e0f9ea98a789fb042cf9ab93a0f42c0196cd8edb81`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 1`
- no authorized board assignment

### attempt-vnlw4e4f

- Case `65455f96a7a3afcdb76f8dc31895a5a68c20178370731889602a7e8a6b21ba5f`
- Evidence SHA-256 `6dbc4ec709db339c9d9804e6daf7c8e1b972206e097bfb53a5774029443b85f4`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 1`
- no authorized board assignment

### attempt-d4e0sgth

- Case `9f51b4e7747cded0dd69bb289d7d3a7d7b5efa032db703c8605c8b959f786771`
- Evidence SHA-256 `b62722b9ee73c22edc18a3cee136de621e73ec95ea13035d194b8637352c401a`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 2`
- no authorized board assignment

### attempt-p8d3802p

- Case `4224bce356edfd6a42b308f7b7d9ee84bed4f5e0170f8c7ff7415f46272aca65`
- Evidence SHA-256 `cbe1c08460b920aadc237f57d731882b3bd9e312320bd22f15ee63e0f42394ed`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 2`
- no authorized board assignment

### attempt-21ks0dqg

- Case `ff70a79ceaf29e72b4ac960fa8b33aca7b268bb2701ccba48b2e78b3cf2beea8`
- Evidence SHA-256 `7d9c6f7830437afb71df8dcfcf377641e090ab67b2f2644e97ba6456a3062853`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 600 --repetition 1`
- no authorized board assignment

### attempt-v1_sl6qe

- Case `73326fe056a479b57b4ce58c8b732c2e3fe895550dd5c0bd589ad9143f6217d5`
- Evidence SHA-256 `60c91584abc72efc331a3e535659e209c85d51def346cf659d8036b575f796b9`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 8000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 600 --repetition 1`
- no authorized board assignment

### attempt-4o1jpw9e

- Case `0cddcdd025e8d177f06a52b8b369d85d742d73f3b51bea44411e4de7976a8d95`
- Evidence SHA-256 `0967b724753f349b606f281b0b76a30a52356e31de5c85035ee2a47aa12419a4`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 10 --repetition 1`
- no authorized board assignment

### attempt-7dzy_bpk

- Case `2890e151bedc0c21d32d2009015b9a58a10263cacb298ce1d0b14d62ddbf9436`
- Evidence SHA-256 `e1787bd03c680e2235464f6e30ed1a56a96c475840fbaece86444578805220d1`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 10 --repetition 1`
- no authorized board assignment

### attempt-b4iqwhqd

- Case `4b59e7c0371a15e4f9f7ecb4d754aea7fd2755f8a705b2c23d17ef08d8931a42`
- Evidence SHA-256 `83d331cddbae8722473d145ccb91dedf742fb615ddf168efcc35307238138941`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 1`
- no authorized board assignment

### attempt-kygohicm

- Case `046bbc7817710fce42fa8d58506ecb7e254f683ddb4397b0a330350e82f9691b`
- Evidence SHA-256 `33a4a51eebd1699bbaf881d37336816b48b1014c23a223b2da8a15ee68f3ffc0`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 1`
- no authorized board assignment

### attempt-kh29fe25

- Case `ec8e87bb7011b2fc234caa16000fd64224ce6a5d43281211ce2b413eb3944201`
- Evidence SHA-256 `b8f4c09ad1f79f5c6caf158045099c7bdc10eec7b4658f0a9d42eae8c43b433c`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 2`
- no authorized board assignment

### attempt-sli_wpcn

- Case `49a767d9b8182f86c688a2f33f1c2b18aa7bbd6be20f8056af16095293f089bd`
- Evidence SHA-256 `00f8943933cd9267ef881e46c18e5f82bf269db28f52ccaaac4fe5c666f0d77b`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 2`
- no authorized board assignment

### attempt-mutduare

- Case `3800884187142ebbbbfb8401487c197a39087df6110f4630bb2a8b6c5d428ad2`
- Evidence SHA-256 `8ec308106c260586846c997a79799c327738f2e456b79f990a537e669cde680c`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 600 --repetition 1`
- no authorized board assignment

### attempt-ztb7b6mv

- Case `dbf7769af2d8de30897a2295683294348c236f0438175d1b981e7c403b4c156b`
- Evidence SHA-256 `0de37779b649d290af83b342203336440d8b501263279965cee9b179900f3abf`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 12000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 600 --repetition 1`
- no authorized board assignment

### attempt-kfmdlodn

- Case `eac5663ffbab111503d7ec52324752cf30cbb04914f71562ecaf255fc98f8c37`
- Evidence SHA-256 `10a036c5f99429c45ed8d069a9b6d61869db278a5e2570b7a71551a0ed32e8ea`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 16000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 10 --repetition 1`
- no authorized board assignment

### attempt-tng0m_yo

- Case `83918b32c367906d211958bc1d1dc8f7f4e706733776ac6e5aa105b35654fe33`
- Evidence SHA-256 `41d9263a6374e4741e462dff3b67f88300db2de8d14488d42e6f489e8772b5af`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 16000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 1`
- no authorized board assignment

### attempt-br1y110b

- Case `0a81d983a6b8511675c90fffcf8e729d981cecbb8ed41ebde298c718ee056718`
- Evidence SHA-256 `0fccca9e15733889feaa49f1b22961216b542f6992d826cbfe43661cebefafaf`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 16000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 2`
- no authorized board assignment

### attempt-zl66b6zs

- Case `a88736d0cd1c9bb8a52726010bb7b07721f2a02fddaedfe7f0d8da40ce5880b8`
- Evidence SHA-256 `858fc9d90491d63b61af10a93feb19eaf165947cc5613ebfd15ee13ae6c07f00`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 16000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 600 --repetition 1`
- no authorized board assignment

### attempt-4fk10n0e

- Case `268601236d782866ea6f2bb7524485c0d23a1ed77bfafecf5ca65697b7d31e43`
- Evidence SHA-256 `657fb9af748b8f82ea8607ad94e3b61e49713e3f39e909e812bd29e310f5dc34`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 20000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 10 --repetition 1`
- no authorized board assignment

### attempt-gul6fpj5

- Case `78dc15bcc6584bdb566e916843b19fe56c3a0e425fd0c6f3fd2972a6eb650b0b`
- Evidence SHA-256 `1d2944f873654cef3ce56e5c339bae5a290e95b67ef305160c2792ca51c122eb`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 20000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 1`
- no authorized board assignment

### attempt-wtch3oyf

- Case `838c6ab3c6db4212cb49865e71aee9c1ed107f37802c712169d0e75ea6cae56d`
- Evidence SHA-256 `181525a3b0bec370e65aa173f691176ba853f58add511adf292dbbfccb0d3a9f`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 20000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 2`
- no authorized board assignment

### attempt-1u3zuj8e

- Case `7892f5a9322b641e66549973b676f7248366aa15fe945ee69924cda987cbd984`
- Evidence SHA-256 `e754f7990ea5c9c53cdc296299e031b13e45ea55fae45a39419fb22fce4b3fa6`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 20000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 600 --repetition 1`
- no authorized board assignment

### attempt-yd1qvc1p

- Case `9513e2c418fbb5cf2aae4c5e96dc9e9d59547cc7603280d966c3f038cc1e13fd`
- Evidence SHA-256 `366e55e83dc683ed806f73db620509dc718d4f129c33030be16df3da199acaac`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 24000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 10 --repetition 1`
- no authorized board assignment

### attempt-xaw8y064

- Case `774690e4537e682628b3a544d2a5eeea0d2bbce2bf05356f74055439a8ae673a`
- Evidence SHA-256 `678961dc61f902e5f91896c3b85f2df8ed935aed2813f5dd267bebcb08aa1f81`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 24000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 1`
- no authorized board assignment

### attempt-dxcpb4w_

- Case `add8c5a7c5aa29ec2c69b939a91fdd3f389627ffad844f1c47804052d897b813`
- Evidence SHA-256 `cbf901837cb7e8687d6aee55a8fa9990dd8b21407f8fb6a1d59deb24b1184bdd`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 24000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 2`
- no authorized board assignment

### attempt-evnulp5x

- Case `eb876b84ede6d6d87797a21a52d28ad4fd776c41be0c8608d3d7e21b6d1118cd`
- Evidence SHA-256 `b32215744e619eef6634626b44d18f1251cb7ba722ba7bba5fd9e13e2d5dd2bd`
- Native arguments `--transport usb --source hardware --streams gpio --width 4 --codecs raw --gpio-rate-hz 24000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 600 --repetition 1`
- no authorized board assignment

## Reproduction

Use the recorded tooling revision and set `WORKING` to the campaign directory. Run `report --check` with the same arguments to verify the saved pair. A new run adds attempts.

```bash
python -m firmware.tools.stream131 build --gpio8-index --gpio4-packed
python -m firmware.tools.stream131 build --gpio8-index --gpio4-packed --flexio4
python -m firmware.tools.stream131 flexio4-pairs --output "$WORKING/flexio4-pairs.json"
python -m firmware.tools.stream131 plan --experiment flexio4 --manifest "$MANIFEST" --cell "$CELL"
python -m firmware.tools.stream131 run --experiment flexio4 --manifest "$MANIFEST" --cell "$CELL" --working "$WORKING"
python -m firmware.tools.stream131 report --experiment flexio4 --working "$WORKING"
```

Related work includes [[protocol-v3]], [release-1.3.1](https://github.com/ThingDone/thingdaq/blob/70fa15fb20b4daac4cc34cad915a68d52b507203/doc/results/release-1.3.1.md), [[gpio8-8msps-20261209]], [[gpio4]], [[gpio8]], [stream131-flexio4-plan](https://github.com/ThingDone/thingdaq/blob/73b39782a9737febc3889a9cef736d6da88c0824/doc/research/stream131-flexio4-plan.md), [[control]].
