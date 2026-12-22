---
type: report
title: Static D16–D23 outputs during GPIO8 and dual ADC acquisition
created: 2026-12-21
tags: [usb, stream131, gpio]
related: ['[[protocol-v3]]', '[[gpio8-8msps-20261209]]', '[[output_idea]]', '[[hardware-safety]]', '[[control]]']
---

# Static D16–D23 outputs during GPIO8 and dual ADC acquisition

**Recommendation — defer.**

Keep static outputs experimental pending an independently observed bare-board run. Physical drive, pin mapping, release, levels, transitions, USB latency and acquisition impact remain **UNVERIFIED**.

## Ownership and readback

Use `ThingDAQ.outputs` with `enable(initial=0)`, `write(value, mask=0xff)`, `status()`, `release()`.
Enable only while idle. Bit 0 selects D16 and bit 7 selects D23. Values are bytes and masks must be nonzero. Each accepted update uses one masked GPIO1 toggle. The last request, register latch, direction and pending fault are distinct fields. STOP holds the latch. Release and vendor session loss return the bank to inputs. A timeout closes the session without retrying the write.

Only an explicitly bare Composite image bound to the assigned board and isolated or protected fixture can drive. A failed carrier probe cannot authorize drive. GPIO16 input, simultaneous pattern ownership, ambiguous or faulted carriers and buffered Rev C are excluded. The extension defaults off.

Tested source `d85fff859cc144c57bdf99145639aede3b1a05cd`. The first case uses `thingdaq-6a19023605d7bc18` with HEX SHA-256 `0e3da08cd410f5d665437dab5988d66b62a2278268fd2e1390c9b1221f043f2f`.

## Matched input comparison

Both arms request RAW D6–D13 at 4 MS/s plus both ADCs at 1 MS/s each. The no-drive arm only reads bank status. The walk arm enables at zero, writes 0x01 through 0x80 one bit at a time, then applies 0x05 with mask 0x0F. The expected STOP latch is 0x85 and released direction is zero.

No physical job ran. The simulator services one requested block at a time with a 10 ms minimum frame interval. Elapsed windows and command latencies use the host monotonic clock. Counts below include the 5 s warmup through STOP. Phase 02 separately exercises nominal rates using constructed counters. Neither establishes device throughput or a physical loss rate.

The simulator completed 27 writes. Median latency was 1.105 ms, p95 was 1.130 ms and the maximum was 1.180 ms. Both simulated arms drained with zero dropped items. Register readback cannot establish electrical behavior.

| Arm | Window | Repeat | SDK GPIO items | SDK ADC pairs | Write p50 / p95 (ms) | Latch / direction |
|---|---:|---:|---:|---:|---:|---|
| control | 10.000 s | 1 | 2,894,320 | 723,580 | — | 0x00 / 0x00 |
| walk | 10.010 s | 1 | 2,886,224 | 721,556 | 1.102 / 1.123 | 0x85 / 0x00 |
| control | 60.007 s | 1 | 12,471,888 | 3,117,972 | — | 0x00 / 0x00 |
| walk | 60.004 s | 1 | 12,536,656 | 3,134,164 | 1.116 / 1.130 | 0x85 / 0x00 |
| control | 60.001 s | 2 | 12,504,272 | 3,127,080 | — | 0x00 / 0x00 |
| walk | 60.008 s | 2 | 12,512,368 | 3,128,092 | 1.103 / 1.180 | 0x85 / 0x00 |

Next, verify each lane and high impedance after release on a declared fixture with an independent observer. Compare the 10 s control and walk before repeating both for 60 s twice.

Each window excludes warmup and STOP. Loss checks span START through drain. Unstimulated inputs leave independent cadence and pin values unverified.

| Attempt | Evidence | Window | Repetition | Fixture | Delivery | Cadence | Pin values | Rankable |
|---|---|---:|---:|---|---|---|---|---|
| attempt-4mjcscj7 | simulation | 10 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| attempt-iqv70dk1 | simulation | 10 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| attempt-8rx4f19i | simulation | 60 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| attempt-ic7bs7kt | simulation | 60 s | 1 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| attempt-3wqtl5w7 | simulation | 60 s | 2 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |
| attempt-jy3x_hz3 | simulation | 60 s | 2 | PASS | UNVERIFIED | UNVERIFIED | UNVERIFIED | False |

