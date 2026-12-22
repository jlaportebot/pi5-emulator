"""VM process tracking and teardown with stand-in processes (no QEMU started)."""
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from image_stubs import ImageStubs

from lobstervm import procctl
from lobstervm.config import VmConfig, VmError, VmStore
from lobstervm.machine import Machine

STUBS = ImageStubs()
#: Stand-ins for a QEMU whose file name does not contain "qemu-system".
FORK_SCRIPT = f"#!{sys.executable}\nimport time\ntime.sleep(60)\n"
WRAPPER_SCRIPT = "#!/bin/sh\nexec sleep 60\n"
EXEC_TIMEOUT_S = 10.0


def setUpModule():
    STUBS.start()


def tearDownModule():
    STUBS.stop()


def wait_for_wrapper_exec(process):
    deadline = time.monotonic() + EXEC_TIMEOUT_S
    cmdline = Path(f"/proc/{process.pid}/cmdline")
    while not cmdline.read_bytes().startswith(b"sleep"):
        if time.monotonic() >= deadline:
            raise AssertionError("wrapper never exec'd")
        time.sleep(0.01)


@unittest.skipUnless(Path("/proc/self/stat").exists(), "needs procfs")
class FakeQemuCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.processes = []
        self.addCleanup(self.reap)
        kernel = self.tmp / "kernel8.img"
        kernel.write_bytes(b"")
        environment = patch.dict(os.environ, {
            "LOBSTER_QEMU": str(self.tmp / "my-fork"),
            "LOBSTER_KERNEL": str(kernel),
            "LOBSTERVM_RUNTIME": str(self.tmp / "run")})
        environment.start()
        self.addCleanup(environment.stop)
        store = VmStore(self.tmp / "home")
        store.create(VmConfig(name="vm"))
        self.machine = Machine("vm", store)

    def install_qemu(self, script):
        path = self.tmp / "my-fork"
        path.write_text(script)
        path.chmod(0o755)

    def start(self, script=FORK_SCRIPT, ready=None):
        """Start the stand-in; ``ready`` replaces the wait for the monitor."""
        self.install_qemu(script)

        def monitor_ready(process):
            self.processes.append(process)
            if ready:
                ready(process)

        with patch.object(self.machine, "_wait_for_monitor", monitor_ready):
            return self.machine.start(display="none")

    def reap(self):
        for process in self.processes:
            process.kill()
            process.wait()


class TestProcessIdentity(FakeQemuCase):
    def test_qemu_under_another_file_name_is_still_running(self):
        pid = self.start()
        self.assertEqual(self.machine.pid(), pid)

    def test_wrapper_script_that_execs_is_still_running(self):
        pid = self.start(WRAPPER_SCRIPT, ready=wait_for_wrapper_exec)
        self.assertEqual(self.machine.pid(), pid)

    def test_poweroff_kills_a_renamed_qemu(self):
        self.start()
        with patch("lobstervm.machine.POWEROFF_GRACE_S", 0.3):
            self.machine.poweroff()
        self.assertIsNotNone(self.processes[0].wait(timeout=5))
        self.assertFalse(self.machine.identity_path.exists())

    def test_exited_process_is_stopped(self):
        self.start()
        self.reap()
        self.assertIsNone(self.machine.pid())

    def test_reused_pid_is_not_taken_for_the_vm(self):
        pid = self.start()
        identity = procctl.process_identity(pid)
        self.assertTrue(procctl.is_same_process(pid, identity))
        self.assertFalse(procctl.is_same_process(pid, {**identity, "start": "1"}))
        self.assertFalse(procctl.is_same_process(pid, {**identity, "exe": "/bin/other"}))

    def test_interrupted_start_leaves_no_process(self):
        def interrupt(_process):
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.start(ready=interrupt)
        self.assertIsNotNone(self.processes[0].poll())
        self.assertFalse(self.machine.pid_path.exists())


class TestMacIdentity(unittest.TestCase):
    def identity(self, line):
        with patch.object(sys, "platform", "darwin"), \
                patch.object(procctl.subprocess, "run",
                             return_value=MagicMock(stdout=line)) as run:
            found = procctl.process_identity(42)
        self.assertEqual(run.call_args.kwargs["env"]["TZ"], "UTC")
        return found

    def test_parses_state_start_time_and_executable(self):
        self.assertEqual(self.identity("S    Tue Dec 22 18:14:05 2026 /opt/my qemu/fork\n"),
                         {"start": "Tue Dec 22 18:14:05 2026", "exe": "/opt/my qemu/fork"})

    def test_zombie_and_missing_process_have_no_identity(self):
        self.assertIsNone(self.identity("Z    Tue Dec 22 18:14:05 2026 <defunct>\n"))
        self.assertIsNone(self.identity(""))


class TestKeyModifiers(unittest.TestCase):
    def sent(self, mods):
        machine = Machine.__new__(Machine)
        with patch.object(machine, "hmp", create=True) as hmp:
            machine.key(0x2E, mods)
        return hmp.call_args.args[0]

    def test_no_modifier_sends_only_the_scancode(self):
        self.assertEqual(self.sent(""), "lkey 0x2e")

    def test_several_modifiers_travel_as_one_argument(self):
        for spelling in ("ctrl shift", "ctrl,shift", "ctrl-shift", "Ctrl+Shift"):
            self.assertEqual(self.sent(spelling), "lkey 0x2e ctrl,shift")

    def test_unknown_modifier_is_an_error(self):
        with self.assertRaises(VmError):
            self.sent("hyper")


if __name__ == "__main__":
    unittest.main()
