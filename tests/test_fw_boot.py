#!/usr/bin/env python3
"""``config.txt`` and ``plan_boot`` on synthetic boot partitions."""
import unittest

from fw_stubs import TempCase, fat_volume, mbr_disk

from lobstervm.firmware import FirmwareError, plan_boot
from lobstervm.firmware.configtxt import parse_config
from lobstervm.firmware.fdt import Tree, u32


def parse(text, files=None, **board):
    files = {"config.txt": text, **(files or {})}
    return parse_config(files.get, **board)


class ConfigTest(unittest.TestCase):
    def test_conditional_sections_follow_a_pi5_model_b(self):
        text = ("a=1\n[pi4]\na=2\n[pi5]\nb=1\n[cm5]\nb=2\n[none]\nc=9\n[pi5]\nc=8\n"
                "[all]\nd=1\n[board-type=0x17]\ne=1\n[all]\n[gpio4=1]\nf=1\n"
                "[all]\n[EDID=DEL-X]\nf=2\n[all]\n[pi9]\nf=3\n")
        settings = parse(text).ignored
        self.assertEqual(dict(settings), {"a": "1", "b": "1", "d": "1", "e": "1"})

    def test_filters_of_different_types_combine(self):
        text = "[0x1234]\n[pi5]\na=1\n[all]\n[boot_partition=1]\nb=1\n[all]\n[tryboot]\nc=1\n"
        self.assertEqual(dict(parse(text).ignored), {"b": "1"})
        self.assertEqual(dict(parse(text, serial=0x1234).ignored), {"a": "1", "b": "1"})
        self.assertEqual(dict(parse("[partition=0]\nx=1\n[partition>1]\ny=1\n").ignored),
                         {"x": "1"})

    def test_boot_file_settings(self):
        config = parse("kernel=k.img\ncmdline=c.txt\ndevice_tree=d.dtb\nos_prefix=a/\n"
                       "overlay_prefix=o/\nauto_initramfs=1\ninitramfs x,y followkernel\n"
                       "# comment\n\n")
        self.assertEqual((config.kernel, config.cmdline, config.device_tree),
                         ("k.img", "c.txt", "d.dtb"))
        self.assertEqual((config.os_prefix, config.overlay_prefix), ("a/", "o/"))
        self.assertEqual(config.initramfs, ["x", "y"])
        self.assertTrue(config.auto_initramfs)

    def test_overlay_scopes(self):
        config = parse("dtparam=a=on,b\ndtoverlay=vc4,cma=64\ndtparam=x=1\n"
                       "dtoverlay=\ndtparam=c=2\ndevice_tree_overlay=two\n")
        self.assertEqual([(s.overlay, s.params) for s in config.steps], [
            (None, [("a", "on"), ("b", "true")]),
            ("vc4", [("cma", "64"), ("x", "1")]),
            (None, [("c", "2")]),
            ("two", []),
        ])

    def test_include_keeps_filter_state_and_loops_end(self):
        config = parse("include extra.txt\nb=1\n", {"extra.txt": "a=1\n[pi4]\n"})
        self.assertEqual(dict(config.ignored), {"a": "1"})
        looped = parse("include config.txt\ninclude gone.txt\nz=1\n")
        self.assertEqual(dict(looped.ignored), {"z": "1"})
        self.assertEqual(len(looped.warnings), 2)

    def test_long_lines_are_cut_at_98_characters(self):
        config = parse("kernel=" + "k" * 200 + "\n")
        self.assertEqual(len(config.kernel), 98 - len("kernel="))
        self.assertTrue(config.warnings)


def base_tree(bootargs="coherent_pool=1M"):
    tree = Tree()
    root = tree.root
    root.add("chosen").set("bootargs", bootargs.encode() + b"\0")
    aliases = root.add("aliases")
    aliases.set("console", b"/soc/serial@1\0")
    aliases.set("serial10", b"/soc/serial@1\0")
    uart = root.add("soc").add("serial@1")
    uart.set("compatible", b"arm,pl011\0arm,primecell\0")
    uart.set("phandle", u32(1))
    uart.set("status", b"disabled\0")
    root.add("__overrides__").set("console_on", u32(1) + b"status\0")
    root.add("__symbols__").set("uart", b"/soc/serial@1\0")
    return tree.to_bytes()


def overlay_blob(value):
    tree = Tree()
    fragment = tree.root.add("fragment@0")
    fragment.set("target", u32(0xFFFFFFFF))
    fragment.add("__overlay__").set("lbst,mark", value.encode() + b"\0")
    tree.root.add("__fixups__").set("uart", b"/fragment@0:target:0\0")
    return tree.to_bytes()


