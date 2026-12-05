"""Replay EP0 completion ordering in a retained Teensy ELF, without hardware.

Uses the ELF/memory-loading approach from replay_usb_autoflush.py. USB register
handshakes are modeled, not timed. Stops at bootloader entry; does not emulate ROM.
Requires pyelftools and unicorn. This is a diagnostic, not hardware qualification.
"""

import argparse
import hashlib
import json
import struct
from pathlib import Path

from elftools.elf.elffile import ELFFile
from unicorn import (
    UC_ARCH_ARM,
    UC_HOOK_CODE,
    UC_HOOK_MEM_READ,
    UC_HOOK_MEM_WRITE,
    UC_MODE_MCLASS,
    UC_MODE_THUMB,
    Uc,
)
from unicorn.arm_const import UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0, UC_ARM_REG_SP

USB = 0x402E0000
CMD, STS, INTR = USB + 0x140, USB + 0x144, USB + 0x148
PORT, SETUP, PRIME, FLUSH = USB + 0x184, USB + 0x1AC, USB + 0x1B0, USB + 0x1B4
STATUS, COMPLETE, CTRL0 = USB + 0x1B8, USB + 0x1BC, USB + 0x1C0
UI, PCI, URI, SRI = 1, 4, 64, 128
STOP = 0x90000


