#!/usr/bin/env python3
"""Block access (raw, qcow2), partition tables and the FAT reader and writer."""
import os
import shutil
import subprocess
import unittest

from fw_stubs import TempCase, fat_volume, gpt_disk, mbr_disk

from lobstervm.firmware import FirmwareError
from lobstervm.firmware.blockio import open_disk
from lobstervm.firmware.fat import FatVolume
from lobstervm.firmware.fatwrite import add_root_file
from lobstervm.firmware.partitions import boot_volume, partitions

FILES = {"config.txt": b"kernel=k\n", "overlays/A Long Overlay Name.dtbo": b"x" * 3000,
         "empty": b""}
needs_qemu_img = unittest.skipUnless(shutil.which("qemu-img"), "qemu-img is required")
needs_mtools = unittest.skipUnless(shutil.which("mcopy"), "mtools is required")
MTOOLS_ENV = dict(os.environ, MTOOLS_SKIP_CHECK="1")


def qemu_img(*args):
    subprocess.run(["qemu-img", *map(str, args)], check=True, capture_output=True)


def qemu_io(path, command):
    subprocess.run(["qemu-io", "-c", command, str(path)], check=True,
                   capture_output=True)


class VolumeTest(TempCase):
    def open(self, data, name="d.img"):
        path = self.tmp / name
        path.write_bytes(data)
        disk = open_disk(path)
        self.addCleanup(disk.close)
        return disk

    def check_files(self, volume):
        self.assertEqual(volume.read("config.txt"), FILES["config.txt"])
        self.assertEqual(volume.read("/OVERLAYS/a long overlay NAME.dtbo"), b"x" * 3000)
        self.assertEqual(volume.read("empty"), b"")
        self.assertTrue(volume.exists("overlays"))
        self.assertFalse(volume.exists("missing"))
        self.assertIn("config.txt", volume.listdir(""))

    def test_every_fat_width_and_partition_scheme_reads(self):
        for bits in (12, 16, 32):
            for scheme in (mbr_disk, gpt_disk, bytes):
                with self.subTest(bits=bits, scheme=scheme.__name__):
                    disk = self.open(scheme(fat_volume(FILES, bits)))
                    volume = boot_volume(disk)
                    self.assertEqual(volume.bits, bits)
                    self.check_files(volume)

    def test_boot_partition_is_the_first_fat_one(self):
        image = bytearray(mbr_disk(fat_volume(FILES), start_sector=4096))
        second = image[446:462]
        image[462:478] = second
        image[446:462] = b"\0" * 4 + b"\x83" + b"\0" * 3 + (64).to_bytes(4, "little") * 2
        disk = self.open(bytes(image))
        self.assertEqual([p.number for p in partitions(disk)], [1, 2])
        self.check_files(boot_volume(disk))

    def test_no_fat_partition_is_an_error(self):
        with self.assertRaisesRegex(FirmwareError, "no FAT"):
            boot_volume(self.open(bytes(4 << 20)))

    def test_missing_file_and_directory_reads_are_errors(self):
        volume = FatVolume(self.open(fat_volume(FILES)), 0)
        with self.assertRaisesRegex(FirmwareError, "not found"):
            volume.read("nothing.txt")
        with self.assertRaisesRegex(FirmwareError, "directory"):
            volume.read("overlays")
        with self.assertRaisesRegex(FirmwareError, "larger than"):
            volume.read("overlays/A Long Overlay Name.dtbo", limit=100)


