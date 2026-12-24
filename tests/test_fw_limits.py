#!/usr/bin/env python3
"""What a hostile or unusual image may not do: name host files, or make a plan
take unbounded memory or time."""
import os
import shutil
import struct
import subprocess
import time
import tracemalloc
import unittest

from fw_stubs import RESERVED, SECTOR, FatBuilder, TempCase, fat_volume, isolated, mbr_disk
from test_fw_boot import base_tree, files

from unittest import mock
import fw_stubs
from lobstervm.firmware.configtxt import parse_config
import zlib
from lobstervm.firmware import FirmwareError, plan_boot
from lobstervm.firmware.blockio import open_disk
from lobstervm.firmware.fatwrite import add_root_file
from lobstervm.firmware.partitions import boot_volume
from lobstervm.firmware.fdt import Tree, u32
from lobstervm.firmware.overrides import apply_override
from lobstervm.firmware.overlay import apply_overlay, apply_params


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


def grow_root(builder, entries):
    """``builder.build()`` with a root directory chain long enough for ``entries``."""
    original = builder._chain
    needed = entries * 3 * 32 // SECTOR + 16
    builder._chain = lambda count: original(needed if count == 15 else count)
    return builder.build()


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
    def test_the_largest_l1_table_stays_small(self):
        # 128 GiB in 512-byte clusters: 4 Mi entries, in a sparse file.
        entries, image = 1 << 22, self.tmp / "l1.qcow2"
        header = struct.pack(">4sIQIIQIIQ", b"QFI\xfb", 2, 0, 0, 9, 128 << 30, 0,
                             entries, SECTOR)
        with open(image, "wb") as handle:
            handle.write(header)
            handle.truncate(SECTOR + entries * 8)
        self.bounded("no FAT", image)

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


def relinked(files_on_it, name, link):
    """A FAT16 image in which ``link(table, first cluster)`` changed the chain
    of ``name``."""
    builder = FatBuilder(16)
    for path, data in files_on_it.items():
        builder.add(path, data)
    first = next(entry[2] for entry in builder.dirs[""] if entry[0] == name)
    link(builder.fat, first)
    return mbr_disk(builder.build())


