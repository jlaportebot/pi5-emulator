#!/usr/bin/env python3
"""Image VMs from ``create`` to ``stop``, with a stand-in for QEMU."""
import contextlib
import io
import json
import lzma
import os
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from fw_stubs import TempCase
from pi_stubs import pi_image

from lobstervm import accel, cli, console, images, imagevm, supervise
from lobstervm.channel import Endpoint
from lobstervm.config import VmConfig, VmError, VmStore
from lobstervm.firmware.blockio import open_disk
from lobstervm.firmware.partitions import boot_volume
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
        with mock.patch("lobstervm.accel.kvm_unavailable_reason", return_value="no device"), \
                mock.patch("lobstervm.accel.kvm_permission_hint", return_value=""):
            accelerator, notice = imagevm.choose_accel("auto")
        self.assertEqual(accelerator, "tcg")
        self.assertRegex(notice, "slower.*no device")

    def test_the_kvm_permission_hint_only_when_the_device_is_there(self):
        def hint(exists=True, access=False, platform="linux", machine="aarch64"):
            return accel.kvm_permission_hint(platform, machine, lambda _: access,
                                             lambda _: exists)

        self.assertRegex(hint(), r"much slower.*sudo usermod -aG kvm \$USER.*log out")
        for quiet in (hint(exists=False), hint(access=True), hint(platform="darwin"),
                      hint(machine="x86_64")):
            self.assertEqual(quiet, "")
        with mock.patch("lobstervm.accel.kvm_permission_hint", return_value="HINT"), \
                mock.patch("lobstervm.accel.kvm_unavailable_reason", return_value="no"):
            self.assertEqual(imagevm.choose_accel("auto"), ("tcg", "HINT"))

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
        self.assertIn("-append root=x -drive", text)
        self.assertEqual(imagevm.guest_options("kvm", now=1.5), "systemd.clock_usec=1500000")
        self.assertIn("default_timeout_start_sec=600", imagevm.guest_options("tcg"))

    def test_config_refuses_lobster_options(self):
        for field in ("kernel", "shared_folder", "host_compile_libc"):
            config = VmConfig(name="v", guest="image", base="x.img", **{field: "/tmp"})
            with self.assertRaisesRegex(VmError, "only LobsterOS"):
                config.validate()
        with self.assertRaises(VmError):
            VmConfig(name="v", guest="image", base="../x.img").validate()
        with self.assertRaises(VmError):
            VmConfig(name="v", accel="auto").validate()

    def test_only_systemds_own_two_lines_count_as_a_freeze(self):
        real = (b"x\r\n[  255.005575] systemd[1]: Failed to fork off sandboxing environment "
                b"for executing generators: Protocol error\r\n"
                b"[  255.751553] systemd[1]: Freezing execution.\r\n")
        self.assertTrue(supervise.FROZEN.search(real))
        for text in (b"Freezing execution\n", b"systemd[1]: Freezing execution.\n",
                     b"[ 1.0] systemd[1]: Freezing execution.\n",
                     real.replace(b"[  255.751553] ", b"echo ")):
            self.assertFalse(supervise.FROZEN.search(text), text)

    def test_what_is_done_about_a_freeze(self):
        def verdict(accelerator="tcg", login=False, restarts=0):
            return supervise.freeze_verdict(accelerator, login, restarts, "v")[0]

        self.assertEqual([verdict(), verdict(restarts=1), verdict(restarts=2)],
                         ["restart", "restart", "give up"])
        self.assertEqual(verdict("kvm"), "report")
        self.assertEqual(verdict(login=True), "report")

    def test_reboots_without_a_login_are_a_loop_even_when_boots_are_slow(self):
        loop = supervise.BootLoop()
        # Under software emulation each turn takes minutes, not seconds.
        verdicts = [loop.rebooted(False, now) for now in range(0, 5 * 400, 400)]
        self.assertEqual(verdicts, [False] * 4 + [True])
        loop = supervise.BootLoop()
        for now in (0, 1, 2, 3):
            loop.rebooted(False, now)
        self.assertFalse(loop.rebooted(True, 4))  # a login starts the count again
        self.assertFalse(loop.rebooted(False, 5))
        loop = supervise.BootLoop()
        hours = [loop.rebooted(False, hour * 3600) for hour in range(8)]
        self.assertNotIn(True, hours)

    def test_a_login_is_told_from_the_login_line_not_from_a_prompt(self):
        def login(after, typed=b"ann"):
            text = b"kali login: " + typed + b"\nPassword: \n" + after
            return supervise.logged_in_as(text, "ann")

        self.assertTrue(login(b"Linux kali 6.12\n"))
        self.assertTrue(login(b"[  9.1] usb 1-1: new\n[  OK  ] Started x.\n\xe2\x94\x94$ "))
        for after in (b"", b"\n", b"Login inc", b"\nLogin incorrect\nkali login: ",
                      b"Login timed out after 60 seconds.\n", b"[  9.1] usb 1-1: new\n"):
            self.assertFalse(login(after), after)
        self.assertFalse(login(b"Linux kali\n", typed=b"kali"))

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
            "FAKE_QEMU_ARGV": str(self.argv_log),
            "FAKE_NEW_DISK": str(self.tmp / "broken.qcow2")})]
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

    def test_the_password_is_typed_only_at_sudos_own_waiting_prompt(self):
        os.environ["FAKE_SUDO_PASSWORD"] = "1"
        self.create()

        def slow_typist(_user):
            time.sleep(1.5)
            return "secret"

        for how in ("timeout", "echo"):
            with self.subTest(how=how), mock.patch.dict(os.environ, {"FAKE_SUDO_GONE": how}), \
                    mock.patch("lobstervm.cli._sudo_password", slow_typist), \
                    mock.patch.object(imagevm, "ECHO_WAIT_S", 1.0):
                self.assertEqual(self.lobstervm("start", "pi")[0], 0)
                machine = Machine("pi")
                self.addCleanup(machine.poweroff)
                machine.wait_serial(b"login: ", 30)
                machine.type_serial("ann\r")
                machine.wait_serial(b"$ ", 30)
                status, text = self.lobstervm("stop", "pi")
                self.assertEqual(status, 1, text)
                self.assertRegex(text, "password was not typed.*lobstervm console pi")
                self.assertNotIn(b"secret", machine.serial_bytes())
                self.assertTrue(machine.is_running())
                machine.poweroff()

    def boot_text(self, name):
        store = VmStore()
        disk = open_disk(store.disk_path("pi"), "qcow2",
                         store.base_image_path(store.load("pi")))
        try:
            volume = boot_volume(disk)
            return volume.read(name, 4096).decode() if volume.exists(name) else None
        finally:
            disk.close()

    def test_the_password_hash_leaves_the_boot_partition_after_the_first_login(self):
        os.environ["FAKE_ZSH_LOGIN"] = "1"
        self.image.write_bytes(lzma.compress(pi_image(
            issue=None, user_data=b"#cloud-config\nruncmd:\n  - true\n")))
        self.create()
        self.assertIn('passwd: "$6$', self.boot_text("user-data"))
        self.assertEqual(self.lobstervm("start", "pi")[0], 0)
        machine = Machine("pi")
        self.addCleanup(machine.poweroff)
        machine.wait_serial(b"login: ", 30)
        machine.type_serial("ann\r")
        machine.wait_serial(b"Password: ", 30)
        machine.type_serial("wrong\r")
        machine.wait_serial(b"incorrect", 30)
        self.assertEqual(self.lobstervm("stop", "pi", "--force")[0], 0)
        self.assertIn("$6$", self.boot_text("user-data"))  # nobody has logged in
        text = self.lobstervm("status", "pi")[1]
        self.assertRegex(text, "password hash .* still on the .*boot partition.*passwd:")
        self.assertEqual(self.lobstervm("start", "pi")[0], 0)
        machine.wait_serial(b"login: ", 30)
        machine.type_serial("ann\r")
        machine.wait_serial(b"Password: ", 30)
        machine.type_serial("secret\r")
        machine.wait_serial(b"$ ", 30)
        self.assertEqual(self.lobstervm("stop", "pi")[0], 0)
        text = self.boot_text("user-data")
        self.assertNotIn("$6$", text)
        self.assertIn("name: ann", text)
        self.assertIn("  - true", text)
        self.assertNotIn("password hash", self.lobstervm("status", "pi")[1])

    def test_an_older_lobstervm_refuses_the_vm_instead_of_overwriting_it(self):
        repository = Path(__file__).resolve().parent.parent
        archive = subprocess.run(["git", "-C", str(repository), "archive", "c4d9807",
                                  "lobstervm"], capture_output=True)
        if archive.returncode:
            self.skipTest("the older lobstervm is not in this checkout")
        old = self.tmp / "old"
        old.mkdir()
        subprocess.run(["tar", "x", "-C", str(old)], input=archive.stdout, check=True)
        self.create()
        folder = self.tmp / "home/pi"
        disk, settings = folder / "image.qcow2", folder / "vm.json"
        before = disk.read_bytes(), settings.read_bytes()
        for args in (("factory-reset", "pi"), ("start", "pi", "--headless"), ("create", "pi"),
                     ("modify", "pi", "--memory", "2"), ("modify", "pi", "--accel", "tcg"),
                     ("disk", "resize", "pi", "1M")):
            with self.subTest(args=args):
                ran = subprocess.run([sys.executable, "-m", "lobstervm", *args], cwd=old,
                                     capture_output=True, text=True, timeout=120)
                self.assertNotEqual(ran.returncode, 0, ran.stdout)
                self.assertEqual((disk.read_bytes(), settings.read_bytes()), before)
        config = VmStore().load("pi")
        self.assertEqual((config.accel, config.resolution), ("tcg", "1920x1080"))

    def start_freezing(self, boots, *args):
        self.create()
        patch = mock.patch.dict(os.environ, {"FAKE_FREEZE_BOOTS": str(boots),
                                             "LOBSTERVM_FREEZE_POLL": "0.1"})
        patch.start()
        self.addCleanup(patch.stop)
        status, text = self.lobstervm("start", "pi", *args)
        machine = Machine("pi")
        self.addCleanup(machine.poweroff)
        return status, text, machine

    def test_a_startup_that_times_out_is_started_again_and_said_so(self):
        status, text, machine = self.start_freezing(1, "--wait")
        self.assertEqual(status, 0, text)
        line = ("the guest's startup timed out because this computer is slow or busy; "
                "starting it again, 1 of 2")
        self.assertIn(line, text)
        self.assertEqual(len(self.boots()), 2)
        self.assertIn(line, self.lobstervm("status", "pi")[1])
        self.assertIn(line, machine.qemu_log_path.read_text())
        self.assertIn(line.encode(), console.Notices(machine).new())

    def test_it_gives_up_after_two_restarts_and_says_what_to_do(self):
        _, _, machine = self.start_freezing(9)
        self.until(lambda: not machine.is_running(), "still running")
        self.assertEqual(len(self.boots()), 3)
        text = self.lobstervm("status", "pi")[1]
        self.assertIn("pi: stopped", text)
        self.assertRegex(text, "1 of 2\n.*2 of 2\n.*Close other programs.*--cpus 2")

    def test_never_after_a_login_prompt(self):
        _, _, machine = self.start_freezing(0)
        machine.wait_serial(b"login: ", 30)
        machine.type_serial("freeze\r")
        self.until(machine.notices, "no notice")
        self.assertRegex(machine.notices()[0], "not starting it again.*--force")
        time.sleep(0.5)
        self.assertEqual(len(self.boots()), 1)
        self.assertTrue(machine.is_running())

    def test_what_is_added_to_the_command_line_is_shown_and_can_be_left_out(self):
        self.create()
        for args, added in ((("--cpus", "2"), " systemd.default_device_timeout_sec=600 "
                             "systemd.default_timeout_start_sec=600 maxcpus=2"),
                            (("--no-tuning",), "")):
            self.assertEqual(self.lobstervm("start", "pi", *args)[0], 0)
            text = self.lobstervm("status", "pi", "--verbose")[1]
            self.assertRegex(text, rf"added to the guest's command line: "
                                   rf"systemd\.clock_usec=\d+{added}\n")
            self.lobstervm("stop", "pi", "--force")
        first, second = (" ".join(boot) for boot in self.boots())
        self.assertIn("maxcpus=2", first)
        self.assertNotIn("systemd.default", second)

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

    def started(self):
        self.create()
        self.assertEqual(self.lobstervm("start", "pi")[0], 0)
        machine = Machine("pi")
        self.addCleanup(machine.poweroff)
        machine.wait_serial(b"login: ", 30)
        return machine

    def assert_told(self, machine, words):
        """``status``, ``list``, ``console`` and the next ``start`` say ``words``."""
        self.until(lambda: not machine.is_running(), "still running")
        for command in ("status", "list", "console", "start"):
            text = self.lobstervm(command, *([] if command == "list" else ["pi"]))[1]
            self.assertRegex(text, words, command)
            self.assertIn(str(machine.qemu_log_path), text, command)

    def test_a_crash_of_qemu_is_told(self):
        machine = self.started()
        machine.type_serial("crash\r")
        self.assert_told(machine, "ended unexpectedly.*exit status 3")

    def test_a_killed_supervisor_is_told(self):
        machine = self.started()
        os.kill(machine.pid(), 9)
        self.assert_told(machine, "ended without saying why")

    def test_a_boot_partition_broken_at_a_reboot_is_told(self):
        machine = self.started()
        self.broken_disk()
        machine.type_serial("breakboot\r")
        self.until(lambda: not machine.is_running(), "still running")
        text = self.lobstervm("status", "pi")[1]
        self.assertIn("gone.img", text)
        self.assertIn(str(machine.qemu_log_path), text)

    def broken_disk(self):
        """A standalone card whose config.txt asks for a kernel that is not there."""
        raw, card = self.tmp / "broken.img", self.tmp / "broken.qcow2"
        raw.write_bytes(pi_image(config=b"kernel=gone.img\n"))
        subprocess.run(["qemu-img", "convert", "-O", "qcow2", str(raw), str(card)], check=True)

    def test_damaged_boot_files_and_the_last_set_that_worked(self):
        machine = self.started()
        self.broken_disk()
        machine.type_serial("breakboot\r")
        self.until(lambda: not machine.is_running(), "still running")
        status, text = self.lobstervm("start", "pi")
        self.assertEqual(status, 1)
        self.assertIn("config.txt asks for kernel gone.img, which is not on the boot "
                      "partition", text)
        self.assertIn("lobstervm start pi --last-good", text)
        self.assertNotIn("QEMU exited", text)
        self.assertEqual(len(self.boots()), 1)  # not automatic
        status, text = self.lobstervm("start", "pi", "--last-good")
        self.assertEqual(status, 0, text)
        boot = self.boots()[-1]
        kernel = Path(boot[boot.index("-kernel") + 1])
        self.assertEqual((kernel.parent.name, kernel.read_bytes()), ("last-good", b"K2712"))
        machine.wait_serial(b"login: ", 30)
        machine.type_serial("sudo reboot\r")  # once: the card is read again
        self.until(lambda: not machine.is_running(), "still running")
        self.assertIn("gone.img", machine.notices()[-1])

    def test_last_good_needs_a_boot_that_worked(self):
        self.create()
        status, text = self.lobstervm("start", "pi", "--last-good")
        self.assertEqual(status, 1)
        self.assertIn("no boot files that worked", text)

    def test_a_qmp_failure_stops_qemu_and_is_told(self):
        self.create()
        for how, words in (("drop", "control connection"), ("absent", "did not open")):
            with self.subTest(how=how), mock.patch.dict(os.environ, {
                    "FAKE_QMP": how, "LOBSTERVM_QMP_TIMEOUT": "3"}):
                self.lobstervm("start", "pi")
                machine = Machine("pi")
                self.addCleanup(machine.poweroff)
                self.until(lambda: not machine.is_running(), "still running")
                text = self.lobstervm("status", "pi")[1]
                self.assertRegex(text, f"lost the control of QEMU.*{words}.*stopped")

    def test_a_normal_power_off_leaves_no_notice(self):
        machine = self.started()
        machine.type_serial("ann\r")
        machine.wait_serial(b"$ ", 30)
        self.assertEqual(self.lobstervm("stop", "pi")[0], 0)
        self.assertEqual(machine.notices(), [])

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

    def test_the_name_is_claimed_before_the_import(self):
        real, second = images.import_image, []

        def import_while_another_create_runs(*args, **kwargs):
            if not second:
                second.append(None)
                second[0] = self.lobstervm("create", "pi", "--image", str(self.image),
                                           "--no-setup")
                second.append(self.lobstervm("create", "pi"))
            return real(*args, **kwargs)

        with mock.patch("lobstervm.images.import_image", import_while_another_create_runs):
            self.create("--hostname", "first")
        for status, text in second:
            self.assertEqual(status, 1, text)
            self.assertIn("another `create` of this name is running", text)
        self.assertEqual(VmStore().load("pi").guest, "image")
        disk = VmStore().disk_path("pi").read_bytes()
        status, text = self.lobstervm("create", "pi", "--image", str(self.image), "--no-setup")
        self.assertIn("already exists", text)
        self.assertEqual(VmStore().disk_path("pi").read_bytes(), disk)

    def test_a_failed_create_removes_only_its_own_claim(self):
        other = self.tmp / "home/pi"
        other.mkdir(parents=True)
        (other / "keep").write_text("mine")
        status, text = self.lobstervm("create", "pi", "--image", str(self.image), "--no-setup")
        self.assertEqual(status, 1)
        self.assertIn(str(other), text)
        self.assertEqual((other / "keep").read_text(), "mine")

    def imported(self):
        base = self.tmp / "home/base"
        return list(base.iterdir()) if base.is_dir() else []

    def test_a_missing_password_ends_create_at_once_with_nothing_imported(self):
        began = time.monotonic()
        status, text = self.lobstervm("create", "pi", "--image", str(self.image))
        self.assertLess(time.monotonic() - began, 1.0)
        self.assertEqual(status, 1)
        self.assertRegex(text, "no password.*--no-setup")
        self.assertEqual(self.imported(), [])
        self.assertFalse((self.tmp / "home/pi").exists())

    def test_everything_is_checked_before_the_import(self):
        for args, words in (
                (("bad/name",), "invalid VM name"),
                (("pi", "--hostname", "no_good"), "invalid host name"),
                (("pi", "--user", "Root"), "invalid user name"),
                (("pi", "--size", "1M"), "smaller than the image")):
            with self.subTest(args=args), mock.patch(
                    "lobstervm.images.import_image", side_effect=AssertionError("imported")):
                status, text = self.lobstervm("create", *args, "--image", str(self.image),
                                              stdin="secret\n")
                self.assertEqual(status, 1, text)
                self.assertIn(words, text)
        full = mock.Mock(free=0)
        with mock.patch("shutil.disk_usage", return_value=full), mock.patch(
                "lobstervm.images.import_image", side_effect=AssertionError("imported")):
            self.assertIn("not enough disk space", self.lobstervm(
                "create", "pi", "--image", str(self.image), stdin="secret\n")[1])
        text = self.create()
        self.assertLess(text.index("no network adapter"), text.index("the image is"))

    def test_settings_an_image_cannot_take_are_reported_not_fatal(self):
        self.image.write_bytes(lzma.compress(pi_image(issue=None, user_data=None)))
        text = self.create("--hostname", "box")
        self.assertIn("the account and --hostname are not used", text)
        self.assertIn("--no-setup", text)

    def test_an_image_with_its_own_account_is_named(self):
        self.image.write_bytes(lzma.compress(pi_image(
            issue=None, user_data=b"#cloud-config\nusers:\n  - default\n")))
        text = self.create()
        self.assertRegex(text, "has an account of its own.*--no-setup")

    def test_create_start_and_status_each_give_the_kvm_command_once(self):
        with mock.patch("lobstervm.accel.kvm_permission_hint", return_value="KVM-HINT"), \
                mock.patch("lobstervm.accel.kvm_unavailable_reason", return_value="no"):
            status, text = self.lobstervm("create", "pi", "--image", str(self.image),
                                          "--no-setup")
            self.assertEqual((status, text.count("KVM-HINT")), (0, 1), text)
            status, text = self.lobstervm("start", "pi")
            self.addCleanup(Machine("pi").poweroff)
            self.assertEqual((status, text.count("KVM-HINT")), (0, 1), text)
            self.assertEqual(self.lobstervm("status", "pi")[1].count("KVM-HINT"), 1)

    @unittest.skipUnless(os.name == "posix", "POSIX terminal")
    def test_one_console_stays_through_three_reboots_and_drops_what_was_typed(self):
        import pty

        os.environ.update(FAKE_SHUTDOWN_S="0.5", FAKE_REBOOT_GAP_S="2")
        machine = self.started()
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        console_process = subprocess.Popen(
            [sys.executable, "-m", "lobstervm", "console", "pi"], stdin=slave, stdout=slave,
            stderr=slave, cwd=Path(__file__).resolve().parent.parent)
        self.addCleanup(console_process.kill)
        shown = bytearray()

        def see(words, since=0):
            deadline = time.monotonic() + 30
            while words not in shown[since:]:
                self.assertLess(time.monotonic(), deadline, (words, bytes(shown[-600:])))
                if select.select([master], [], [], 0.1)[0]:
                    shown.extend(os.read(master, 1000))

        see(b"login: ")
        time.sleep(1)  # the console is in raw mode from its connection on
        for turn in range(3):
            since = len(shown)
            os.write(master, b"sudo reboot\r")
            time.sleep(0.2)
            os.write(master, b"unread")  # QEMU ends with this in its socket
            see(b"is not sent", since)
            os.write(master, b"hunter2\r")  # a password, with nobody there to ask
            see(b"connected again", since)
            # The new guest runs: what is typed before that is not echoed.
            self.until(lambda: machine.serial_bytes().count(b"login: ") >= turn + 2,
                       "no new login prompt")
            os.write(master, b"after%d\r" % turn)
            see(b"after%d" % turn, since)
        os.write(master, b"\x1d")
        see(b"is still running.")  # the whole of the last line
        self.assertEqual(console_process.wait(timeout=30), 0)
        self.assertNotIn(b"Traceback", shown)
        self.assertNotIn(b"hunter2", machine.serial_bytes())
        self.assertEqual(len(self.boots()), 4)

    def test_a_closed_terminal_during_the_import_keeps_nothing(self):
        def hang_up(*args, **kwargs):
            os.kill(os.getpid(), signal.SIGHUP)
            time.sleep(5)

        def not_handled(*_):
            raise AssertionError("SIGHUP was not handled by create")

        previous = signal.signal(signal.SIGHUP, not_handled)
        self.addCleanup(signal.signal, signal.SIGHUP, previous)
        with mock.patch("lobstervm.images.import_image", hang_up):
            status, text = self.lobstervm("create", "pi", "--image", str(self.image),
                                          "--no-setup")
        self.assertEqual(status, 1)
        self.assertIn("cancelled", text)
        self.assertFalse((self.tmp / "home/pi").exists())

    def claimed_by(self, pid):
        folder = self.tmp / "home/pi"
        folder.mkdir(parents=True)
        (folder / "creating").write_text(f"{pid}\n")
        (folder / "half-made").write_text("x")
        return folder

    def test_a_claim_whose_process_is_gone_is_taken_over(self):
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait()
        for args in (("--image", str(self.image), "--no-setup"), ()):
            with self.subTest(args=args):
                folder = self.claimed_by(gone.pid)
                status, text = self.lobstervm("create", "pi", *args)
                if args:
                    self.assertEqual(status, 0, text)
                self.assertNotIn("is running", text)
                self.assertFalse((folder / "half-made").exists())
                self.assertFalse((folder / "creating").exists())
                shutil.rmtree(folder, ignore_errors=True)  # no LobsterOS disk here
        folder = self.claimed_by(gone.pid)
        (folder / f"takeover-{gone.pid}").touch()  # another create is taking it over
        status, text = self.lobstervm("create", "pi", "--image", str(self.image),
                                      "--no-setup")
        self.assertEqual(status, 1)
        self.assertTrue((folder / "half-made").exists())

    def test_force_stop_while_the_firmware_is_read_acts_at_once(self):
        self.create()
        hooks = self.tmp / "hooks"
        hooks.mkdir()
        (hooks / "sitecustomize.py").write_text(
            "import sys, time\nimport lobstervm.firmware as firmware\n\n\n"
            "def slow(*args, **kwargs):\n"
            "    print('reading the firmware', file=sys.stderr, flush=True)\n"
            "    time.sleep(600)\n\n\nfirmware.plan_boot = slow\n")
        package = str(Path(__file__).resolve().parent.parent)
        env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(hooks), package]))
        starting = subprocess.Popen([sys.executable, "-m", "lobstervm", "start", "pi"],
                                    env=env, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
        self.addCleanup(starting.wait, 30)
        self.addCleanup(starting.kill)
        machine = Machine("pi")
        self.until(lambda: machine.qemu_log_path.is_file() and
                   "reading the firmware" in machine.qemu_log_path.read_text(), "no read")
        self.addCleanup(machine.poweroff)
        began = time.monotonic()
        status, text = self.lobstervm("stop", "pi", "--force")
        self.assertLess(time.monotonic() - began, 15)
        self.assertEqual(status, 0, text)
        self.assertFalse(machine.is_running())

    def start_under_kvm(self, fake=""):
        """Start a VM whose supervisor believes this host has KVM."""
        hooks = self.tmp / "kvm-hooks"
        hooks.mkdir(exist_ok=True)
        (hooks / "sitecustomize.py").write_text(
            "import lobstervm.accel as accel\n"
            "accel.kvm_unavailable_reason = lambda *args, **kwargs: None\n")
        patch = mock.patch.dict(os.environ, {"PYTHONPATH": str(hooks), "FAKE_KVM": fake})
        patch.start()
        self.addCleanup(patch.stop)
        hint = mock.patch("lobstervm.accel.kvm_permission_hint", return_value="")
        hint.start()  # this host's own lack of KVM is not what is tested
        self.addCleanup(hint.stop)
        self.create("--accel", "auto")
        self.lobstervm("start", "pi")
        machine = Machine("pi")
        self.addCleanup(machine.poweroff)
        return machine

    def accelerators(self):
        return ["kvm" if "kvm" in boot else "tcg" for boot in self.boots()]

    def assert_ended_without_a_restart(self, machine, words):
        self.until(lambda: not machine.is_running(), "still running")
        text = self.lobstervm("status", "pi")[1]
        self.assertRegex(text, words)
        self.assertNotIn("software", text)
        self.assertEqual(self.accelerators(), ["kvm"])

    def test_a_qemu_killed_before_the_guest_wrote_is_not_restarted(self):
        machine = self.start_under_kvm("killed")
        self.assert_ended_without_a_restart(machine, "ended unexpectedly.*signal 9")

    def test_a_qemu_killed_later_is_not_restarted(self):
        machine = self.start_under_kvm()
        machine.wait_serial(b"login: ", 30)
        machine.type_serial("sigkill\r")
        self.assert_ended_without_a_restart(machine, "ended unexpectedly.*signal 9")

    def test_an_error_later_on_is_not_taken_for_a_missing_kvm(self):
        machine = self.start_under_kvm()
        machine.wait_serial(b"login: ", 30)
        machine.type_serial("kvmfail\r")
        self.assert_ended_without_a_restart(machine, "ended unexpectedly.*exit status 1")

    def test_kvm_that_does_not_start_is_told_and_software_is_used(self):
        machine = self.start_under_kvm("refuse")
        machine.wait_serial(b"login: ", 30)
        self.assertEqual(self.accelerators(), ["kvm", "tcg"])
        text = self.lobstervm("status", "pi")[1]
        self.assertRegex(text, "runs in software.*because KVM did not start.*Could not access KVM kernel module")

    def test_after_one_good_boot_there_is_no_fallback(self):
        machine = self.start_under_kvm("refuse-later")
        machine.wait_serial(b"login: ", 30)
        machine.type_serial("sudo reboot\r")
        self.until(lambda: not machine.is_running(), "still running")
        self.assertEqual(self.accelerators(), ["kvm", "kvm"])
        self.assertRegex(self.lobstervm("status", "pi")[1], "ended unexpectedly")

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


class RudeServer:
    """Like a QEMU that exits: closes with a reset while input is still unread."""

    def __init__(self, test, greeting=b""):
        self.greeting, self.closed = greeting, threading.Event()
        self.server = socket.create_server(("127.0.0.1", 0))
        self.port = self.server.getsockname()[1]
        test.addCleanup(self.server.close)
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        with contextlib.suppress(OSError):
            while True:
                client, _ = self.server.accept()
                client.sendall(self.greeting)
                select.select([client], [], [], 5)  # input is there, and stays unread
                client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                                  struct.pack("ii", 1, 0))
                client.close()
                self.closed.set()

    def connect(self):
        return socket.create_connection(("127.0.0.1", self.port), 5)