def exercise(elf_path, scenario):
    uc = Uc(UC_ARCH_ARM, UC_MODE_THUMB | UC_MODE_MCLASS)
    for address, length in (
        (0, 0x100000),
        (0x20000000, 0x100000),
        (0x20200000, 0x100000),
        (USB, 0x10000),
        (0x60000000, 0x100000),
        (0xE0000000, 0x100000),
    ):
        uc.mem_map(address, length)
    with elf_path.open("rb") as stream:
        elf = ELFFile(stream)
        symbols = {
            symbol.name: symbol["st_value"]
            for symbol in elf.get_section_by_name(".symtab").iter_symbols()
        }
        for section in elf.iter_sections():
            if section["sh_flags"] & 2 and section["sh_type"] != "SHT_NOBITS":
                uc.mem_write(section["sh_addr"], section.data())

    def put(name, value, size):
        uc.mem_write(symbols[name], value.to_bytes(size, "little"))

    def get(name, size):
        return int.from_bytes(uc.mem_read(symbols[name], size), "little")

    registers = {PORT: (1 << 9) | 1}  # Connected, high speed; verify PCI handling.
    bus_events = []
    reached_bootloader = False
    returned = False
    stuck = scenario == "flush_timeout"
    coalesced = scenario != "completion_only"
    timeout_case = scenario in ("flush_timeout", "flush_control")

    def read_register(machine, access, address, size, value, data):
        machine.mem_write(address, registers.get(address, 0).to_bytes(size, "little"))

    def write_register(machine, access, address, size, value, data):
        if address in (STS, SETUP, COMPLETE):  # Write one to clear.
            registers[address] = registers.get(address, 0) & ~value
        elif address == PRIME:
            registers[address] = 0  # Controller consumes the prime.
        elif address == FLUSH:
            registers[address] = value if stuck else 0
        else:
            registers[address] = value

    def code(machine, address, length, data):
        nonlocal reached_bootloader, returned
        if address == STOP:
            returned = True
            machine.emu_stop()
        elif address == (symbols["_reboot_Teensyduino_"] & ~1):
            reached_bootloader = True
            machine.emu_stop()
        elif address == (symbols.get("thingdaq_vendor_bus_event", -1) & ~1):
            bus_events.append(machine.reg_read(UC_ARM_REG_R0))
            # Endpoint ownership cleanup is outside this EP0 ordering experiment.
            machine.reg_write(UC_ARM_REG_PC, machine.reg_read(UC_ARM_REG_LR))

    uc.hook_add(UC_HOOK_MEM_READ, read_register, begin=USB, end=USB + 0xFFFF)
    uc.hook_add(UC_HOOK_MEM_WRITE, write_register, begin=USB, end=USB + 0xFFFF)
    uc.hook_add(UC_HOOK_CODE, code)

    def interrupt(status):
        nonlocal returned
        returned = False
        registers[STS] = status
        uc.reg_write(UC_ARM_REG_SP, 0x200FF000)
        uc.reg_write(UC_ARM_REG_LR, STOP | 1)
        uc.emu_start(symbols["usb_isr"] | 1, STOP + 2, count=100000)
        assert returned or reached_bootloader, "ISR exceeded instruction budget"

    put("usb_configuration", 1, 1)
    put("usb_high_speed", 0, 1)
    put("usb_cdc_line_coding", 115200, 4)
    put("endpoint0_notify_mask", 1 << 16, 4)
    uc.mem_write(symbols["endpoint0_setupdata"], struct.pack("<4H", 0x2021, 0, 0, 7))
    uc.mem_write(symbols["endpoint0_buffer"], struct.pack("<IBBB", 134, 0, 0, 8))
    # The 7-byte OUT data and IN status stages have both completed successfully.
    put("endpoint0_transfer_data", 1, 4)
    uc.mem_write(symbols["endpoint0_transfer_data"] + 4, bytes(4))
    put("endpoint0_transfer_ack", 1, 4)
    uc.mem_write(symbols["endpoint0_transfer_ack"] + 4, bytes(4))
    registers[COMPLETE] = 1 << 16
    if coalesced:
        # Valid subsequent CDC SEND_BREAK: no data stage or reconfiguration stub.
        uc.mem_write(
            symbols["endpoint_queue_head"] + 40, struct.pack("<4H", 0x2321, 0, 0, 0)
        )
        registers[SETUP] = 1
    if timeout_case:
        put("usb_reboot_timer", 80, 1)
        put("sof_usage", 8, 1)
        registers[INTR] = SRI
    interrupt(UI | (URI | PCI | SRI if timeout_case else 0))
    result = {
        "scenario": scenario,
        "baud_after_irq": get("usb_cdc_line_coding", 4),
        "timer_after_irq": get("usb_reboot_timer", 1),
        "configuration_after_irq": get("usb_configuration", 1),
        "high_speed_after_irq": get("usb_high_speed", 1),
        "bus_events": bus_events[:],
        "usb_status_after_irq": registers[STS],
        "ep0_stalled": bool(registers.get(CTRL0, 0) & 0x10001),
    }
    registers[SETUP] = registers[COMPLETE] = 0
    # Even if the failed ISR discarded one SOF, subsequent ticks can still reboot.
    for _ in range(80):
        interrupt(SRI)
        if reached_bootloader:
            break
    result["bootloader_entry_after_80_more_sofs"] = reached_bootloader
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--elf", required=True, type=Path)
    parser.add_argument("--composite", action="store_true")
    args = parser.parse_args()
    scenarios = ["completion_only", "completion_and_setup"]
    if args.composite:
        scenarios += ["flush_control", "flush_timeout"]
    results = [exercise(args.elf, scenario) for scenario in scenarios]
    assert results[0]["baud_after_irq"] == 134
    assert results[0]["bootloader_entry_after_80_more_sofs"]
    assert results[1]["baud_after_irq"] == 115200
    assert not results[1]["bootloader_entry_after_80_more_sofs"]
    if args.composite:
        assert results[2]["bus_events"] == [3]
        assert results[2]["configuration_after_irq"] == 0
        assert results[2]["high_speed_after_irq"] == 1
        assert results[2]["timer_after_irq"] == 79
        assert results[3]["bus_events"] == []
        assert results[3]["configuration_after_irq"] == 1
        assert results[3]["high_speed_after_irq"] == 0
        assert results[3]["timer_after_irq"] == 80
        assert results[3]["usb_status_after_irq"] == 0
        assert results[3]["bootloader_entry_after_80_more_sofs"]
    print(
        json.dumps(
            {
                "elf_sha256": hashlib.sha256(args.elf.read_bytes()).hexdigest(),
                "results": results,
            },
            indent=2,
        )
    )
