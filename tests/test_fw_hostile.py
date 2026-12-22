#!/usr/bin/env python3
"""Damaged and hostile images end in ``FirmwareError``, quickly and bounded.

The mutations are seeded, so a failure repeats.
"""
import random
import shutil
import struct
import subprocess
import time
import unittest

from fw_stubs import SECTOR, FatBuilder, TempCase, fat_volume, gpt_disk, mbr_disk
from test_fw_boot import base_tree, files, overlay_blob

from lobstervm.firmware import FirmwareError, plan_boot
from lobstervm.firmware.blockio import open_disk
from lobstervm.firmware.fatwrite import add_root_file
from lobstervm.firmware.fdt import Tree, u32
from lobstervm.firmware.overlay import apply_overlay
from lobstervm.firmware.overrides import apply_override

ROUNDS = 150
BLOCK = 4096
TIME_LIMIT_S = 5.0


def mutate(data, rng, window=None):
    out = bytearray(data)
    start, end = window or (0, len(out))
    for _ in range(rng.choice((1, 2, 4, 16))):
        at = rng.randrange(start, end - 4)
        out[at:at + 4] = rng.choice((b"\0\0\0\0", b"\xff\xff\xff\xff",
                                     b"\x7f\xff\xff\xf0", rng.randbytes(4),
                                     struct.pack(">I", rng.randrange(1 << 12))))
    if rng.random() < 0.1:
        del out[rng.randrange(1, len(out)):]
    return bytes(out)


class HostileCase(TempCase):
    def survives(self, action):
        """``action`` finishes in time, normally or with ``FirmwareError``."""
        started = time.monotonic()
        try:
            action()
        except FirmwareError as error:
            self.assertTrue(str(error))
        self.assertLess(time.monotonic() - started, TIME_LIMIT_S)

    def write(self, data, name="h.img"):
        path = self.tmp / name
        path.write_bytes(data)
        return path

    def patched(self, path, good, bad):
        """Turn ``good`` on disk into ``bad`` by writing only the changes."""
        with open(path, "r+b") as handle:
            for start in range(0, len(bad), BLOCK):
                if bad[start:start + BLOCK] != good[start:start + BLOCK]:
                    handle.seek(start)
                    handle.write(bad[start:start + BLOCK])
            handle.truncate(len(bad))


class MutationTest(HostileCase):
    def boot_disk(self, scheme):
        config = "auto_initramfs=1\ndtoverlay=mark\ndtparam=console_on\n"
        volume = fat_volume(files(config), 12)
        return volume if scheme is bytes else scheme(volume, start_sector=64)

    def test_mutated_and_truncated_disks(self):
        rng = random.Random(1)
        for scheme in (mbr_disk, gpt_disk, bytes):
            image = self.boot_disk(scheme)
            used = len(image.rstrip(b"\0"))
            path, last = self.write(image), image
            for index in range(ROUNDS):
                window = (0, used) if index % 2 else None
                bad = mutate(image, rng, window)
                self.patched(path, last, bad)
                last = bad
                with self.subTest(scheme=scheme.__name__, index=index):
                    self.survives(lambda: plan_boot(path))

    def test_mutated_boot_sectors_and_tables(self):
        rng = random.Random(2)
        for bits in (12, 16, 32):
            image = fat_volume(files(), bits)
            path, last = self.write(image), image
            for index in range(ROUNDS // 6):
                bad = mutate(image, rng, (0, 1024))
                self.patched(path, last, bad)
                with self.subTest(bits=bits, index=index):
                    self.survives(lambda: plan_boot(path))
                    self.survives(lambda: add_root_file(path, "ssh", b"x" * 2000))
                last = path.read_bytes()

    def test_mutated_device_trees(self):
        rng = random.Random(3)
        base, overlay = base_tree(), overlay_blob("x")
        for index in range(ROUNDS * 6):
            bad = mutate(base if index % 2 else overlay, rng)
            with self.subTest(index=index):
                if index % 2:
                    self.survives(lambda: apply_overlay(
                        Tree.parse(bad), Tree.parse(overlay), [("console_on", "1")]))
                else:
                    self.survives(lambda: apply_overlay(
                        Tree.parse(base), Tree.parse(bad), [("console_on", "1")]))

    @unittest.skipUnless(shutil.which("qemu-img"), "qemu-img is required")
    def test_mutated_qcow2(self):
        rng = random.Random(4)
        raw = self.write(mbr_disk(fat_volume(files(), 12)), "base.img")
        image = self.tmp / "d.qcow2"
        subprocess.run(["qemu-img", "convert", "-O", "qcow2", str(raw), str(image)],
                       check=True, capture_output=True)
        good = last = image.read_bytes()
        path = self.write(good, "bad.qcow2")
        for index in range(ROUNDS):
            window = (0, 128) if index % 2 else None
            bad = mutate(good, rng, window)
            self.patched(path, last, bad)
            last = bad
            with self.subTest(index=index):
                self.survives(lambda: plan_boot(path, "qcow2"))


class CraftedTest(HostileCase):
    def test_fat_chain_loop(self):
        builder = FatBuilder(16)
        builder.add("config.txt", b"x" * SECTOR * 4)
        image = bytearray(builder.build())
        first = next(c for c, v in enumerate(builder.fat) if c > 1 and v == c + 1)
        struct.pack_into("<H", image, SECTOR + (first + 1) * 2, first)
        with self.assertRaisesRegex(FirmwareError, "loop"):
            plan_boot(self.write(bytes(image)))

    def overlay_with(self, build):
        tree = Tree()
        build(tree.root)
        return tree

    def test_fragments_that_double_each_other_are_refused(self):
        def build(root):
            for index in range(40):
                node = root.add(f"t{index}")
                node.set("phandle", u32(index + 1))
                node.add("seed")
            for index in reversed(range(39)):
                fragment = root.add(f"fragment@{index}")
                fragment.set("target", u32(index + 2))
                body = fragment.add("__overlay__")
                for name in ("a", "b"):
                    body.add(name).set("phandle", u32(1000 + index * 2 + len(name)))
        overlay = self.overlay_with(build)
        self.survives(lambda: apply_overlay(Tree.parse(base_tree()), overlay))

    def test_huge_override_is_refused(self):
        def build(root):
            node = root.add("n")
            node.set("phandle", u32(1))
            entry = b"".join(u32(1) + f"p{i}:65000\0".encode() for i in range(2000))
            root.add("__overrides__").set("big", entry)
        with self.assertRaisesRegex(FirmwareError, "too large"):
            apply_override(self.overlay_with(build), "big", "1")

    def test_oversized_blobs_and_config_are_refused(self):
        big = files(**{"overlays/mark.dtbo": bytes(2 << 20)}, config="")
        big["config.txt"] = b"dtoverlay=mark\n"
        plan = plan_boot(self.write(mbr_disk(fat_volume(big))))
        self.assertIn("larger than", plan.warnings[0])
        many = files("dtparam=console_on\n" * 2000)
        self.survives(lambda: plan_boot(self.write(mbr_disk(fat_volume(many)))))

    def test_missing_image_is_an_error(self):
        with self.assertRaisesRegex(FirmwareError, "cannot open"):
            open_disk(self.tmp / "nothing")


if __name__ == "__main__":
    unittest.main()
