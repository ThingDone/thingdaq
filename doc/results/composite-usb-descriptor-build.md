---
type: report
title: Composite USB descriptor build validation
created: 2026-12-02
tags: [firmware, teensy, usb, build-validation]
related:
  - '[[composite-usb-descriptors]]'
  - '[[composite-usb-prototype]]'
---

# Composite USB descriptor build validation

The Teensy 4.0 composite firmware at source commit `0fc171eeded2d57011d8d3ba643065a2f2750bc8` passed the linked-descriptor and memory checks. Its ELF and HEX matched the earlier independent build at `5c1951f` byte for byte. The default Serial entry point and isolated Serial profile also produced identical HEX files. **`hardware_enumeration=unverified`** for both profiles.

| Profile | VID:PID | Build ID | Firmware HEX SHA-256 |
| --- | --- | --- | --- |
| Default Serial | `16C0:0483` | `thingdaq-29173144568540c1` | `1aa87d2e507326956c168873ffef5170e22020cc1f2f090c4ede575a3f510d1a` |
| Experimental composite | `16C0:04F2` | `thingdaq-312ceea5e7431523` | `2f3bab5797613a8172647c40a05e7466b0c302d281dd2ccd6b6053535917945e` |

The build used Arduino CLI 1.4.1, Teensy core 1.62.0 and Arm GNU 15.2.1 at 600 MHz with `-O2`. The evidence records the exact commands, source and toolchain hashes, patch hashes, local manifest paths and the hash of every exported artifact. All 12 artifact entries across the three manifests passed a separate SHA-256 check. [Build evidence](composite-usb-descriptor-build.json)

## Linked USB configuration

Both 98-byte speed configurations matched the experiment JSON. Configuration 1 has a single CDC IAD covering interfaces 0 and 1. All interfaces use alternate setting 0.

| Interface | Function | Endpoints | Max packet bytes, full / high speed |
| --- | --- | --- | --- |
| 0 | CDC control | Interrupt IN `0x82` | 16 / 16 |
| 1 | CDC data | Bulk OUT `0x03`, IN `0x84` | 64 / 512 |
| 2 | Vendor | Bulk OUT `0x05`, IN `0x85` | 64 / 512 |

The device and qualifier advertise USB 2.10 and 64-byte EP0 packets. The 57-byte BOS advertises WebUSB request `0x21`, landing page 1 (`http://localhost:8000/`), and Microsoft OS 2.0 request `0x22`. The 178-byte Microsoft descriptor set puts `WINUSB` and `DeviceInterfaceGUIDs` in the function subset for interface 2 only. [Descriptor contract](../architecture/composite-usb-descriptors.md)

## Linked memory

| Bytes | Serial | Composite | Change |
| --- | ---: | ---: | ---: |
| Flash code | 149,132 | 149,308 | +176 |
| Flash data | 28,036 | 28,296 | +260 |
| RAM1 free for locals and stack | 33,024 | 33,024 | 0 |
| RAM2 static allocation | 520,192 | 520,320 | +128 |
| RAM2 free for heap | 4,096 | 3,968 | −128 |
| EP0 DMA buffer, before padding | 98 | 256 | +158 |

Both profiles passed the 32,768-byte RAM1 floor and met their respective RAM2 floors exactly. The EP0 buffer starts at `0x2027BF80` in both ELFs. Its 32-byte alignment accounts for the 128-byte increase in reserved OCRAM. Each profile passed the managed-memory overlap check across 13 allocations. Stack headroom comes from the linker map.

## Reproduce

From the source revision above, use the Phase 01 Python environment and pinned Arduino installation. Each build prints its manifest path. Choose a fresh output directory for each run.

```bash
run=$(mktemp -d "$WORKING/descriptor-build-XXXXXX")
"$WORKING/venv/bin/python" firmware/tools/build_composite_usb.py --working "$run/serial"
"$WORKING/venv/bin/python" firmware/tools/build_composite_usb.py --working "$run/composite" --profile composite
"$WORKING/venv/bin/python" firmware/tools/dump_usb_descriptors.py \
  "$run"/composite/teensy-core-*/artifacts/build-manifest.json > "$run/composite-descriptors.json"
```

The focused build, descriptor, allocation, EP0, identity and discovery suites passed 70 tests and 15 subtests. The evidence includes the exact pytest invocation and the `jq -e` comparison of the decoded ELF against `experiments/composite-usb.json`. To repeat that comparison on a fresh build, substitute the new dump path. [Validation commands](composite-usb-descriptor-build.json)
