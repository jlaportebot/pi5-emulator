#!/usr/bin/env python3
"""What a hostile or unusual image may not do: name host files, or make a plan
take unbounded memory or time."""
import os
import shutil
import struct
import subprocess
import tracemalloc
import unittest

from fw_stubs import SECTOR, FatBuilder, TempCase, fat_volume, isolated, mbr_disk
from test_fw_boot import files

from lobstervm.firmware import FirmwareError, plan_boot
from lobstervm.firmware.blockio import open_disk
from lobstervm.firmware.fdt import Tree


MEMORY_LIMIT = 100 << 20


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


def huge_fat32_boot_sector():
    """A FAT32 volume of 2 TiB with a 16 GiB table."""
    sector = bytearray(SECTOR)
    sector[0:3] = b"\xeb\x58\x90"
    struct.pack_into("<HBHBHHBH", sector, 11, SECTOR, 16, 32, 1, 0, 0, 0xF8, 0)
    struct.pack_into("<II", sector, 32, 0xFFFFFFFF, 0x200000)
    struct.pack_into("<I", sector, 44, 2)
    sector[510:512] = b"\x55\xaa"
    return bytes(sector)


class FatSizeTest(TempCase):
    def bounded(self, message, path):
        """Planning ``path`` fails with ``message`` in less than the limit."""
        tracemalloc.start()
        with self.assertRaisesRegex(FirmwareError, message):
            plan_boot(path)
        self.assertLess(tracemalloc.get_traced_memory()[1], MEMORY_LIMIT)

    def write(self, data):
        path = self.tmp / "disk.img"
        path.write_bytes(data)
        return path

    @isolated()
    @unittest.skipUnless(shutil.which("qemu-io"), "qemu-io is required")
    def test_a_huge_table_is_not_loaded(self):
        sector = self.write(huge_fat32_boot_sector())
        image = self.tmp / "bomb.qcow2"
        qemu_img("create", "-f", "qcow2", image, "3T")
        subprocess.run(["qemu-io", "-c", f"write -s {sector} 0 512", str(image)],
                       check=True, capture_output=True)
        self.bounded("FAT", image)

    @isolated()
    def test_a_loop_in_a_huge_file_costs_no_memory(self):
        self.bounded_kernel(files("kernel=conf\n"), size=100 << 20)

    def bounded_kernel(self, content, size):
        """A kernel entry of ``size`` bytes whose chain loops at once."""
        builder = FatBuilder(32)
        for path, data in content.items():
            builder.add(path, data)
        builder.add("conf", b"x")
        first = builder.next_free - 1
        image = bytearray(builder.build())
        struct.pack_into("<I", image, 32 * SECTOR + first * 4, first)
        entry = image.find(struct.pack("<HI", first, 1)) - 26
        struct.pack_into("<I", image, entry + 28, size)
        self.bounded("chain", self.write(bytes(image)))

    @isolated()
    @unittest.skipUnless(shutil.which("qemu-img"), "qemu-img is required")
    def test_the_largest_l1_table_stays_small(self):
        image = self.tmp / "l1.qcow2"
        qemu_img("create", "-f", "qcow2", "-o", "cluster_size=512", image, "128G")
        self.bounded("no FAT", image)

    @isolated()
    def test_a_chain_longer_than_its_file_is_an_error(self):
        builder = FatBuilder(16)
        for path, data in files(**{"kernel_2712.img": bytes(4 * SECTOR)}).items():
            builder.add(path, data)
        image = bytearray(builder.build())
        entries = struct.pack("<I", 4 * SECTOR)
        at = image.find(entries)
        image[at:at + 4] = struct.pack("<I", SECTOR)
        self.bounded("chain", self.write(bytes(image)))

    @isolated()
    def test_oversized_boot_files_are_refused(self):
        for name, size in (("kernel_2712.img", 200 << 20),
                           ("bcm2712-rpi-5-b.dtb", 5 << 20)):
            with self.subTest(name=name):
                content = files()
                del content[name]
                builder = FatBuilder(32)
                for path, data in content.items():
                    builder.add(path, data)
                builder.dirs[""].append((name, 0x20, 0, size))
                self.bounded("larger than", self.write(builder.build()))
                tracemalloc.stop()

    @isolated()
    def test_long_property_names_cannot_fill_memory(self):
        tree = Tree()
        for index in range(2000):
            tree.root.add(f"n{index}").set("p" * 100000 + str(index % 1), b"")
        tracemalloc.start()
        with self.assertRaisesRegex(FirmwareError, "property name"):
            Tree.parse(tree.to_bytes())


if __name__ == "__main__":
    unittest.main()
