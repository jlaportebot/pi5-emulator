"""The evidence saved when the guest shell stops answering (tools/silent_evidence.py)."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tools"))

import silent_evidence

from lobstervm.config import VmError


class FakeSilentVm:
    """A guest whose monitor answers, or not, and whose screen may stand still."""

    def __init__(self, monitor_dead=False, clock_ticks=True, flags=0x90):
        self.flags = flags
        self.machine = self
        self.monitor_dead = monitor_dead
        self.clock_ticks = clock_ticks
        self.commands = []
        self.shots = 0

    def hmp(self, line):
        self.commands.append(line)
        if self.monitor_dead:
            raise VmError("QEMU monitor did not answer")
        if line.startswith("xp /1wx 0x7d001018"):
            return f"000000007d001018: {self.flags:#010x}\nreply to {line}"
        return f"reply to {line}"

    def screenshot(self, path):
        self.shots += 1
        shade = self.shots if self.clock_ticks else 0
        Image.new("RGB", (1280, 720), (shade, 0, 0)).save(path)

    def serial_bytes(self):
        return b"lobster:/home/user# "


def fake_time():
    """Stand-ins for time.monotonic and time.sleep that share one clock."""
    now = [0.0]

    def sleep(seconds):
        now[0] += seconds

    return (lambda: now[0]), sleep


class TestCollect(unittest.TestCase):
    def collect(self, vm):
        monotonic, sleep = fake_time()
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(silent_evidence.time, "monotonic", monotonic), \
                patch.object(silent_evidence.time, "sleep", sleep):
            self.evidence = silent_evidence.collect(vm, Path(temp) / "silent-1")
            return {path.name: path.read_bytes() for path in (Path(temp) / "silent-1").iterdir()}

    def test_saves_registers_twice_uart_state_screenshot_and_clock(self):
        vm = FakeSilentVm()
        files = self.collect(vm)
        self.assertEqual(vm.commands[:2], ["info registers -a"] * 2)
        self.assertIn(b"reply to xp /1wx 0x7d001018", files["uart.txt"])
        self.assertIn("screen.png", files)
        self.assertIn(b"desktop clock changed after 5s", files["clock.txt"])

    def test_never_reads_the_uart_data_register(self):
        vm = FakeSilentVm()
        self.collect(vm)
        self.assertNotIn(f"xp /1wx {silent_evidence.PL011_BASE:#x}", vm.commands)

    def test_a_frozen_desktop_is_reported_as_unchanged(self):
        files = self.collect(FakeSilentVm(clock_ticks=False))
        self.assertIn(b"desktop clock unchanged for 65s", files["clock.txt"])

    def test_reports_whether_the_guest_was_provably_alive(self):
        self.collect(FakeSilentVm())
        self.assertEqual(self.evidence, silent_evidence.Evidence(True, True))
        self.collect(FakeSilentVm(clock_ticks=False, flags=0x40))
        self.assertEqual(self.evidence, silent_evidence.Evidence(False, False))
        self.collect(FakeSilentVm(monitor_dead=True))
        self.assertFalse(self.evidence.uart_fifo_empty)

    def test_a_dead_monitor_is_recorded_instead_of_raised(self):
        files = self.collect(FakeSilentVm(monitor_dead=True))
        self.assertIn(b"<failed: QEMU monitor did not answer>", files["registers.txt"])


if __name__ == "__main__":
    unittest.main()
