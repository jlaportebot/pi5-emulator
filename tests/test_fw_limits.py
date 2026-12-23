#!/usr/bin/env python3
"""What a hostile or unusual image may not do: name host files, or make a plan
take unbounded memory or time."""
import os
import shutil
import struct
import subprocess
import unittest

from fw_stubs import TempCase, fat_volume, isolated, mbr_disk
from test_fw_boot import files

from lobstervm.firmware import FirmwareError, plan_boot
from lobstervm.firmware.blockio import open_disk


def qemu_img(*args):
    subprocess.run(["qemu-img", *map(str, args)], check=True, capture_output=True)


@unittest.skipUnless(shutil.which("qemu-img"), "qemu-img is required")
class BackingFileTest(TempCase):
    def setUp(self):
        super().setUp()
        self.base = self.tmp / "base.img"
        self.base.write_bytes(mbr_disk(fat_volume(files())))

    def image(self, backing, fmt="raw", name="vm.qcow2", options=()):
        path = self.tmp / name
        qemu_img("create", "-f", "qcow2", "-u", "-b", backing, "-F", fmt,
                 *options, path, "8M")
        return path

    def refused(self, message, path, **kwargs):
        for call in (plan_boot, open_disk):
            with self.assertRaisesRegex(FirmwareError, message):
                call(path, **kwargs)

    @isolated()
    def test_an_image_cannot_choose_a_host_file(self):
        secret = self.tmp / "secret"
        secret.write_bytes(b"console=SECRET\n" * 100)
        for name in (str(secret), "secret", "../" + self.tmp.name + "/secret"):
            with self.subTest(name=name):
                path = self.image(name)
                self.refused("qemu-img convert", path)
                self.refused("not the expected base", path, base=self.base)

    @isolated()
    def test_the_base_the_caller_names_is_accepted(self):
        for name in ("base.img", str(self.base)):
            with self.subTest(name=name):
                path = self.tmp / "vm.qcow2"
                qemu_img("create", "-f", "qcow2", "-b", name, "-F", "raw", path)
                self.assertEqual(plan_boot(path, base=self.base).kernel, b"K2712")

    @isolated()
    def test_the_base_may_not_have_a_backing_file(self):
        middle = self.tmp / "middle.qcow2"
        qemu_img("create", "-f", "qcow2", "-b", "base.img", "-F", "raw", middle)
        top = self.image("middle.qcow2", "qcow2")
        self.refused("must not have a backing file", top, base=middle)

    @isolated(seconds=30)
    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs FIFOs")
    def test_a_fifo_never_blocks(self):
        pipe = self.tmp / "pipe"
        os.mkfifo(pipe)
        self.refused("not a regular file", pipe)
        path = self.image("pipe")
        self.refused("not a regular file", path, base=pipe)

    @isolated()
    def test_directories_and_bad_names_are_errors(self):
        self.refused("cannot open|not a regular file", self.tmp)
        self.refused("cannot open", "a\0b")
        for bad in (b"\0", b"\xff"):
            with self.subTest(bad=bad):
                path = self.image("base.img")
                data = bytearray(path.read_bytes())
                offset = struct.unpack_from(">Q", data, 8)[0]
                data[offset + 1:offset + 2] = bad
                path.write_bytes(data)
                self.refused("backing file name", path, base=self.base)

    @isolated()
    def test_an_external_data_file_is_refused(self):
        path = self.tmp / "data.qcow2"
        qemu_img("create", "-f", "qcow2", "-o",
                 f"data_file={self.tmp / 'data.raw'}", path, "8M")
        self.refused("external data", path)


if __name__ == "__main__":
    unittest.main()