class WriterTest(TempCase):
    NAMES = {"ssh": b"", "userconf.txt": b"u:hash\n", "User Data Long.yaml": b"y" * 5000}

    def test_add_replace_and_read_back(self):
        for bits in (12, 16, 32):
            with self.subTest(bits=bits):
                path = self.tmp / f"{bits}.img"
                path.write_bytes(mbr_disk(fat_volume(FILES, bits)))
                for name, data in self.NAMES.items():
                    add_root_file(path, name, b"old" * 400)
                    add_root_file(path, name, data)
                self.check(path, bits)

    def check(self, path, bits):
        disk = open_disk(path)
        self.addCleanup(disk.close)
        volume = boot_volume(disk)
        for name, data in {**self.NAMES, "config.txt": FILES["config.txt"]}.items():
            self.assertEqual(volume.read(name), data)
        self.assertEqual(len(volume.listdir("")), len(set(volume.listdir(""))))

    @needs_mtools
    def test_mtools_reads_what_was_written(self):
        for bits in (12, 16, 32):
            path = self.tmp / f"{bits}.img"
            path.write_bytes(fat_volume(FILES, bits))
            for name, data in self.NAMES.items():
                add_root_file(path, name, data)
            for name, data in self.NAMES.items():
                out = subprocess.run(["mtype", "-i", str(path), f"::{name}"],
                                     check=True, capture_output=True, env=MTOOLS_ENV)
                self.assertEqual(out.stdout, data)

    def test_full_root_directory_is_an_error(self):
        path = self.tmp / "full.img"
        path.write_bytes(fat_volume({}, 12))
        with self.assertRaisesRegex(FirmwareError, "full"):
            for index in range(300):
                add_root_file(path, f"file number {index:04d}.txt", b"")

    def test_qcow2_is_refused_by_the_writer(self):
        path = self.tmp / "q.img"
        path.write_bytes(b"QFI\xfb" + bytes(1020))
        with self.assertRaisesRegex(FirmwareError, "raw"):
            add_root_file(path, "ssh", b"")


@needs_qemu_img
class Qcow2Test(TempCase):
    SIZE = 4 << 20

    def setUp(self):
        super().setUp()
        self.base = self.tmp / "base.img"
        self.base.write_bytes(os.urandom(1 << 20) + bytes(self.SIZE - (1 << 20)))

    def assert_matches_qemu(self, image, base=None):
        flat = self.tmp / "flat.raw"
        qemu_img("convert", "-O", "raw", image, flat)
        expected = flat.read_bytes()
        disk = open_disk(image, base=base)
        self.addCleanup(disk.close)
        self.assertEqual(disk.size, len(expected))
        self.assertEqual(disk.read(0, disk.size), expected)
        self.assertEqual(disk.read(70000, 131072), expected[70000:70000 + 131072])

    def test_overlay_with_writes_zeroes_and_growth(self):
        for fmt in ("raw", "qcow2"):
            with self.subTest(base=fmt):
                base = self.base
                if fmt == "qcow2":
                    base = self.tmp / "base.qcow2"
                    qemu_img("convert", "-O", "qcow2", self.base, base)
                top = self.tmp / "top.qcow2"
                qemu_img("create", "-f", "qcow2", "-b", base.name, "-F", fmt, top, "8M")
                qemu_io(top, "write -P 0x22 150k 7k")
                qemu_io(top, "write -z 0 64k")
                qemu_io(top, "write -P 0x33 6M 4k")
                self.assert_matches_qemu(top, base)

    def test_compressed_and_small_cluster_images(self):
        for options in (["-c"], ["-o", "cluster_size=4k"], ["-o", "compat=0.10"]):
            with self.subTest(options=options):
                image = self.tmp / "c.qcow2"
                qemu_img("convert", "-O", "qcow2", *options, self.base, image)
                self.assert_matches_qemu(image)

    def test_read_past_the_end_is_an_error(self):
        disk = open_disk(self.base)
        self.addCleanup(disk.close)
        with self.assertRaisesRegex(FirmwareError, "past the end"):
            disk.read(self.SIZE - 4, 8)

    def test_backing_loop_and_missing_backing_are_errors(self):
        image = self.tmp / "loop.qcow2"
        qemu_img("create", "-f", "qcow2", "-b", "base.img", "-F", "raw", image)
        self.base.unlink()
        with self.assertRaisesRegex(FirmwareError, "not the expected base"):
            open_disk(image, base=self.base)
        qemu_img("create", "-f", "qcow2", "-u", "-b", "loop.qcow2", "-F", "qcow2",
                 image, "4M")
        with self.assertRaisesRegex(FirmwareError, "must not have a backing"):
            open_disk(image, base=image)


if __name__ == "__main__":
    unittest.main()
