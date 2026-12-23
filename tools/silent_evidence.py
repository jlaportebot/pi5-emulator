"""Record what the guest is doing when its shell has stopped answering.

Everything here only reads: monitor queries, side-effect free PL011 registers
(never the data register, which would pop the RX FIFO) and screenshots. So the
harness can collect it before it sends anything to the silent guest.
"""
import re
import time
from pathlib import Path
from typing import NamedTuple

from PIL import Image

from lobstervm.config import VmError

REGISTER_GAP_S = 1.0
# The panel clock shows minutes, so a live desktop changes it within a minute.
CLOCK_WAIT_S = 65.0
CLOCK_POLL_S = 5.0
CLOCK_BOX_W = 220
CLOCK_BOX_H = 30
# Guest-physical base of the console UART on the machine the harness boots.
PL011_BASE = 0x7D001000
#: Flag register bit set while the receive FIFO is empty.
FR_RXFE = 1 << 4
PL011_REGISTERS = (("FR", 0x18), ("CR", 0x30), ("IMSC", 0x38), ("RIS", 0x3C), ("MIS", 0x40))


class Evidence(NamedTuple):
    """What the collected state proves about a guest that did not answer."""

    clock_moved: bool
    uart_fifo_empty: bool


def fifo_is_empty(uart_text: str) -> bool:
    """True only when the flag register was read and shows an empty RX FIFO."""
    address = PL011_BASE + dict(PL011_REGISTERS)["FR"]
    match = re.search(rf"^0*{address:x}: 0x([0-9a-f]+)", uart_text, re.M)
    return bool(match and int(match.group(1), 16) & FR_RXFE)


def monitor_report(vm, line: str) -> str:
    """One monitor command and its reply; a dead monitor is evidence too."""
    try:
        return f"(qemu) {line}\n{vm.machine.hmp(line)}\n"
    except (VmError, OSError) as error:
        return f"(qemu) {line}\n<failed: {error}>\n"


def register_report(vm) -> str:
    """All cores' registers twice, so a moving PC can be told from a stuck one."""
    first = monitor_report(vm, "info registers -a")
    time.sleep(REGISTER_GAP_S)
    return first + monitor_report(vm, "info registers -a")


def uart_report(vm) -> str:
    reads = [f"# {name}\n" + monitor_report(vm, f"xp /1wx {PL011_BASE + offset:#x}")
             for name, offset in PL011_REGISTERS]
    return "".join(reads) + monitor_report(vm, "info chardev") + monitor_report(vm, "info status")


def clock_pixels(vm, path: Path) -> bytes:
    """Screenshot to ``path`` and return the pixels of the panel clock corner."""
    vm.machine.screenshot(path)
    with Image.open(path) as image:
        width, height = image.size
        box = (width - CLOCK_BOX_W, height - CLOCK_BOX_H, width, height)
        return image.convert("RGB").crop(box).tobytes()


def clock_report(vm, directory: Path) -> tuple[bool, str]:
    """Whether the panel clock moved, and the line that says so."""
    start = time.monotonic()
    try:
        before = clock_pixels(vm, directory / "screen.png")
        while time.monotonic() - start < CLOCK_WAIT_S:
            time.sleep(CLOCK_POLL_S)
            if clock_pixels(vm, directory / "screen-later.png") != before:
                return True, f"desktop clock changed after {time.monotonic() - start:.0f}s\n"
    except (VmError, OSError) as error:
        return False, f"screenshot failed: {error}\n"
    return False, f"desktop clock unchanged for {CLOCK_WAIT_S:.0f}s\n"


def collect(vm, directory: Path) -> Evidence:
    """Save the evidence under ``directory``, the volatile state first."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "registers.txt").write_text(register_report(vm))
    uart = uart_report(vm)
    (directory / "uart.txt").write_text(uart)
    serial_before = len(vm.serial_bytes())
    moved, clock = clock_report(vm, directory)
    grown = len(vm.serial_bytes()) - serial_before
    (directory / "clock.txt").write_text(f"{clock}serial grew by {grown} bytes meanwhile\n")
    return Evidence(moved, fifo_is_empty(uart))