## Evidence

### attempt-4mjcscj7

- Case `5410432bf3523c15b83be40692cb640df6b77e7672ca024a6bb80f7a37076572`
- Evidence SHA-256 `48e802cf849abdf04495d43327322d8811021286ba213a9aa3db611be58ebff7`
- Native arguments `--bank walk --transport usb --source hardware --streams combined --width 8 --codecs raw --gpio-rate-hz 4000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 10 --repetition 1`
- no authorized board assignment

### attempt-iqv70dk1

- Case `285be4ffbc2fe18c832c043e4af3c1dba1f317eae8f28d9a7f978fe54b079361`
- Evidence SHA-256 `f5ef53766463fb4efc5b2d0026bd54bb8e9c3eb2559e4dd6b9d4ffa48c72cf75`
- Native arguments `--bank control --transport usb --source hardware --streams combined --width 8 --codecs raw --gpio-rate-hz 4000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 10 --repetition 1`
- no authorized board assignment

### attempt-8rx4f19i

- Case `98efc65c59a305d845006aba0865ff6e4f045e17201b8dc19131a1955e2d2748`
- Evidence SHA-256 `9dd26c9eb14da6ee91a4785b317c9db1f15d44f189ebd48bd82afc9b47552f24`
- Native arguments `--bank control --transport usb --source hardware --streams combined --width 8 --codecs raw --gpio-rate-hz 4000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 1`
- no authorized board assignment

### attempt-ic7bs7kt

- Case `f3c1495bb5b18907d38190b989baf68200f80d4146f851cf33a1b3e47aac6375`
- Evidence SHA-256 `f69edbc5e2eb55e2dbca228a02bb2bdae8c3fc70b535418a7f77a64446926af1`
- Native arguments `--bank walk --transport usb --source hardware --streams combined --width 8 --codecs raw --gpio-rate-hz 4000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 1`
- no authorized board assignment

### attempt-3wqtl5w7

- Case `86c4f989fb1fa3879a5e75449df709cc6b9aefc461aa3e31f21549311152c9eb`
- Evidence SHA-256 `13aab84e50f637be73a5ee98089c5be5c592c4b191fcc946b81968ae7b8b1764`
- Native arguments `--bank control --transport usb --source hardware --streams combined --width 8 --codecs raw --gpio-rate-hz 4000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 2`
- no authorized board assignment

### attempt-jy3x_hz3

- Case `4217f84d38d85d0ad3f3ef40beb5efd1ba7c1dec3365c1c3393f5237d47b009a`
- Evidence SHA-256 `d7487bbd323a08651be612f7239752bf0bdee13410f98d281a821041c89cc6cb`
- Native arguments `--bank walk --transport usb --source hardware --streams combined --width 8 --codecs raw --gpio-rate-hz 4000000 --in-transfers 8 --transfer-bytes 16384 --warmup 5 --duration 60 --repetition 2`
- no authorized board assignment

## Reproduction

Run the example from the repository root. To repeat the offline cases, use the tested source, set `MANIFEST` to the clean `stream131 build --static-bank 0 0` manifest and use the saved `static-control.json` and `static-walk.json` cells. Use the report commit to regenerate this pair.

Use the recorded tooling revision and set `WORKING` to the campaign directory. Run `report --check` with the same arguments to verify the saved pair. A new run adds attempts.

```bash
export PYTHONPATH=daq_api/src:.
python daq_api/examples/static_bank.py
for mode in control walk; do
  CELL="$WORKING/static-$mode.json"
  python -m firmware.tools.stream131 plan --experiment static --manifest "$MANIFEST" --cell "$CELL"
  python -m firmware.tools.stream131 run --experiment static --manifest "$MANIFEST" --cell "$CELL" --working "$WORKING"
done
python -m firmware.tools.stream131 report --experiment static --working "$WORKING"
```

Related work includes [[protocol-v3]], [release-1.3.1](https://github.com/ThingDone/thingdaq/blob/70fa15fb20b4daac4cc34cad915a68d52b507203/doc/results/release-1.3.1.md), [[gpio8-8msps-20261209]], [[output_idea]], [[hardware-safety]], [[control]].
