"""VM process tracking and teardown with stand-in processes (no QEMU started)."""
import contextlib
import io
import re
import os
import shutil
import signal
import subprocess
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
#: A wrapper that runs QEMU as its child instead of exec'ing it.
FORKING_WRAPPER = "#!/bin/sh\nsleep 60 &\necho $! > {child}\nwait\n"


def is_running(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def wait_until_gone(pid):
    deadline = time.monotonic() + EXEC_TIMEOUT_S
    while is_running(pid) and time.monotonic() < deadline:
        time.sleep(0.01)
    return not is_running(pid)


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
        # The stand-ins are about processes; they do not answer `-M help`.
        probe = patch("lobstervm.features.require_features")
        probe.start()
        self.addCleanup(probe.stop)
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


class TestFailureRightAfterSpawn(FakeQemuCase):
    def test_nothing_is_left_when_recording_the_process_fails(self):
        spawned = []
        real = subprocess.Popen

        def popen(*args, **kwargs):
            spawned.append(real(*args, **kwargs))
            self.processes.append(spawned[-1])
            return spawned[-1]

        for failing in ("_record_identity", "pid_path"):
            broken = MagicMock(side_effect=OSError("disk full"))
            if failing == "pid_path":
                broken = MagicMock(**{"write_text.side_effect": OSError("disk full")})
            with patch.object(subprocess, "Popen", popen), \
                    patch.object(self.machine, failing, broken), \
                    self.assertRaises(OSError):
                self.start()
            self.assertIsNotNone(spawned[-1].poll(), failing)


class TestStopReportsForcedPoweroff(FakeQemuCase):
    def stop(self, guest_shuts_down):
        self.start()

        def typed(_text):
            if guest_shuts_down:
                self.reap()

        with patch.object(self.machine, "type_serial", typed), \
                patch("lobstervm.machine.POWEROFF_GRACE_S", 0.3):
            return self.machine.stop(timeout=0.3)

    def test_a_clean_shutdown_was_not_forced(self):
        self.assertIs(self.stop(guest_shuts_down=True), False)

    def test_a_guest_that_ignores_shutdown_was_forced_off(self):
        self.assertIs(self.stop(guest_shuts_down=False), True)


class TestIdentityFileInUse(FakeQemuCase):
    """Windows refuses os.replace while another process reads the target."""

    def start_with_replace_failing(self, fails):
        real = os.replace
        calls = []

        def replace(source, target):
            calls.append(target)
            if fails(len(calls)):
                raise PermissionError("in use")
            real(source, target)

        errors = io.StringIO()
        with patch.object(os, "replace", replace), contextlib.redirect_stderr(errors):
            return self.start(), errors.getvalue()

    def test_a_short_conflict_is_retried(self):
        pid, errors = self.start_with_replace_failing(lambda call: call in (2, 3))
        self.assertEqual(errors, "")
        self.assertTrue(self.machine._recorded_identity(pid)["exe"])

    def test_a_lasting_conflict_is_reported_and_the_vm_keeps_running(self):
        pid, errors = self.start_with_replace_failing(lambda call: call > 1)
        self.assertIn(str(self.machine.identity_path), errors)
        self.assertIn("keeps running", errors)
        self.assertEqual(self.machine.pid(), pid)
        self.assertIsNone(self.processes[0].poll())


class TestForkingWrapper(FakeQemuCase):
    def setUp(self):
        super().setUp()
        self.child_file = self.tmp / "child.pid"
        self.addCleanup(self.kill_child)

    def child(self):
        deadline = time.monotonic() + EXEC_TIMEOUT_S
        while not (self.child_file.exists() and self.child_file.read_text().strip()):
            self.assertLess(time.monotonic(), deadline, "wrapper never started its child")
            time.sleep(0.01)
        return int(self.child_file.read_text())

    def kill_child(self):
        if self.child_file.exists() and is_running(int(self.child_file.read_text() or 0)):
            os.kill(int(self.child_file.read_text()), signal.SIGKILL)

    def start_wrapper(self, ready):
        return self.start(FORKING_WRAPPER.format(child=self.child_file), ready=ready)

    def test_the_wrapper_leads_its_own_session(self):
        pid = self.start_wrapper(lambda _process: self.child())
        self.assertEqual((os.getsid(pid), os.getpgid(pid)), (pid, pid))

    def test_failed_start_kills_the_wrappers_child_too(self):
        def interrupt(_process):
            self.child()
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.start_wrapper(interrupt)
        self.assertTrue(wait_until_gone(self.child()))

    def test_poweroff_kills_the_wrappers_child_too(self):
        self.start_wrapper(lambda _process: self.child())
        with patch("lobstervm.machine.POWEROFF_GRACE_S", 0.3):
            self.machine.poweroff()
        self.assertTrue(wait_until_gone(self.child()))


@unittest.skipUnless(hasattr(os, "killpg"), "POSIX process groups")
class TestForeignGroups(unittest.TestCase):
    def test_a_process_outside_its_own_group_is_killed_alone(self):
        with patch.object(os, "getpgid", return_value=999), \
                patch.object(os, "kill") as kill, patch.object(os, "killpg") as killpg:
            procctl.force_kill(42)
        kill.assert_called_once_with(42, signal.SIGKILL)
        killpg.assert_not_called()

    def test_our_own_group_is_never_signalled(self):
        own = os.getpgrp()
        with patch.object(os, "kill"), patch.object(os, "killpg") as killpg:
            procctl.force_kill(own)
        killpg.assert_not_called()


class TestWindowsJob(unittest.TestCase):
    def kernel(self):
        kernel32 = MagicMock()
        kernel32.CreateJobObjectW.return_value = 11
        kernel32.OpenJobObjectW.return_value = 12
        return kernel32

    def on_windows(self, kernel32):
        return patch.multiple(procctl, host_os=lambda: "windows", _kernel32=lambda: kernel32)

    def test_a_started_process_is_put_in_a_job_that_outlives_the_launcher(self):
        kernel32 = self.kernel()
        process = MagicMock(pid=42, _handle=5)
        with self.on_windows(kernel32):
            procctl.adopt(process)
        kernel32.AssignProcessToJobObject.assert_called_once()
        kernel32.DuplicateHandle.assert_called_once()  # the child keeps the job's name alive
        kernel32.SetInformationJobObject.assert_not_called()  # no kill-on-close

    def test_force_kill_terminates_the_job_by_name(self):
        kernel32 = self.kernel()
        with self.on_windows(kernel32):
            procctl.force_kill(42)
        self.assertEqual(kernel32.OpenJobObjectW.call_args.args[2], "lobstervm-job-42")
        kernel32.TerminateJobObject.assert_called_once()


class TestWindowsDeclarations(unittest.TestCase):
    def test_every_kernel32_call_has_declared_types(self):
        source = Path(procctl.__file__).read_text(encoding="utf-8")
        used = set(re.findall(r"kernel32\.([A-Z]\w+)", source))
        library = MagicMock()
        procctl._declare(library)
        self.assertEqual(used, set(procctl.signatures()))
        for name, (arguments, result) in procctl.signatures().items():
            with self.subTest(name=name):
                self.assertEqual(getattr(library, name).argtypes, arguments)
                self.assertEqual(getattr(library, name).restype, result)

    def test_a_failed_job_object_is_reported(self):
        for failing in ("CreateJobObjectW", "AssignProcessToJobObject", "DuplicateHandle"):
            kernel32 = MagicMock()
            getattr(kernel32, failing).return_value = 0
            errors = io.StringIO()
            with self.subTest(call=failing), contextlib.redirect_stderr(errors), \
                    patch.multiple(procctl, host_os=lambda: "windows",
                                   _kernel32=lambda: kernel32):
                procctl.adopt(MagicMock(pid=42, _handle=5))
                self.assertIn(failing, errors.getvalue())


@unittest.skipUnless(sys.platform.startswith("win"), "Windows job objects")
class TestRealWindowsJob(unittest.TestCase):
    CHILD = ("import subprocess, sys, time; sys.stdin.readline(); "
             "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
             "print(p.pid, flush=True); time.sleep(60)")

    def test_force_kill_ends_child_and_grandchild(self):
        child = subprocess.Popen([sys.executable, "-c", self.CHILD],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 **procctl.detach_options(headless=True))
        self.addCleanup(child.kill)
        procctl.adopt(child)
        child.stdin.write(b"go\n")
        child.stdin.flush()
        grandchild = int(child.stdout.readline())
        self.addCleanup(procctl.force_kill, grandchild)
        self.assertTrue(procctl.is_alive(grandchild))
        procctl.force_kill(child.pid)
        child.wait(timeout=10)
        deadline = time.monotonic() + 10
        while procctl.is_alive(grandchild) and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertFalse(procctl.is_alive(grandchild))


class TestDeferredSignals(unittest.TestCase):
    def setUp(self):
        for number in (signal.SIGINT, signal.SIGTERM):
            self.addCleanup(signal.signal, number, signal.getsignal(number))

    def test_a_raising_handler_does_not_swallow_the_next_signal(self):
        delivered = []

        def raising(*_):
            raise KeyboardInterrupt

        signal.signal(signal.SIGINT, raising)
        signal.signal(signal.SIGTERM, lambda *_: delivered.append("TERM"))
        with self.assertRaises(KeyboardInterrupt), procctl.deferred_signals():
            signal.raise_signal(signal.SIGINT)
            signal.raise_signal(signal.SIGTERM)
        self.assertEqual(delivered, ["TERM"])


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
