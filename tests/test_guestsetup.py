#!/usr/bin/env python3
"""First-boot settings: what an image supports and what is written for it."""
import email
import re
import shutil
import subprocess
import unittest
from unittest import mock

from fw_stubs import TempCase
from pi_stubs import pi_image

from lobstervm import guestsetup
from lobstervm.config import VmError
from lobstervm.firmware.blockio import open_disk
from lobstervm.firmware.partitions import boot_volume

ACCOUNT = guestsetup.Settings(user="ann", password="pw")


class SetupCase(TempCase):
    def image(self, **kwargs):
        path = self.tmp / "base.img"
        path.write_bytes(pi_image(**kwargs))
        return path


class DetectTest(SetupCase):
    def test_methods(self):
        cases = ((dict(), "pios", True),
                 (dict(user_data=None), "pios", False),
                 (dict(issue=None), "cloud-init", True),
                 (dict(issue=None, user_data=None), "none", False),
                 (dict(issue=b"Kali\n", user_data=b"not cloud config"), "none", False))
        for kwargs, method, hostname in cases:
            with self.subTest(kwargs=kwargs):
                info = guestsetup.detect(self.image(**kwargs))
                self.assertEqual((info.method, info.takes_hostname), (method, hostname))


class CheckTest(unittest.TestCase):
    def test_bad_names_are_refused(self):
        for settings in (dict(user="root"), dict(user="Ann"), dict(user="a b"),
                         dict(user="a:b"), dict(hostname="-x"), dict(hostname="a_b"),
                         dict(hostname="a\nb"), dict(user="ann", password=""),
                         dict(user="ann", password="a\nb")):
            with self.subTest(settings=settings), self.assertRaises(VmError):
                guestsetup.Settings(**{"password": "pw", **settings}).validate()
        guestsetup.Settings(user="ann", password="pw", hostname="pi-5").validate()

    def test_an_image_that_takes_no_settings_says_so(self):
        info = guestsetup.GuestInfo("none", False, "x")
        with self.assertRaisesRegex(VmError, "no first-boot settings"):
            guestsetup.settings_files(info, ACCOUNT)
        self.assertEqual(guestsetup.settings_files(info, guestsetup.Settings()), {})

    def test_a_hostname_needs_cloud_init(self):
        with self.assertRaisesRegex(VmError, "hostname"):
            guestsetup.settings_files(guestsetup.GuestInfo("pios", False, "x"),
                                      guestsetup.Settings(hostname="pi"))

    def test_pios_files(self):
        info = guestsetup.GuestInfo("pios", True, "x")
        files = guestsetup.settings_files(
            info, guestsetup.Settings("ann", "pw", "pi5", ssh=True))
        self.assertEqual(sorted(files), ["ssh", "user-data", "userconf.txt"])
        self.assertRegex(files["userconf.txt"].decode(), r"^ann:\$6\$[^:]+\n$")
        self.assertIn(b"hostname: pi5\n", files["user-data"])
        self.assertNotIn(b"pw\n", b"".join(files.values()))

    def test_cloud_init_files(self):
        info = guestsetup.GuestInfo("cloud-init", True, "x")
        text = guestsetup.settings_files(info, ACCOUNT)["user-data"].decode()
        self.assertTrue(text.startswith("#cloud-config\n"))
        self.assertRegex(text, r'name: ann\n(.*\n)*    passwd: "\$6\$')
        self.assertNotIn("ssh_pwauth", text)


@unittest.skipUnless(shutil.which("qemu-img"), "qemu-img is required")
class OverlayTest(SetupCase):
    def test_files_land_in_the_overlay_and_the_base_is_untouched(self):
        base = self.image()
        before = base.read_bytes()
        overlay = self.tmp / "a,b.qcow2"
        subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", "-b", base, "-F", "raw",
                        overlay, "64M"], check=True)
        guestsetup.write_files(overlay, base, {"userconf.txt": b"a:b\n", "ssh": b"",
                                               "user-data": b"#cloud-config\n" * 99})
        self.assertEqual(base.read_bytes(), before)
        disk = open_disk(overlay, "qcow2", base)
        self.addCleanup(disk.close)
        volume = boot_volume(disk)
        self.assertEqual(volume.read("userconf.txt"), b"a:b\n")
        self.assertEqual(volume.read("user-data"), b"#cloud-config\n" * 99)
        self.assertTrue(volume.exists("ssh") and volume.exists("kernel_2712.img"))


