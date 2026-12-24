#!/usr/bin/env python3
"""The official Raspberry Pi OS image against mtools, dtmerge and dtc.

Skipped unless the image and the tools are present. ``LOBSTERVM_PI_IMAGE``
names another ``.img.xz``. Only the boot partition is decompressed.
"""
import lzma
import os
import shutil
import struct
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fw_stubs import SECTOR
from test_fw_dt import canonical

from lobstervm.firmware import FirmwareError, plan_boot
from lobstervm.firmware.fdt import Tree
from lobstervm.firmware.overlay import apply_overlay, remap

IMAGE = Path(os.environ.get(
    "LOBSTERVM_PI_IMAGE",
    "/mnt/data/work/pi5-images/2026-12-18-raspios-trixie-arm64-lite.img.xz"))
TOOLS = ("mcopy", "dtmerge", "dtc")
CHUNK = 4 << 20
#: The overlays the image's config.txt asks of a Pi 5, after the overlay map.
OVERLAYS = ("vc4-kms-v3d-pi5", "nospi10")
#: The files of the boot partition the comparisons read.
WANTED = ("kernel_2712.img", "initramfs_2712", "bcm2712-rpi-5-b.dtb", "cmdline.txt",
          "overlays")


def extract_boot_disk(image, target):
    """Write the image up to the end of its first partition; returns its offset."""
    with lzma.open(image) as source, open(target, "wb") as out:
        head = source.read(SECTOR)
        start, count = struct.unpack_from("<II", head, 446 + 8)
        remaining = (start + count) * SECTOR - len(head)
        out.write(head)
        while remaining:
            chunk = source.read(min(CHUNK, remaining))
            remaining -= len(chunk)
            if chunk.count(0) == len(chunk):
                out.seek(len(chunk), os.SEEK_CUR)
            else:
                out.write(chunk)
        out.truncate((start + count) * SECTOR)
    return start * SECTOR


def plain(tree):
    """A tree as nested dicts: equal when only the order differs."""
    def node(item):
        return item.props, {k: node(c) for k, c in item.children.items()}
    return node(tree.root), tree.reserve


@unittest.skipUnless(IMAGE.is_file() and all(map(shutil.which, TOOLS)),
                     "needs the official image, mtools, dtmerge and dtc")
class OfficialImageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.addClassCleanup(shutil.rmtree, cls.tmp, ignore_errors=True)
        cls.disk = cls.tmp / "card.img"
        offset = extract_boot_disk(IMAGE, cls.disk)
        cls.files = cls.tmp / "boot"
        cls.files.mkdir()
        subprocess.run(["mcopy", "-s", "-n", "-i", f"{cls.disk}@@{offset}",
                        *[f"::{name}" for name in WANTED], str(cls.files)],
                       check=True, capture_output=True,
                       env=dict(os.environ, MTOOLS_SKIP_CHECK="1"))
        cls.plan = plan_boot(cls.disk, "raw")
        cls.base = cls.files / "bcm2712-rpi-5-b.dtb"

    def test_kernel_initramfs_and_command_line(self):
        self.assertEqual(self.plan.kernel, (self.files / "kernel_2712.img").read_bytes())
        self.assertEqual(self.plan.initramfs,
                         (self.files / "initramfs_2712").read_bytes())
        chosen = Tree.parse(self.base.read_bytes()).find("/chosen").string("bootargs")
        line = (self.files / "cmdline.txt").read_text().split("\n")[0]
        self.assertEqual(self.plan.cmdline, f"{chosen} " + line.replace(
            "console=serial0", "console=ttyAMA10"))
        # A Pi 5 has no analog audio, so its tree declares no such parameter.
        self.assertEqual(self.plan.warnings, [])
        self.assertIn(("dtparam", "audio=on"), self.plan.ignored)

    def test_device_tree_equals_dtmerge(self):
        current = self.base
        for number, name in enumerate(OVERLAYS):
            out = self.tmp / f"step{number}.dtb"
            overlay = self.files / "overlays" / f"{name}.dtbo"
            subprocess.run(["dtmerge", str(current), str(out), str(overlay)],
                           check=True, capture_output=True)
            current = out
        ours = self.tmp / "ours.dtb"
        ours.write_bytes(self.plan.dtb)
        self.assertEqual(self.plan.overlays, list(OVERLAYS))
        self.assertEqual(canonical(ours), canonical(current))

    @unittest.skipUnless(shutil.which("qemu-img"), "qemu-img is required")
    def test_qcow2_overlay_gives_the_same_plan(self):
        overlay = self.tmp / "vm.qcow2"
        subprocess.run(["qemu-img", "create", "-f", "qcow2", "-b", str(self.disk),
                        "-F", "raw", str(overlay), "1G"], check=True,
                       capture_output=True)
        self.assertEqual(plan_boot(overlay, "qcow2", base=self.disk), self.plan)

    def test_every_overlay_equals_dtmerge(self):
        overlays = self.files / "overlays"
        base = Tree.parse(self.base.read_bytes())
        names = Tree.parse((overlays / "overlay_map.dtb").read_bytes())
        paths = sorted(overlays.glob("*.dtbo"))
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(self.dtmerge, paths))
        equal = 0
        for path, theirs in zip(paths, results):
            try:
                name, params = remap(names, path.stem)
                blob = (overlays / f"{name}.dtbo").read_bytes()
                ours = apply_overlay(base, Tree.parse(blob), params)
            except FirmwareError:
                self.assertIsNone(theirs, f"only dtmerge applies {path.stem}")
                continue
            self.assertIsNotNone(theirs, f"only we apply {path.stem}")
            self.assertEqual(plain(ours), plain(Tree.parse(theirs)), path.stem)
            equal += 1
        self.assertGreater(equal, len(paths) // 2)

    def dtmerge(self, overlay):
        """The merged blob, or ``None`` if dtmerge refuses."""
        out = self.tmp / f"{overlay.stem}.merged"
        run = subprocess.run(["dtmerge", str(self.base), str(out), str(overlay)],
                             capture_output=True)
        return out.read_bytes() if run.returncode == 0 and out.exists() else None


if __name__ == "__main__":
    unittest.main()