def files(config="", **extra):
    content = {
        "config.txt": config.encode(), "cmdline.txt": b"console=serial0,115200 rw\nno\n",
        "kernel_2712.img": b"K2712", "kernel8.img": b"K8",
        "initramfs_2712": b"I2712", "initramfs8": b"I8",
        "bcm2712-rpi-5-b.dtb": base_tree(), "overlays/README": b"r",
        "overlays/mark.dtbo": overlay_blob("plain"),
    }
    content.update(extra)
    return {name: data for name, data in content.items() if data is not None}


class PlanTest(TempCase):
    def plan(self, content, **kwargs):
        path = self.tmp / "disk.img"
        path.write_bytes(mbr_disk(fat_volume(content)))
        return plan_boot(path, **kwargs)

    def test_defaults(self):
        plan = self.plan(files("auto_initramfs=1\n"))
        self.assertEqual((plan.kernel, plan.initramfs), (b"K2712", b"I2712"))
        self.assertEqual(plan.cmdline, "coherent_pool=1M console=ttyAMA10,115200 rw")
        self.assertEqual(plan.dtb, Tree.parse(base_tree()).to_bytes())
        self.assertEqual(plan.warnings, [])

    def test_kernel8_fallback_and_no_initramfs_unless_asked(self):
        plan = self.plan(files(**{"kernel_2712.img": None}))
        self.assertEqual((plan.kernel, plan.initramfs), (b"K8", None))
        plan = self.plan(files("kernel=kernel8.img\nauto_initramfs=1\n"))
        self.assertEqual(plan.initramfs, b"I8")
        plan = self.plan(files("initramfs initramfs8,initramfs_2712 followkernel\n"))
        self.assertEqual(plan.initramfs, b"I8I2712")

    def test_overlay_and_dtparam_change_the_tree(self):
        plan = self.plan(files("dtparam=console_on\ndtoverlay=mark\n"))
        uart = Tree.parse(plan.dtb).find("/soc/serial@1")
        self.assertEqual(uart.string("status"), "okay")
        self.assertEqual(uart.string("lbst,mark"), "plain")
        self.assertEqual(plan.overlays, ["mark"])

    def test_the_stock_audio_line_is_not_a_warning_on_a_pi5(self):
        plan = self.plan(files("dtparam=audio=on\ndtparam=no_such_thing=on\n"))
        self.assertEqual(plan.warnings,
                         ["unknown device tree parameter 'no_such_thing'"])
        self.assertIn(("dtparam", "audio=on"), plan.ignored)

    def test_overlay_map_renames(self):
        rename = Tree()
        rename.root.add("mark").set("bcm2712", b"mark-pi5\0")
        plan = self.plan(files("dtoverlay=mark\n", **{
            "overlays/overlay_map.dtb": rename.to_bytes(),
            "overlays/mark-pi5.dtbo": overlay_blob("for pi5")}))
        uart = Tree.parse(plan.dtb).find("/soc/serial@1")
        self.assertEqual(uart.string("lbst,mark"), "for pi5")

    def test_missing_or_broken_overlay_only_warns(self):
        plan = self.plan(files("dtoverlay=gone\ndtoverlay=bad\ndtparam=nope=1\n",
                               **{"overlays/bad.dtbo": b"junk"}))
        self.assertEqual(plan.overlays, [])
        self.assertEqual(len(plan.warnings), 2)

    def test_os_prefix_is_used_only_when_complete(self):
        extra = {"b/kernel_2712.img": b"KB", "b/bcm2712-rpi-5-b.dtb": base_tree("b=1"),
                 "b/cmdline.txt": b"from-b\n", "b/overlays/mark.dtbo": overlay_blob("b")}
        plan = self.plan(files("os_prefix=b/\ndtoverlay=mark\n", **extra))
        self.assertEqual((plan.kernel, plan.cmdline), (b"KB", "b=1 from-b"))
        uart = Tree.parse(plan.dtb).find("/soc/serial@1")
        self.assertEqual(uart.string("lbst,mark"), "plain")
        plan = self.plan(files("os_prefix=none/\n"))
        self.assertEqual(plan.kernel, b"K2712")
        self.assertIn("os_prefix", plan.warnings[0])

    def test_unbootable_partitions_say_why(self):
        cases = {"config.txt": {"config.txt": None},
                 "kernel": {"kernel_2712.img": None, "kernel8.img": None},
                 "bcm2712-rpi-5-b.dtb": {"bcm2712-rpi-5-b.dtb": None}}
        for word, missing in cases.items():
            with self.subTest(word=word), self.assertRaisesRegex(FirmwareError, word):
                self.plan(files(**missing))
        with self.assertRaisesRegex(FirmwareError, "device_tree"):
            self.plan(files("device_tree=\n"))

    def test_write_puts_the_boot_files_in_a_directory(self):
        paths = self.plan(files("auto_initramfs=1\n")).write(self.tmp / "out")
        self.assertEqual(paths["kernel"].read_bytes(), b"K2712")
        self.assertEqual(paths["initramfs"].read_bytes(), b"I2712")
        self.assertTrue(paths["dtb"].stat().st_size)


if __name__ == "__main__":
    unittest.main()
