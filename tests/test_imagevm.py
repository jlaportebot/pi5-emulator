#!/usr/bin/env python3
"""Image VMs from ``create`` to ``stop``, with a stand-in for QEMU."""
import contextlib
import io
import json
import lzma
import os
import shutil
import socket
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from fw_stubs import TempCase
from pi_stubs import pi_image

from lobstervm import cli, console, imagevm, supervise
from lobstervm.config import VmConfig, VmError, VmStore
from lobstervm.machine import Machine

FAKE = Path(__file__).with_name("fake_qemu.py")


class PolicyTest(unittest.TestCase):
    def test_memory_is_a_quarter_of_the_host_at_most_4(self):
        for host, expected in ((4, 2), (8, 2), (15.6, 4), (16, 4), (128, 4)):
            self.assertEqual(imagevm.default_memory_gb(int(host * (1 << 30))), expected, host)

    def test_disk_sizes_are_powers_of_two_that_hold_the_image(self):
        image = 3 << 30
        self.assertEqual(imagevm.disk_size(None, image), 32 << 30)
        self.assertEqual(imagevm.disk_size("12G", image), 16 << 30)
        self.assertEqual(imagevm.disk_size(None, 40 << 30), 64 << 30)
        with self.assertRaisesRegex(VmError, "smaller than the image"):
            imagevm.disk_size("2G", image)
        with self.assertRaisesRegex(VmError, "at most"):
            imagevm.disk_size("3T", image)

    def test_kvm_when_usable_else_tcg_with_a_notice(self):
        with mock.patch("lobstervm.accel.kvm_unavailable_reason", return_value=None):
            self.assertEqual(imagevm.choose_accel("auto"), ("kvm", ""))
        with mock.patch("lobstervm.accel.kvm_unavailable_reason", return_value="no device"):
            accelerator, notice = imagevm.choose_accel("auto")
        self.assertEqual(accelerator, "tcg")
        self.assertRegex(notice, "slower.*no device")

    def test_qemu_command(self):
        config = VmConfig(name="v", guest="image", base="x.img", memory_gb=2)
        files = {"kernel": "k", "dtb": "d", "initramfs": "i"}
        command = imagevm.qemu_command("q", config, "a,b/disk", files, "root=x", "tcg", [])
        text = " ".join(command)
        self.assertIn("-M raspi5b-2g,lobster-compat=off -m 2G -accel tcg,thread=multi", text)
        self.assertIn("if=sd,format=qcow2,file=a,,b/disk,cache=writeback,"
                      "detect-zeroes=unmap,discard=unmap", text)
        self.assertIn("-no-reboot", command)
        # Paused until the supervisor listens: no event of the guest is lost.
        self.assertIn("-S", command)
        self.assertNotIn("-global", command)
        self.assertIn("root=x systemd.default_device_timeout_sec=600", text)
        kvm = imagevm.qemu_command("q", config, "disk", files, "root=x", "kvm", [])
        self.assertIn("root=x", kvm)

    def test_config_refuses_lobster_options(self):
        for field in ("kernel", "shared_folder", "host_compile_libc"):
            config = VmConfig(name="v", guest="image", base="x.img", **{field: "/tmp"})
            with self.assertRaisesRegex(VmError, "only LobsterOS"):
                config.validate()
        with self.assertRaises(VmError):
            VmConfig(name="v", guest="image", base="../x.img").validate()
        with self.assertRaises(VmError):
            VmConfig(name="v", accel="auto").validate()

    def test_shutdown_reason(self):
        lines = [b'{"QMP": {}}\n', b"junk\n",
                 b'{"event": "SHUTDOWN", "data": {"reason": "guest-reset"}}\n']
        self.assertEqual(supervise.shutdown_reason(lines), "guest-reset")
        self.assertEqual(supervise.shutdown_reason(lines[:2]), "")