class ResetTest(unittest.TestCase):
    """A reset connection is a closed one, for every user of a QEMU socket."""

    def reset_socket(self):
        server = RudeServer(self)
        sock = server.connect()
        self.addCleanup(sock.close)
        sock.sendall(b"x")
        self.assertTrue(server.closed.wait(5))
        time.sleep(0.05)
        return sock

    @unittest.skipUnless(os.name == "posix", "POSIX terminal")
    def test_the_console_takes_a_reset_for_closed(self):
        for turn in range(5):
            for typed in (b"", b"ls\r"):
                with self.subTest(turn=turn, typed=typed):
                    sock = self.reset_socket()
                    input_read, input_write = os.pipe()
                    output_read, output_write = os.pipe()
                    os.write(input_write, typed)
                    if typed:  # the send fails first
                        with mock.patch("select.select",
                                        return_value=([input_read], [], [])):
                            result = console.pump_posix(sock, input_read, output_write)
                    else:  # the read does
                        result = console.pump_posix(sock, input_read, output_write)
                    for fd in (input_read, input_write, output_read, output_write):
                        os.close(fd)
                    self.assertEqual(result, console.CLOSED)

    def test_the_windows_console_takes_a_broken_send_for_closed(self):
        sock = mock.Mock()
        sock.recv.side_effect = lambda _: time.sleep(5) or b""
        sock.sendall.side_effect = ConnectionResetError
        keys = mock.Mock(kbhit=lambda: True, getwch=lambda: "a")
        with mock.patch.dict(sys.modules, {"msvcrt": keys}):
            self.assertEqual(console.pump_windows(sock, io.BytesIO(), console.Notices()),
                             console.CLOSED)

    def test_typing_and_the_monitor_report_it_instead_of_a_traceback(self):
        machine = object.__new__(Machine)
        machine.name = "pi"
        machine.is_running = lambda: True
        broken = mock.MagicMock()
        broken.__enter__.return_value = broken
        for error in (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
            broken.sendall.side_effect = error
            broken.recv.side_effect = error
            with mock.patch("lobstervm.channel.Endpoint.connect", return_value=broken):
                machine.serial = machine.monitor = mock.Mock(
                    locate=lambda: Endpoint(port=1))
                with self.assertRaisesRegex(VmError, "lost"):
                    machine.type_serial("secret\r")
                with self.assertRaisesRegex(VmError, "lost"):
                    machine.hmp("info status")

    def test_a_reset_of_qmp_does_not_cut_short_a_qemu_that_is_rebooting(self):
        supervisor = object.__new__(supervise.Supervisor)
        supervisor.process = mock.Mock(wait=mock.Mock(return_value=0))
        supervisor.qmp_failure = "the control connection failed: reset"
        self.assertEqual(supervisor._exit_status("guest-reset"), 0)
        supervisor.process.wait.assert_called_once_with(timeout=supervise.EXIT_GRACE_S)
        self.assertEqual(supervisor.qmp_failure, "")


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

    def terminal_after(self, body, stop_with=None):
        """What a terminal shows, and whether it is as before, after ``body``."""
        import pty
        import termios

        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        saved = termios.tcgetattr(slave)
        script = ("import os, time\nfrom lobstervm import console\n"
                  f"with console._terminal(0, 1):\n    os.write(1, b'ready')\n    {body}\n")
        process = subprocess.Popen(
            [sys.executable, "-c", script], stdin=slave, stdout=slave,
            stderr=subprocess.DEVNULL, cwd=Path(__file__).resolve().parent.parent)
        self.addCleanup(process.kill)
        shown = b""
        while b"ready" not in shown:
            shown += os.read(master, 100)
        if stop_with:
            process.send_signal(stop_with)
        # Read while waiting, as a terminal does: restoring waits for the output to
        # be taken (on macOS always, so a test that stops reading hangs there).
        deadline = time.monotonic() + 30
        while True:
            ended = process.poll() is not None
            if select.select([master], [], [], 0.1)[0]:
                shown += os.read(master, 1000)
            elif ended:
                break
            self.assertLess(time.monotonic(), deadline, "the console did not end")
        # macOS notes in PENDIN that input is to be typed again; it is not a mode.
        def modes(attributes):
            attributes[3] &= ~getattr(termios, "PENDIN", 0)
            return attributes

        return shown, modes(termios.tcgetattr(slave)) == modes(saved)

    def test_the_terminal_is_restored_however_the_console_ends(self):
        # In short sleeps, as the console waits: a signal that lands just before one
        # long sleep would only be seen at its end.
        wait = "any(time.sleep(0.1) for _ in range(600))"
        for body, number in ((wait, signal.SIGTERM),
                             (wait, signal.SIGHUP),
                             ("raise RuntimeError('boom')", None), ("pass", None)):
            with self.subTest(body=body, signal=number):
                shown, restored = self.terminal_after(body, number)
                self.assertTrue(restored)
                for mode in (b"?1047l", b"?1000l", b"?1003l", b"?1006l", b"?2004l", b"?25h"):
                    self.assertIn(b"\x1b[" + mode, shown)

    def test_end_of_the_vm(self):
        self.assertEqual(self.pump(b"", b"bye")[0], "closed")


if __name__ == "__main__":
    unittest.main()
