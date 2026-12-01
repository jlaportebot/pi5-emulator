#!/usr/bin/env python3
"""Unit tests for the pure helpers of tools/gui_test_vm.py (no VM needed)."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tools"))

import gui_test_vm

SERIAL_WITH_WINDOWS = (
    b"[boot] x\n[wm] Created window id=1 'Welcome to LobsterOS'\n"
    b"app files\n[wm] Created window id=2 'File Manager'\napp: launched files\n")


class TestParseWindowTitles(unittest.TestCase):
    def test_returns_titles_in_creation_order(self):
        self.assertEqual(gui_test_vm.parse_window_titles(SERIAL_WITH_WINDOWS),
                         ["Welcome to LobsterOS", "File Manager"])

    def test_empty_serial_has_no_windows(self):
        self.assertEqual(gui_test_vm.parse_window_titles(b""), [])

    def test_ignores_unrelated_lines_and_bad_utf8(self):
        serial = b"[wm] Step 1\n[wm] Created window id=7 'Caf\xe9'\n"
        self.assertEqual(gui_test_vm.parse_window_titles(serial), ["Caf�"])


class TestAppWindowTitles(unittest.TestCase):
    def test_welcome_is_not_an_application(self):
        titles = ["Welcome to LobsterOS", "Calculator"]
        self.assertEqual(gui_test_vm.app_window_titles(titles), ["Calculator"])

    def test_only_welcome_leaves_nothing(self):
        self.assertEqual(gui_test_vm.app_window_titles(["Welcome to LobsterOS"]), [])


class TestCountTextLines(unittest.TestCase):
    def make_image(self, bright_rows):
        from PIL import Image
        img = Image.new("RGB", (20, 40), (0, 0, 0))
        for y in bright_rows:
            for x in range(20):
                img.putpixel((x, y), (255, 255, 255))
        return img

    def test_counts_separate_bands(self):
        img = self.make_image([2, 3, 4, 5, 6, 12, 13, 14, 15, 16])
        self.assertEqual(gui_test_vm.count_text_lines(img, (0, 20, 0, 40)), 2)

    def test_fragment_below_a_line_is_not_a_line(self):
        img = self.make_image([2, 3, 4, 5, 6, 7, 8, 11])
        self.assertEqual(gui_test_vm.count_text_lines(img, (0, 20, 0, 40)), 1)

    def test_lines_one_pixel_apart_are_two_lines(self):
        img = self.make_image([2, 3, 4, 5, 6, 8, 9, 10, 11, 12])
        self.assertEqual(gui_test_vm.count_text_lines(img, (0, 20, 0, 40)), 2)

    def test_blank_area_has_no_lines(self):
        img = self.make_image([])
        self.assertEqual(gui_test_vm.count_text_lines(img, (0, 20, 0, 40)), 0)

    def test_box_limits_the_scan(self):
        img = self.make_image([2, 3, 4, 5, 6, 30, 31, 32, 33, 34])
        self.assertEqual(gui_test_vm.count_text_lines(img, (0, 20, 20, 40)), 1)


class FakeCalcVm:
    """Records key chords; the guest shows Error only for ``working_mods``."""

    def __init__(self, working_mods):
        self.working_mods = working_mods
        self.chords = []

    def key(self, scancode, mods=""):
        self.chords.append((scancode, mods))


class TestEnterPercentExpression(unittest.TestCase):
    def run_with(self, working_mods):
        vm = FakeCalcVm(working_mods)

        def display(_vm):
            return "Error" if vm.chords[-3][1] == vm.working_mods else "5550"

        with patch.object(gui_test_vm, "ensure_shell"), \
                patch.object(gui_test_vm, "calc_display", side_effect=display), \
                patch.object(gui_test_vm.time, "sleep"):
            return vm, gui_test_vm.enter_percent_expression(vm)

    def test_shift_is_tried_first_on_fixed_kernels(self):
        vm, (display, mods) = self.run_with("shift")
        self.assertEqual((display, mods), ("Error", "shift"))
        self.assertEqual(sum(1 for _, m in vm.chords if m == "ctrl"), 0)

    def test_falls_back_to_ctrl_on_legacy_kernels(self):
        _vm, (display, mods) = self.run_with("ctrl")
        self.assertEqual((display, mods), ("Error", "ctrl"))

    def test_reports_failure_when_neither_chord_works(self):
        _vm, (display, mods) = self.run_with("alt")
        self.assertEqual((display, mods), ("5550", "ctrl"))


class TestParseSpawnedPid(unittest.TestCase):
    def test_parses_spawned_pid(self):
        serial = b"run: /apps/hello spawned as PID 42 (background)\n"
        self.assertEqual(gui_test_vm.parse_spawned_pid(serial), 42)

    def test_returns_none_without_spawn_line(self):
        self.assertIsNone(gui_test_vm.parse_spawned_pid(b"pkg installed hello\n"))


class TestCalculatorWindowRect(unittest.TestCase):
    def test_returns_calculator_position(self):
        wins = (
            "wins: 3 windows (focused id=5)\n"
            "wins: id=3 'Files' at (320,32) 960x640\n"
            "wins: id=5 'Calculator' at (160,140) 300x400\n"
            "wins: id=6 'Browser' at (256,0) 1024x672\n"
        )
        self.assertEqual(gui_test_vm.calculator_window_rect(wins), (160, 140))

    def test_returns_none_without_calculator(self):
        self.assertIsNone(gui_test_vm.calculator_window_rect("wins: 1 windows\n"))


if __name__ == "__main__":
    unittest.main()


class FakeLauncherVm:
    """Counts launcher clicks; menu visibility comes from the patched probe."""

    def __init__(self):
        self.clicks = 0

    def click(self, x, y):
        self.clicks += 1


def no_sleep(_seconds):
    """Stand-in for time.sleep so polling tests run instantly."""


class TestWaitMenuState(unittest.TestCase):
    def test_returns_true_once_a_late_paint_shows_the_menu(self):
        states = iter([False, False, True])
        with patch.object(gui_test_vm, "menu_is_open", lambda vm, path: next(states)), \
                patch.object(gui_test_vm.time, "sleep", no_sleep):
            self.assertTrue(gui_test_vm.wait_menu_state(None, Path("."), want_open=True))

    def test_times_out_when_the_state_never_arrives(self):
        clock = iter(range(100))
        with patch.object(gui_test_vm, "menu_is_open", lambda vm, path: False), \
                patch.object(gui_test_vm.time, "sleep", no_sleep), \
                patch.object(gui_test_vm.time, "monotonic", lambda: next(clock)):
            self.assertFalse(gui_test_vm.wait_menu_state(None, Path("."), want_open=True,
                                                         timeout_s=3))


class TestOpenStartMenu(unittest.TestCase):
    def test_slow_paint_does_not_trigger_a_second_toggle_click(self):
        vm = FakeLauncherVm()
        states = iter([False, True])
        with patch.object(gui_test_vm, "menu_is_open", lambda v, path: next(states)), \
                patch.object(gui_test_vm.time, "sleep", no_sleep):
            self.assertTrue(gui_test_vm.open_start_menu(vm, Path("."), "menu opens"))
        self.assertEqual(vm.clicks, 1)

    def test_clicks_again_after_a_missed_click(self):
        vm = FakeLauncherVm()
        with patch.object(gui_test_vm, "wait_menu_state", side_effect=[False, True]):
            self.assertTrue(gui_test_vm.open_start_menu(vm, Path("."), "menu opens"))
        self.assertEqual(vm.clicks, 2)

    def test_gives_up_after_the_attempt_limit(self):
        vm = FakeLauncherVm()
        with patch.object(gui_test_vm, "wait_menu_state", return_value=False):
            self.assertFalse(gui_test_vm.open_start_menu(vm, Path("."), "menu opens"))
        self.assertEqual(vm.clicks, gui_test_vm.MENU_OPEN_ATTEMPTS)