@unittest.skipUnless(shutil.which("qemu-img") and os.name == "posix", "POSIX with qemu-img")
class LifecycleTest(TempCase):
    def setUp(self):
        super().setUp()
        self.argv_log = self.tmp / "argv"
        qemu = self.tmp / "qemu-system-fake"
        qemu.write_text(f"#!{sys.executable}\n" + FAKE.read_text())
        qemu.chmod(0o755)
        self.patches = [mock.patch.dict(os.environ, {
            "LOBSTER_QEMU": str(qemu), "LOBSTER_QEMU_IMG": shutil.which("qemu-img"),
            "LOBSTERVM_HOME": str(self.tmp / "home"),
            "LOBSTERVM_RUNTIME": str(self.tmp / "run"),
            "FAKE_QEMU_ARGV": str(self.argv_log)})]
        for patch in self.patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.image = self.tmp / "pi.img.xz"
        self.image.write_bytes(lzma.compress(pi_image()))

    def lobstervm(self, *args, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch("sys.stdin", io.StringIO(stdin)):
            status = cli.main(list(args))
        return status, out.getvalue() + err.getvalue()

    def create(self, *extra):
        status, text = self.lobstervm("create", "pi", "--image", str(self.image), "--user",
                                      "ann", "--accel", "tcg", *extra, stdin="secret\n")
        self.assertEqual(status, 0, text)
        return text

    def boots(self):
        return [json.loads(line) for line in self.argv_log.read_text().splitlines()]

    def until(self, condition, what):
        deadline = time.monotonic() + 30
        while not condition():
            self.assertLess(time.monotonic(), deadline, what)
            time.sleep(0.1)

    def test_create_start_reboot_and_stop(self):
        text = self.create("--size", "64M", "--hostname", "box")
        self.assertIn("no network adapter", text)
        self.assertNotIn("secret", text + (self.tmp / "home/pi/vm.json").read_text())
        status, text = self.lobstervm("start", "pi")
        self.assertEqual(status, 0, text)
        self.assertIn("first boot", text)
        machine = Machine("pi")
        self.addCleanup(machine.poweroff)
        self.assertEqual(machine.status(), "running")
        machine.wait_serial(b"login: ", 30)
        status, text = self.lobstervm("stop", "pi")
        self.assertEqual(status, 1)
        self.assertRegex(text, "nobody is logged in.*lobstervm console pi")
        self.assertTrue(machine.is_running())
        pid = machine.pid()
        machine.type_serial("ann\r")
        machine.wait_serial(b"$ ", 30)
        (self.tmp / "home/pi/boot/kernel").write_bytes(b"old")
        machine.type_serial("sudo reboot\r")
        self.until(lambda: len(self.boots()) == 2, "no second boot")
        self.until(lambda: machine.monitor.is_ready(), "monitor")
        self.assertEqual(machine.pid(), pid)
        self.assertEqual((self.tmp / "home/pi/boot/kernel").read_bytes(), b"K2712")
        machine.type_serial("ann\r")
        self.until(lambda: machine.serial_bytes().endswith(b"$ "), "shell")
        status, text = self.lobstervm("stop", "pi")
        self.assertEqual(status, 0, text)
        self.assertFalse(machine.is_running())
        self.assertEqual(len(self.boots()), 2)

    def test_stop_answers_sudo_with_the_password_from_the_user(self):
        os.environ["FAKE_SUDO_PASSWORD"] = "1"
        self.create()
        self.assertEqual(self.lobstervm("start", "pi")[0], 0)
        machine = Machine("pi")
        self.addCleanup(machine.poweroff)
        machine.wait_serial(b"login: ", 30)
        machine.type_serial("ann\r")
        machine.wait_serial(b"$ ", 30)
        status, text = self.lobstervm("stop", "pi", stdin="")
        self.assertEqual(status, 1)
        self.assertIn("asks for a password", text)
        self.until(lambda: machine.serial_bytes().endswith(b"$ "), "shell")
        status, text = self.lobstervm("stop", "pi", stdin="wrong\n")
        self.assertIn("refused", text)
        self.until(lambda: machine.serial_bytes().endswith(b"$ "), "shell")
        status, text = self.lobstervm("stop", "pi", stdin="secret\n")
        self.assertEqual(status, 0, text)
        self.assertFalse(machine.is_running())
        self.assertNotIn(b"secret", machine.serial_bytes())

    def test_a_frozen_guest_is_restarted_a_limited_number_of_times(self):
        self.create()
        with mock.patch.dict(os.environ, {"LOBSTERVM_FREEZE_POLL": "0.1"}):
            self.assertEqual(self.lobstervm("start", "pi")[0], 0)
        machine = Machine("pi")
        self.addCleanup(machine.poweroff)
        for boots in (2, 3):
            self.until(lambda: machine.monitor.is_ready(), "monitor")
            machine.type_serial("freeze\r")
            self.until(lambda: len(self.boots()) == boots, "not restarted")
        self.until(lambda: machine.monitor.is_ready(), "monitor")
        machine.type_serial("freeze\r")
        time.sleep(1)
        self.assertEqual(len(self.boots()), 3)
        self.assertTrue(machine.is_running())
        self.assertEqual(machine.serial_bytes().count(b"lobstervm: the guest froze"), 2)

    def test_force_stop_and_lobster_only_commands(self):
        self.create()
        self.assertEqual(self.lobstervm("start", "pi")[0], 0)
        machine = Machine("pi")
        self.addCleanup(machine.poweroff)
        for args in (("screenshot", "pi", "x.png"), ("factory-reset", "pi"),
                     ("shell", "pi", "ls"), ("modify", "pi", "--resolution", "800x600")):
            with self.subTest(args=args):
                self.assertEqual(self.lobstervm(*args)[0], 1)
        self.assertEqual(self.lobstervm("stop", "pi", "--force")[0], 0)
        self.assertFalse(machine.is_running())

    def test_a_firmware_failure_is_shown_by_start(self):
        self.create()
        VmStore().base_image_path(VmStore().load("pi")).unlink()
        status, text = self.lobstervm("start", "pi")
        self.assertEqual(status, 1)
        self.assertIn("base image", text)

    def test_a_failed_create_leaves_no_vm(self):
        with mock.patch("lobstervm.guestsetup.write_files", side_effect=KeyboardInterrupt):
            status, text = self.lobstervm("create", "pi", "--image", str(self.image),
                                          "--user", "ann", stdin="secret\n")
        self.assertEqual(status, 1)
        self.assertIn("cancelled", text)
        self.assertFalse((self.tmp / "home/pi").exists())

    def test_options_that_need_or_exclude_an_image(self):
        for args, message in (
                (("create", "v", "--user", "ann"), "only with --image"),
                (("create", "--image", "x"), "give the VM a name"),
                (("create", "v", "--image", "x", "--kernel", "k"), "only for LobsterOS"),
                (("create", "v", "--image", "x", "--no-setup", "--ssh"), "--no-setup")):
            with self.subTest(args=args):
                status, text = self.lobstervm(*args)
                self.assertEqual(status, 1)
                self.assertIn(message, text)


@unittest.skipUnless(os.name == "posix", "POSIX terminal")
class ConsoleTest(unittest.TestCase):
    def pump(self, typed, guest_says=b""):
        ours, guest = socket.socketpair()
        input_read, input_write = os.pipe()
        output_read, output_write = os.pipe()
        for resource in (ours, guest):
            self.addCleanup(resource.close)
        for fd in (input_read, output_read, output_write):
            self.addCleanup(os.close, fd)
        guest.sendall(guest_says)
        os.write(input_write, typed)
        os.close(input_write)
        if not typed:
            guest.shutdown(socket.SHUT_WR)
        with mock.patch.object(console, "DRAIN_S", 0.3):
            result = console.pump_posix(ours, input_read, output_write)
        ours.shutdown(socket.SHUT_WR)
        sent = b""
        while chunk := guest.recv(100):
            sent += chunk
        return result, sent

    def test_ctrl_bracket_leaves_and_is_not_sent(self):
        self.assertEqual(self.pump(b"ls\r\x1d"), ("detach", b"ls\r"))

    def test_ctrl_c_reaches_the_guest(self):
        self.assertEqual(self.pump(b"\x03\x1d"), ("detach", b"\x03"))

    def test_a_frozen_guest_is_explained(self):
        ours, guest = socket.socketpair()
        read, write = os.pipe()
        input_read, input_write = os.pipe()
        for resource in (ours, guest):
            self.addCleanup(resource.close)
        for fd in (read, write, input_read, input_write):
            self.addCleanup(os.close, fd)
        guest.sendall(b"systemd[1]: Freezing execution.\r\n")
        guest.shutdown(socket.SHUT_WR)
        console.pump_posix(ours, input_read, write)
        self.assertIn(b"lobstervm: the guest has stopped itself", os.read(read, 4096))

    def test_end_of_the_vm(self):
        self.assertEqual(self.pump(b"", b"bye")[0], "closed")


if __name__ == "__main__":
    unittest.main()
