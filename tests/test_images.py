#!/usr/bin/env python3
"""Importing an image file into the managed base directory."""
import gzip
import hashlib
import json
import lzma
import shutil
import subprocess
import unittest
import zipfile
from unittest import mock

from fw_stubs import TempCase
from pi_stubs import pi_image

from lobstervm import images
from lobstervm.config import VmError


class ImportCase(TempCase):
    def setUp(self):
        super().setUp()
        self.base = self.tmp / "base"
        self.data = pi_image()

    def source(self, name, data):
        path = self.tmp / name
        path.write_bytes(data)
        return path

    def imported(self, path):
        return images.import_image(path, self.base, say=lambda text: None)

    def assert_nothing_left(self):
        self.assertEqual(list(self.base.glob("*")) if self.base.exists() else [], [])

    def zipped(self, members):
        path = self.tmp / "x.zip"
        with zipfile.ZipFile(path, "w") as archive:
            for name, data in members.items():
                archive.writestr(name, data)
        return path


class FormatTest(ImportCase):
    def check(self, path):
        result = self.imported(path)
        self.assertEqual(result.read_bytes(), self.data)
        record = json.loads(result.with_suffix(".json").read_text())
        self.assertEqual(record["sha256"], hashlib.sha256(self.data).hexdigest())
        self.assertEqual(record["source"], path.name)
        self.assertEqual(sorted(p.suffix for p in self.base.iterdir()), [".img", ".json"])

    def test_raw_xz_gzip_and_zip(self):
        cases = {"a.img": self.data, "a.img.xz": lzma.compress(self.data),
                 "a.img.gz": gzip.compress(self.data), "lying.img": lzma.compress(self.data)}
        for name, packed in cases.items():
            with self.subTest(name=name):
                self.check(self.source(name, packed))
                shutil.rmtree(self.base)
        self.check(self.zipped({"d/pi.img": self.data, "README.txt": b"hi"}))

    @unittest.skipUnless(shutil.which("zstd"), "zstd is required")
    def test_zstd(self):
        raw = self.source("a.img", self.data)
        subprocess.run(["zstd", "-q", str(raw), "-o", f"{raw}.zst"], check=True)
        self.check(self.tmp / "a.img.zst")

    @unittest.skipUnless(shutil.which("qemu-img"), "qemu-img is required")
    def test_qcow2_is_converted_and_one_with_a_backing_file_refused(self):
        raw = self.source("a.img", self.data)
        qcow = self.tmp / "a.qcow2"
        subprocess.run(["qemu-img", "convert", "-f", "raw", "-O", "qcow2", raw, qcow],
                       check=True)
        result = self.imported(qcow)
        self.assertEqual(result.read_bytes()[:len(self.data)], self.data)
        shutil.rmtree(self.base)
        over = self.tmp / "over.qcow2"
        subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", "-b", raw, "-F", "raw",
                        over], check=True)
        for path in (over, self.source("over.qcow2.xz", lzma.compress(over.read_bytes()))):
            with self.subTest(path=path.name), \
                    self.assertRaisesRegex(VmError, "backing file"):
                self.imported(path)
            self.assert_nothing_left()

    def test_a_second_import_of_the_same_file_does_not_unpack_again(self):
        path = self.source("a.img.xz", lzma.compress(self.data))
        first = self.imported(path)
        with mock.patch.object(images, "_unpack") as unpack:
            self.assertEqual(self.imported(path), first)
        unpack.assert_not_called()


class FailureTest(ImportCase):
    def refused(self, message, path):
        with self.assertRaisesRegex(VmError, message):
            self.imported(path)
        self.assert_nothing_left()

    def test_bad_input_leaves_nothing(self):
        self.refused("no such image", self.tmp / "missing.img")
        self.refused("damaged|incomplete", self.source(
            "cut.img.xz", lzma.compress(self.data)[:-40]))
        self.refused("damaged|incomplete", self.source(
            "cut.img.gz", gzip.compress(self.data)[:-40]))
        self.refused("not a Raspberry Pi 5 image", self.source("j.img", b"junk" * 4096))
        self.refused("one image", self.zipped({"a.img": b"1", "b.img": b"2"}))

    def test_cancel_leaves_nothing(self):
        path = self.source("a.img.xz", lzma.compress(self.data))
        with mock.patch.object(images, "_SparseWriter") as writer:
            writer.return_value.write.side_effect = KeyboardInterrupt
            with self.assertRaises(KeyboardInterrupt):
                self.imported(path)
        self.assert_nothing_left()

    def test_too_little_space_is_reported_before_unpacking(self):
        path = self.source("a.img.xz", lzma.compress(self.data))
        usage = shutil.disk_usage(self.tmp)._replace(free=1024)
        with mock.patch("shutil.disk_usage", return_value=usage), \
                mock.patch.object(images, "_unpack") as unpack:
            self.refused(r"needs .*MiB.*only .*free", path)
        unpack.assert_not_called()

    def test_partial_files_of_a_killed_run_are_removed(self):
        self.base.mkdir()
        stale = self.base / ".import-999999999-x.part"
        stale.write_bytes(b"half")
        self.imported(self.source("a.img", self.data))
        self.assertFalse(stale.exists())

    def test_unpacked_size_is_known_in_advance(self):
        big = bytes(3 << 20)
        two = lzma.compress(big) + bytes(8) + lzma.compress(big)
        for name, packed, size in (("a.xz", lzma.compress(big), len(big)),
                                   ("b.xz", two, 2 * len(big)),
                                   ("c.gz", gzip.compress(big), len(big))):
            with self.subTest(name=name):
                self.assertEqual(images.unpacked_size(self.source(name, packed)), size)


class ProgressTest(unittest.TestCase):
    def test_it_says_how_long_is_left(self):
        lines, now = [], [100.0]
        with mock.patch("time.monotonic", lambda: now[0]):
            progress = images._Progress(10 << 30, lines.append)
            for seconds, done in ((1, 1), (600, 2), (3000, 5), (5400, 9), (5999, 10)):
                now[0] = 100.0 + seconds
                progress.update(done << 30)
        self.assertNotIn("left", lines[0])  # too early to tell
        self.assertIn("about 40 min left", lines[1])
        self.assertIn("about 50 min left", lines[2])
        self.assertIn("about 10 min left", lines[3])
        self.assertNotIn("left", lines[4])
        self.assertEqual([images.time_left(s) for s in (20, 90, 4000)],
                         ["less than a minute", "2 min", "1 h 7 min"])


if __name__ == "__main__":
    unittest.main()
