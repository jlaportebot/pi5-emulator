#!/usr/bin/env python3
"""Device tree blobs, overlays and ``__overrides__`` on small synthetic trees.

The expected trees of ``OracleTest`` come from ``dtc`` and ``dtmerge``.
"""
import shutil
import subprocess
import unittest

from fw_stubs import TempCase

from lobstervm.firmware import FirmwareError
from lobstervm.firmware.fdt import Tree
from lobstervm.firmware.overlay import apply_overlay, apply_params, remap

BASE_DTS = """/dts-v1/;
/memreserve/ 0x1000 0x200;
/ {
    compatible = "raspberrypi,5-model-b", "brcm,bcm2712";
    #address-cells = <1>;
    chosen { bootargs = "quiet"; };
    aliases { serial10 = "/soc/serial@7d001000"; console = "/soc/serial@7d001000"; };
    soc {
        uart: serial@7d001000 { status = "disabled"; reg = <0x7d001000 0x200>; };
        i2c: i2c@1000 {
            status = "disabled"; clock-frequency = <100000>; #address-cells = <1>;
        };
        gpio: gpio@2000 { phandle = <7>; };
    };
    __overrides__ {
        i2c = <&i2c>,"status";
        baud = <&i2c>,"clock-frequency:0";
    };
};
"""

OVERLAY_DTS = """/dts-v1/;
/plugin/;
/ {
    compatible = "brcm,bcm2712";
    fragment@0 {
        target = <&i2c>;
        __overlay__ {
            status = "okay";
            rtc: rtc@68 {
                compatible = "dallas,ds1307"; reg = <0x68>;
                interrupt-parent = <&gpio>; interrupts = <4 2>;
            };
        };
    };
    fragment@1 {
        target-path = "/soc";
        __overlay__ { extra: extra { peer = <&rtc>; mode = "a"; }; };
    };
    fragment@2 {
        target = <&uart>;
        __dormant__ { status = "okay"; };
    };
    fragment@3 {
        target-path = "/chosen";
        __overlay__ { bootargs = "foo=1"; };
    };
    fragment@4 {
        target = <&extra>;
        __overlay__ { inner = "merged inside the overlay"; };
    };
    __overrides__ {
        addr = <&rtc>,"reg:0";
        wakeup = <&rtc>,"wakeup-source?";
        noirq = <&rtc>,"no-irq!";
        label = <&rtc>,"label";
        mac = <&rtc>,"mac[";
        short = <&rtc>,"small.1", <&rtc>,"half;2", <&rtc>,"wide#0";
        uart = <0>,"=2";
        notuart = <0>,"!2";
        force = <0>,"+2";
        mode = <&extra>,"mode{a=alpha,b=bravo,c,='other one'}";
        pin = <&rtc>,"interrupts:0{x=",<1>,"y=",<&gpio>,"}";
        fixed = <&rtc>,"note=hello";
        cell = <&rtc>,"ref:0=",<&gpio>;
        named = <&rtc>,"name";
        state = <&rtc>,"status";
    };
    __exports__ { rtc; };
};
"""

PARAM_SETS = (
    [], [("addr", "0x50")], [("wakeup", "on")], [("noirq", "off")],
    [("label", "clock")], [("mac", "01:23:45")], [("short", "3")],
    [("uart", "yes")], [("uart", "off")], [("notuart", "no")], [("force", "1")],
    [("mode", "a")], [("mode", "c")], [("mode", "zzz")], [("pin", "y")],
    [("fixed", "x")], [("cell", "1")], [("named", "clock@1")], [("state", "off")],
    [("i2c", "off")], [("baud", "400000")],
)

needs_dtc = unittest.skipUnless(shutil.which("dtc"), "dtc is required")
needs_dtmerge = unittest.skipUnless(
    shutil.which("dtc") and shutil.which("dtmerge"), "dtc and dtmerge are required")


def compile_dts(source, path):
    subprocess.run(["dtc", "-@", "-q", "-I", "dts", "-O", "dtb", "-o", str(path), "-"],
                   input=source.encode(), check=True)
    return path.read_bytes()


def canonical(path):
    """The sorted source form of a blob, for comparing two trees."""
    return subprocess.run(["dtc", "-q", "-s", "-I", "dtb", "-O", "dts", str(path)],
                          check=True, capture_output=True, text=True).stdout


def sample_tree():
    tree = Tree()
    tree.reserve = [(0x1000, 0x200)]
    node = tree.root.add("soc")
    node.set("compatible", b"simple-bus\0")
    node.add("uart").set("phandle", (3).to_bytes(4, "big"))
    return tree


