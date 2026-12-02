---
type: reference
title: Qualify composite USB binding on Linux and Windows
created: 2026-12-02
tags: [usb, linux, windows, qualification]
related:
  - '[[composite-usb-native-guide]]'
  - '[[composite-usb-browser-guide]]'
  - '[[composite-usb-descriptors]]'
---

# Qualify composite USB binding on Linux and Windows

Run from the `experiment/composite-webusb` checkout with an idle board running the composite image. Use the board's decimal USB serial and the `profiles.composite.build_id` for that image. The commands below use an example serial and the Phase 06 frozen build. Install the native SDK in the active Python environment. The Linux host needs libusb-1.0. The Windows host needs an architecture-matched libusb runtime and Windows PowerShell with the PnpDevice module. See [[composite-usb-native-guide]] for installation and [[composite-usb-browser-guide]] for browser permission and capture.

```sh
python -m pip install "./daq_api[usb]"
```

## Linux

For logind desktops, the packaged `70-thingdaq-composite.rules` grants the active local user access to the USB device and its CDC tty for `16c0:04f2`. A host administrator can install it in `/etc/udev/rules.d/` and reload udev rules before the next normal enumeration. The `70-` ordering lets the seat's `uaccess` processing apply the ACL. [Scoped udev rule](../../firmware/tools/udev/70-thingdaq-composite.rules)

For a headless worker, use a site-managed group such as `thingdaq` containing the worker account. These two rules grant group read/write access on the matching nodes. The worker also needs its current tty, `/dev/bus/usb` device and corresponding sysfs tree visible in its own namespace. Evaluate the probe as that user.

```udev
SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", ATTR{idVendor}=="16c0", ATTR{idProduct}=="04f2", GROUP="thingdaq", MODE="0660"
SUBSYSTEM=="tty", KERNEL=="ttyACM*", ATTRS{idVendor}=="16c0", ATTRS{idProduct}=="04f2", GROUP="thingdaq", MODE="0660"
```

```bash
serial=20428100
build=thingdaq-b0837465283b04ef
python firmware/tools/composite_usb_platform.py --hardware-serial "$serial" --build-id "$build" --output linux-binding.json
```

The JSON retains the kernel's raw device and configuration descriptor bytes in hex, negotiated speed in Mb/s, controller, physical port, worker node access, and tty driver. The probe checks `cdc_acm` on interface 0, keeps that tty open through the interface 2 claim, reads INFO and STATUS over the native SDK, releases the vendor interface, and queries CDC STATUS again.

After an independently automated re-enumeration on the same port, run the command below. A changed USB node address on the same kernel boot provides repeat evidence. Linux sysfs describes currently attached devices, so the first run qualifies current binding only.

```bash
python firmware/tools/composite_usb_platform.py --hardware-serial "$serial" --build-id "$build" --previous linux-binding.json --output linux-repeat.json
```

## Windows

Use the firmware's automatic inbox-driver installation. Run the inventory on a worker before its first exposure to the experimental identity, then the binding probe once the automated enumerator reports the board present. Inventory includes disconnected devnodes. First-seen evidence requires an empty prior inventory, a first-install timestamp inside the observation window, and no recorded removal. A host with existing history can still qualify current binding and repeat enumeration. [Microsoft WinUSB compatible-ID matching](https://learn.microsoft.com/en-us/windows-hardware/drivers/usbcon/automatic-installation-of-winusb) · [PnP inventory](https://learn.microsoft.com/en-us/powershell/module/pnpdevice/get-pnpdevice)

```powershell
$probeArgs = @('--hardware-serial', '20428100', '--build-id', 'thingdaq-b0837465283b04ef')
python firmware/tools/composite_usb_platform.py @probeArgs --inventory --output windows-before.json
```

```powershell
python firmware/tools/composite_usb_platform.py @probeArgs --previous windows-before.json --output windows-binding.json
```

The probe joins present child devnodes to the selected serial's `usbccgp` parent, records hardware IDs and selected INFs, and verifies `usbser` on the `MI_00` COM function. On `MI_02` it requires `WinUSB`, inbox `winusb.inf`, a match on `USB\MS_COMP_WINUSB`, and the experiment's registered `DeviceInterfaceGUIDs` value. It then exercises bulk IN/OUT and CDC on the same board. The probe only reads PnP state. Leave binding and device history intact for the observation.

After the next automated re-enumeration, repeat with the preceding binding record. A later PnP parent arrival timestamp distinguishes this case from reopening a session.

```powershell
python firmware/tools/composite_usb_platform.py @probeArgs --previous windows-binding.json --output windows-repeat.json
```

## Results

Use a new output filename per observation. `result` grades current binding and SDK I/O. `enumeration` grades the relationship to the previous record, identified by SHA-256. Exit code `0` means the requested checks passed or the inventory completed, `1` means a mismatch or failed I/O, and `2` means coverage was unavailable. A normal probe without `--previous` can pass binding with `enumeration=UNVERIFIED`. Use the retained-job runner for shared-rig admission and recovery. Administrator provisioning and physical reconnection are outside the probe.