@unittest.skipUnless(shutil.which("qemu-img"), "qemu-img is required")
class FullDiskTest(SetupCase):
    def with_password(self):
        base = self.image()
        overlay = self.tmp / "disk.qcow2"
        subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", "-b", base, "-F", "raw",
                        overlay, "64M"], check=True)
        line = b'#cloud-config\nusers:\n  - name: a\n    passwd: "$6$s$h"\n'
        guestsetup.write_files(overlay, base, {"userconf.txt": b"a:$6$s$h\n",
                                               "user-data": line})
        return base, overlay

    def content(self, overlay):
        raw = self.tmp / "now.img"
        subprocess.run(["qemu-img", "convert", "-O", "raw", overlay, raw], check=True)
        return raw.read_bytes()

    def test_a_host_disk_that_fills_up_part_way_changes_nothing(self):
        base, overlay = self.with_password()
        before, real = self.content(overlay), guestsetup.run_qemu_img

        def fills_up(args):
            real(args)
            if args[0] == "convert":  # one block is in, then there is no room
                raise VmError("No space left on device")

        with mock.patch.object(guestsetup, "run_qemu_img", fills_up):
            with self.assertRaisesRegex(VmError, "No space"):
                guestsetup.remove_password(overlay, base)
        self.assertEqual(self.content(overlay), before)
        self.assertNotIn(b"lobstervm", subprocess.run(
            ["qemu-img", "snapshot", "-l", overlay], capture_output=True).stdout)
        guestsetup.remove_password(overlay, base)  # with room again
        self.assertFalse(guestsetup.has_password(overlay, base))

    def test_a_full_boot_partition_still_gives_up_the_hash(self):
        base, overlay = self.with_password()
        size, number = 1 << 20, 0
        while size >= 512:  # fill it to the last cluster
            try:
                guestsetup.write_files(overlay, base, {f"fill{number}": bytes(size)})
                number += 1
            except VmError:
                size //= 2
        guestsetup.remove_password(overlay, base)
        self.assertFalse(guestsetup.has_password(overlay, base))
        disk = open_disk(overlay, "qcow2", base)
        self.addCleanup(disk.close)
        volume = boot_volume(disk)
        self.assertIn(b"name: a", volume.read("user-data"))
        self.assertTrue(volume.exists("kernel_2712.img") and volume.exists("fill0"))


class MergeTest(unittest.TestCase):
    SETTINGS = guestsetup.Settings("ann", "secret", "box", True)

    def user_data(self, existing):
        info = guestsetup.GuestInfo(guestsetup.CLOUD_INIT, True, "x", existing)
        return guestsetup.settings_files(info, self.SETTINGS)["user-data"].decode()

    def parts(self, text):
        return [(part.get_content_type(), part["Merge-Type"], part.get_payload())
                for part in email.message_from_string(text).walk()
                if not part.is_multipart()]

    def test_comments_only_is_replaced(self):
        for existing in ("", "#cloud-config\n# all commented\n\n"):
            self.assertTrue(self.user_data(existing).startswith("#cloud-config\nhostname: box"))

    def test_content_is_kept_and_our_values_win(self):
        existing = "#cloud-config\nhostname: theirs\nruncmd:\n  - echo hi\n"
        ours, theirs = self.parts(self.user_data(existing))
        self.assertEqual((ours[0], ours[1], theirs[0]),
                         ("text/cloud-config", None, "text/cloud-config"))
        self.assertIn("hostname: box", ours[2])
        self.assertEqual(theirs[1], "dict(no_replace,recurse_list)+list(append)+str()")
        self.assertIn("  - echo hi", theirs[2])

    def test_kali_keeps_its_default_account_and_changes_only_what_was_given(self):
        kali = ("#cloud-config\n# comment\nhostname: kali-raspberrypi\n"
                "manage_etc_hosts: true\nusers:\n  - default\npackage_upgrade: false\n")
        info = guestsetup.GuestInfo(guestsetup.CLOUD_INIT, True, "x", kali)
        text = guestsetup.settings_files(info, guestsetup.Settings("ann", "secret"))
        ours, theirs = self.parts(text["user-data"].decode())
        keys = re.findall(r"^(\w+):", ours[2], re.MULTILINE)
        self.assertEqual(keys, ["users"])  # no hostname, no ssh setting
        self.assertIn("  - default", theirs[2])
        self.assertIn("package_upgrade: false", theirs[2])
        self.assertTrue(guestsetup.own_account(info))

    def test_the_images_default_account_is_still_made_without_a_users_key(self):
        for existing in ("", "#cloud-config\n# commented\n",
                         "#cloud-config\npackage_upgrade: false\n"):
            self.assertIn("users:\n  - default\n  - name: ann\n", self.user_data(existing))
        own = self.user_data("#cloud-config\nusers:\n  - name: bob\n")
        self.assertNotIn("- default", own)  # the image says which accounts it wants

    def test_a_script_stays_a_script(self):
        _, theirs = self.parts(self.user_data("#!/bin/sh\necho hi\n"))
        self.assertEqual(theirs[0], "text/x-shellscript")
        self.assertTrue(theirs[2].startswith("#!/bin/sh"))


if __name__ == "__main__":
    unittest.main()