class BlobTest(unittest.TestCase):
    def test_roundtrip_keeps_order_values_and_reserve_map(self):
        blob = sample_tree().to_bytes()
        again = Tree.parse(blob)
        self.assertEqual(again.to_bytes(), blob)
        self.assertEqual(again.reserve, [(0x1000, 0x200)])
        self.assertEqual(again.find("/soc/uart").phandle, 3)
        self.assertEqual(again.max_phandle(), 3)
        self.assertEqual(again.find("/soc/uart").path, "/soc/uart")
        self.assertIsNone(again.find("/soc/none"))

    def test_bad_blobs_are_errors(self):
        blob = sample_tree().to_bytes()
        cases = {"magic": b"\0" * 4 + blob[4:], "short": blob[:30],
                 "truncated": blob[:-20],
                 "struct offset": blob[:8] + b"\xff" * 4 + blob[12:],
                 "string offset": blob[:12] + b"\x7f" * 4 + blob[16:]}
        for name, data in cases.items():
            with self.subTest(name=name), self.assertRaises(FirmwareError):
                Tree.parse(data)


class OverlayMapTest(unittest.TestCase):
    def setUp(self):
        self.map = Tree()
        self.map.root.add("vc4").set("bcm2712", b"vc4-pi5,cma=64\0")
        self.map.root.add("old").set("renamed", b"new\0")
        self.map.root.add("gone").set("deprecated", b"use x\0")
        self.map.root.add("pi4only").set("bcm2711", b"\0")
        self.map.root.add("same").set("bcm2712", b"\0")

    def test_names_and_parameters(self):
        self.assertEqual(remap(self.map, "vc4"), ("vc4-pi5", [("cma", "64")]))
        self.assertEqual(remap(self.map, "old"), ("new", []))
        self.assertEqual(remap(self.map, "same"), ("same", []))
        self.assertEqual(remap(self.map, "unlisted"), ("unlisted", []))
        self.assertEqual(remap(None, "x"), ("x", []))

    def test_unsupported_and_deprecated_are_errors(self):
        for name, word in (("gone", "deprecated"), ("pi4only", "not supported")):
            with self.assertRaisesRegex(FirmwareError, word):
                remap(self.map, name)


@needs_dtmerge
class MergeNameTest(unittest.TestCase):
    def test_a_name_without_address_merges_into_the_node_with_one(self):
        base, overlay = Tree(), Tree()
        base.root.add("soc").add("i2c@1000")
        fragment = overlay.root.add("fragment@0")
        fragment.set("target-path", b"/soc\0")
        fragment.add("__overlay__").add("i2c").set("status", b"okay\0")
        soc = apply_overlay(base, overlay, [], []).find("/soc")
        self.assertEqual(list(soc.children), ["i2c@1000"])
        self.assertEqual(soc.child("i2c").string("status"), "okay")


class OracleTest(TempCase):
    def setUp(self):
        super().setUp()
        self.base = compile_dts(BASE_DTS, self.tmp / "base.dtb")
        self.overlay = compile_dts(OVERLAY_DTS, self.tmp / "o.dtbo")

    def dtmerge(self, overlay, params):
        out = self.tmp / "theirs.dtb"
        subprocess.run(["dtmerge", str(self.tmp / "base.dtb"), str(out), overlay,
                        *[f"{k}={v}" for k, v in params]], check=True,
                       capture_output=True)
        return canonical(out)

    def ours(self, tree):
        path = self.tmp / "ours.dtb"
        path.write_bytes(tree.to_bytes())
        return canonical(path)

    def test_overlay_with_each_parameter_form_equals_dtmerge(self):
        for params in PARAM_SETS:
            with self.subTest(params=params):
                warnings = []
                tree = apply_overlay(Tree.parse(self.base), Tree.parse(self.overlay),
                                     params, warnings)
                self.assertEqual(warnings, [])
                self.assertEqual(self.ours(tree),
                                 self.dtmerge(str(self.tmp / "o.dtbo"), params))

    def test_base_parameters_equal_dtmerge(self):
        params = [("i2c", "on"), ("baud", "400000")]
        tree = Tree.parse(self.base)
        apply_params(tree, params, [])
        self.assertEqual(self.ours(tree), self.dtmerge("-", params))

    def test_unknown_and_invalid_parameters_only_warn(self):
        warnings = []
        tree = apply_overlay(Tree.parse(self.base), Tree.parse(self.overlay),
                             [("nope", "1"), ("addr", "lots")], warnings)
        self.assertEqual(len(warnings), 2)
        self.assertEqual(self.ours(tree), self.dtmerge(str(self.tmp / "o.dtbo"), []))

    def test_failed_overlay_leaves_the_base_alone(self):
        bad = compile_dts(OVERLAY_DTS.replace("<&uart>", "<&nosuchlabel>"),
                          self.tmp / "bad.dtbo")
        base = Tree.parse(self.base)
        before = base.to_bytes()
        with self.assertRaisesRegex(FirmwareError, "nosuchlabel"):
            apply_overlay(base, Tree.parse(bad), [], [])
        self.assertEqual(base.to_bytes(), before)


if __name__ == "__main__":
    unittest.main()