class CrossLinkedReplaceTest(TempCase):
    """Replacing a file whose chain runs into something else frees that too."""

    FILES = {"old.txt": b"O" * 1000, "victim.bin": b"V" * 1500,
             "sub/inner.bin": b"I" * 1500}

    def refused_unchanged(self, bits, target):
        builder = FatBuilder(bits)
        for path, data in self.FILES.items():
            builder.add(path, data)
        data = bytearray(builder.build())
        firsts = {entry[0]: entry[2] for entries in builder.dirs.values()
                  for entry in entries}
        goal = 2 if target == "root" else firsts[target]
        last = firsts["old.txt"] + 1
        for copy in range(2):
            start = (RESERVED[bits] + copy * builder.fat_sectors) * SECTOR
            struct.pack_into("<H" if bits == 16 else "<I", data,
                             start + last * bits // 8, goal)
        image = self.tmp / "crossed.img"
        image.write_bytes(mbr_disk(bytes(data)))
        before = image.read_bytes()
        with self.assertRaisesRegex(FirmwareError, "cross-linked"):
            add_root_file(image, "old.txt", b"N" * 4000)
        self.assertEqual(image.read_bytes(), before)

    def test_another_file_is_not_freed(self):
        for bits in (16, 32):
            for target in ("victim.bin", "inner.bin"):
                with self.subTest(bits=bits, target=target):
                    self.refused_unchanged(bits, target)

    def test_the_fat32_root_is_not_freed(self):
        self.refused_unchanged(32, "root")


class UncBackingTest(TempCase):
    def test_a_network_name_is_refused_before_the_host_is_contacted(self):
        base = self.tmp / "base.img"
        base.write_bytes(b"\0" * SECTOR)
        for name in ("\\\\server\\share\\x", "//server/share/x", "\\/server/x"):
            header = struct.pack(">4sIQIIQIIQ", b"QFI\xfb", 2, 72, len(name), 16,
                                 1 << 20, 0, 1, 1 << 16)
            image = self.tmp / "unc.qcow2"
            image.write_bytes((header.ljust(72, b"\0") + name.encode()
                               ).ljust(3 << 16, b"\0"))
            with self.subTest(name=name), mock.patch("os.path.samefile") as samefile:
                with self.assertRaisesRegex(FirmwareError, "network"):
                    open_disk(image, "qcow2", base)
                samefile.assert_not_called()


class FileChainTest(TempCase):
    """A file is what its size says: the rest of its chain is not read."""

    KERNEL = bytes(range(256)) * 8

    def write(self, link):
        path = self.tmp / "disk.img"
        content = files(**{"kernel_2712.img": self.KERNEL})
        path.write_bytes(relinked(content, "kernel_2712.img", link))
        return path

    @staticmethod
    def extend(table, first):
        """Three more clusters behind the four the kernel needs."""
        spare = len(table) - 8
        table[first + 3] = spare
        table[spare:spare + 3] = [spare + 1, spare + 2, 0xFFFF]

    @isolated()
    def test_extra_clusters_are_ignored(self):
        path = self.write(self.extend)
        self.assertEqual(plan_boot(path).kernel, self.KERNEL)
        add_root_file(path, "kernel_2712.img", b"new")
        self.assertEqual(plan_boot(path).kernel, b"new")

    @isolated()
    def test_replacing_a_file_frees_its_whole_chain(self):
        path = self.write(self.extend)
        add_root_file(path, "kernel_2712.img", b"")
        disk = open_disk(path)
        self.addCleanup(disk.close)
        volume = boot_volume(disk)
        spare = volume.clusters + 2 - 8
        self.assertEqual([volume.next_cluster(spare + i) for i in range(3)], [0] * 3)

    @isolated(seconds=30)
    def test_a_looping_chain_ends_at_the_size(self):
        def loop(table, first):
            table[first + 1] = first

        path = self.write(loop)
        self.assertEqual(plan_boot(path).kernel, self.KERNEL[:2 * SECTOR] * 2)
        add_root_file(path, "kernel_2712.img", b"new")
        self.assertEqual(plan_boot(path).kernel, b"new")

    @isolated()
    def test_a_shorter_chain_is_an_error(self):
        def cut(table, first):
            table[first + 1] = 0xFFFF

        with self.assertRaisesRegex(FirmwareError, "shorter"):
            plan_boot(self.write(cut))


class TimeTest(TempCase):
    """Limits are CPU time, so that a busy machine does not fail them."""

    def boot(self, config, extra=None, root_entries=0):
        builder = FatBuilder(32)
        for path, data in {**files(config), **(extra or {})}.items():
            builder.add(path, data)
        builder.dirs[""][:0] = [(f"filler-{i:05d}", 0x20, 0, 0)
                                for i in range(root_entries)]
        path = self.tmp / "disk.img"
        path.write_bytes(grow_root(builder, root_entries))
        return path

    def timed(self, seconds, action):
        started = time.process_time()
        result = action()
        self.assertLess(time.process_time() - started, seconds)
        return result

    @isolated(seconds=120)
    def test_many_includes_of_a_large_directory(self):
        path = self.boot("include more.txt\n" * 64, {"more.txt": b"#\n"}, 3000)
        self.timed(3, lambda: plan_boot(path))

    @isolated()
    def test_the_65th_include_is_an_error(self):
        path = self.boot("include more.txt\n" * 65, {"more.txt": b"#\n"})
        with self.assertRaisesRegex(FirmwareError, "more than 64 include"):
            plan_boot(path)

    def large_tree(self):
        tree = Tree.parse(base_tree())
        big = tree.root.add("big")
        # Built directly: ``add`` copies its siblings every time.
        for index in range(49000):
            node = big.children[f"n{index}"] = type(big)(f"n{index}", big)
            node.set("phandle", u32(100 + index))
        tree.root.children["__overrides__"].set("q", u32(100) + b"status\0")
        return Tree.parse(tree.to_bytes())

    @isolated(seconds=120)
    def test_many_parameters_on_a_large_tree(self):
        tree, warnings = self.large_tree(), []
        self.timed(5, lambda: apply_params(tree, [("q", "okay")] * 512, warnings))
        self.assertEqual(warnings, [])
        self.assertEqual(tree.find("/big/n0").string("status"), "okay")

    @isolated(seconds=120)
    def test_many_fragments_on_a_large_tree(self):
        base, overlay = self.large_tree(), Tree()
        for index in range(1000):
            fragment = overlay.root.add(f"fragment@{index}")
            fragment.set("target", u32(100))
            fragment.add("__overlay__").set("x", b"")
        self.timed(10, lambda: apply_overlay(base, overlay))

    @isolated(seconds=120)
    def test_an_overlay_that_adds_very_many_names(self):
        overlay = Tree()
        fragment = overlay.root.add("fragment@0")
        fragment.set("target-path", b"/\0")
        body = fragment.add("__overlay__")
        body.props = {f"p{i}": b"" for i in range(15000)}
        body.children = {f"c{i}": type(body)(f"c{i}", body) for i in range(15000)}
        merged = self.timed(2, lambda: apply_overlay(Tree.parse(base_tree()), overlay))
        self.assertEqual(list(merged.root.props)[:2], ["p14999", "p14998"])
        self.assertEqual(list(merged.root.children)[:2], ["c14999", "c14998"])

    def test_internal_targets_are_found_after_relocation(self):
        overlay = Tree()
        for index in (2, 1):
            body = overlay.root.add(f"fragment@{index}").add("__overlay__")
            body.set("phandle", u32(index))
        first = overlay.root.children["fragment@1"]
        first.set("target-path", b"/\0")
        # The second fragment patches the first one's body, relocated to 2 + 1.
        second = overlay.root.children["fragment@2"]
        second.set("target", u32(2))
        second.children["__overlay__"].set("mark", b"")
        merged = apply_overlay(Tree.parse(base_tree()), overlay)
        self.assertIn("mark", merged.root.props)

    def test_the_index_follows_changes(self):
        tree = Tree()
        node = tree.root.add("a")
        node.set("phandle", u32(5))
        self.assertIs(tree.by_phandle(5), node)
        node.set("phandle", u32(9))
        self.assertEqual((tree.by_phandle(5), tree.max_phandle()), (None, 9))
        other = tree.root.add("b")
        other.set("linux,phandle", u32(12))
        self.assertIs(tree.by_phandle(12), other)
        other.remove("linux,phandle")
        self.assertIsNone(tree.by_phandle(12))

    def test_an_override_sees_a_node_an_overlay_added(self):
        overlay = Tree()
        fragment = overlay.root.add("fragment@0")
        fragment.set("target-path", b"/\0")
        added = fragment.add("__overlay__").add("late")
        added.set("phandle", u32(3))
        merged = apply_overlay(Tree.parse(base_tree()), overlay)
        node = merged.find("/late")
        merged.root.children["__overrides__"].set("late",
                                                  u32(node.phandle) + b"status\0")
        apply_override(merged, "late", "okay")
        self.assertEqual(node.string("status"), "okay")


def nested_fragments(count, levels):
    """Each fragment's ``levels`` deep body goes below the next one's leaf."""
    overlay, fragments = Tree(), {}
    for index in range(count):
        fragment = overlay.root.add(f"fragment@{index}")
        node = fragment.add("__overlay__")
        for level in range(levels):
            node = node.add(f"d{level}")
        node.set("phandle", u32(index + 1))
        fragments[fragment.name] = fragment
    for index, fragment in enumerate(list(fragments.values())[:-1]):
        # The base tree's highest phandle is 1: relocated phandles start above.
        fragment.set("target", u32(index + 3))
    fragments[f"fragment@{count - 1}"].set("target-path", b"/\0")
    overlay.root.children = fragments
    return overlay


class OverlayErrorTest(TempCase):
    """Damaged overlays and parameters end in ``FirmwareError``."""

    @isolated()
    def test_fragments_cannot_nest_the_tree_too_deep(self):
        with self.assertRaisesRegex(FirmwareError, "deeper"):
            apply_overlay(Tree.parse(base_tree()), nested_fragments(30, 50))

    @isolated()
    def test_a_merge_into_a_deep_node_cannot_pass_the_depth(self):
        base = Tree.parse(base_tree())
        node, path = base.root, ""
        for level in range(60):
            node, path = node.add(f"d{level}"), f"{path}/d{level}"
        overlay = Tree()
        fragment = overlay.root.add("fragment@0")
        fragment.set("target-path", path.encode() + b"\0")
        below = fragment.add("__overlay__")
        for level in range(10):
            below = below.add(f"e{level}")
        with self.assertRaisesRegex(FirmwareError, "deeper"):
            apply_overlay(base, overlay)

    @isolated()
    def test_a_fragment_number_with_a_leading_zero(self):
        tree, warnings = Tree(), []
        tree.root.add("__overrides__").set("p", u32(0) + b"+08\0")
        apply_params(tree, [("p", "on")], warnings)
        self.assertIn("fragment 8 not found", warnings[0])


class FatTypeTest(TempCase):
    """Linux's test: no 16-bit FAT size means FAT32, however few clusters."""

    @isolated()
    def test_a_small_fat32_volume(self):
        with mock.patch.dict(fw_stubs.CLUSTERS, {32: 5000}):
            path = self.tmp / "disk.img"
            path.write_bytes(mbr_disk(fat_volume(files(), 32)))
        self.assertEqual(plan_boot(path).kernel, b"K2712")
        add_root_file(path, "ssh", b"")
        disk = open_disk(path)
        self.addCleanup(disk.close)
        self.assertEqual(boot_volume(disk).bits, 32)


class UnknownFilterTest(unittest.TestCase):
    def test_each_unknown_filter_is_reported_once(self):
        text = "[pi6]\na=1\n[pi5]\nb=1\n[pi6]\n[pi7]\n[gpio4=1]\n[EDID=X]\n[tryboot]\n"
        warnings = parse_config({"config.txt": text}.get).warnings
        self.assertEqual(len(warnings), 2)
        self.assertIn("[pi6]", warnings[0])
        self.assertIn("[pi7]", warnings[1])


@unittest.skipUnless(shutil.which("qemu-img"), "qemu-img is required")
class CompressedTest(TempCase):
    def test_a_compressed_cluster_is_inflated_once(self):
        raw, image = self.tmp / "r.img", self.tmp / "c.qcow2"
        raw.write_bytes(bytes(range(256)) * 1024)
        qemu_img("convert", "-c", "-O", "qcow2", raw, image)
        disk = open_disk(image)
        self.addCleanup(disk.close)
        with mock.patch("zlib.decompressobj", wraps=zlib.decompressobj) as inflate:
            for offset in range(0, disk.size, SECTOR):
                self.assertEqual(disk.read(offset, 1), b"\0")
        self.assertEqual(inflate.call_count, disk.size // disk.cluster_size)


class PartitionBoundsTest(TempCase):
    def test_a_volume_may_not_reach_past_its_partition(self):
        data = bytearray(mbr_disk(fat_volume(files())))
        struct.pack_into("<I", data, 446 + 12, 2048)
        path = self.tmp / "disk.img"
        path.write_bytes(data + bytes(SECTOR))
        for call in (plan_boot, lambda p: add_root_file(p, "ssh", b"x")):
            with self.assertRaisesRegex(FirmwareError, "does not fit"):
                call(path)
        self.assertEqual(path.read_bytes(), data + bytes(SECTOR))


if __name__ == "__main__":
    unittest.main()
