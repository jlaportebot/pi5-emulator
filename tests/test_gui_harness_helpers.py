#!/usr/bin/env python3
"""Unit tests for the pure helpers of tools/gui_test_vm.py (no VM needed)."""
import itertools
import os
import signal
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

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
                patch.object(gui_test_vm, "CALC_RESULT_TIMEOUT_S", 0), \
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


class FakeLauncherVm:
    """Counts launcher clicks; logs a menu opening per click unless ``deaf``."""

    def __init__(self, deaf=False):
        self.deaf = deaf
        self.clicks = 0

    def click(self, x, y):
        self.clicks += 1

    def serial_bytes(self):
        return b"" if self.deaf else gui_test_vm.MENU_OPENED_MARKER * self.clicks


def no_sleep(_seconds):
    """Stand-in for time.sleep so polling tests run instantly."""


def fake_clock():
    """Stand-in for time.monotonic that advances one second per call."""
    ticks = itertools.count()
    return lambda: next(ticks)


class TestWaitMenuState(unittest.TestCase):
    def test_returns_true_once_a_late_paint_shows_the_menu(self):
        states = iter([False, False, True])
        with patch.object(gui_test_vm, "menu_is_open", lambda vm, path: next(states)), \
                patch.object(gui_test_vm.time, "sleep", no_sleep):
            self.assertTrue(gui_test_vm.wait_menu_state(None, Path("."), want_open=True))

    def test_times_out_when_the_state_never_arrives(self):
        with patch.object(gui_test_vm, "menu_is_open", lambda vm, path: False), \
                patch.object(gui_test_vm.time, "sleep", no_sleep), \
                patch.object(gui_test_vm.time, "monotonic", fake_clock()):
            self.assertFalse(gui_test_vm.wait_menu_state(None, Path("."), want_open=True,
                                                         timeout_s=3))


class TestOpenStartMenu(unittest.TestCase):
    def open_menu(self, vm, painted):
        with patch.object(gui_test_vm, "menu_is_open", side_effect=painted), \
                patch.object(gui_test_vm.time, "sleep", no_sleep), \
                patch.object(gui_test_vm.time, "monotonic", fake_clock()):
            return gui_test_vm.open_start_menu(vm, Path("."), "menu opens")

    def test_late_paint_is_waited_for_with_a_single_click(self):
        vm = FakeLauncherVm()
        self.assertTrue(self.open_menu(vm, [False] * 10 + [True]))
        self.assertEqual(vm.clicks, 1)

    def test_click_the_guest_never_logs_fails_without_a_retry(self):
        vm = FakeLauncherVm(deaf=True)
        self.assertFalse(self.open_menu(vm, [True]))
        self.assertEqual(vm.clicks, 1)


class TestPrintedFailureFailsTheTest(unittest.TestCase):
    def verdict(self, test):
        with patch.dict(gui_test_vm.TESTS, {"clock": test}), \
                patch.object(gui_test_vm, "ensure_shell"):
            return gui_test_vm.run_one_test(MagicMock(), "clock", MagicMock())

    def test_a_failed_check_cannot_be_hidden_by_the_return_value(self):
        def swallows(vm, path):
            gui_test_vm.report(False, "probe")
            return True

        self.assertFalse(self.verdict(swallows))

    def test_checks_that_all_pass_keep_the_pass(self):
        self.assertTrue(self.verdict(lambda vm, path: gui_test_vm.report(True, "probe")))


class FakeGuest:
    """Serial console of a guest whose background app is slow to start."""

    def __init__(self, later):
        self.log = b"[sched] PID 3 exited with code 0\n"
        self.later = iter(later)

    def serial_bytes(self):
        self.log += next(self.later, b"")
        return self.log

    def shell(self, command, timeout):
        self.log += b"run: /sd/guiapp spawned as PID 5 (background)\n"

    def send_line(self, text):
        self.log += b"Uptime: 1s\n"


class TestBackgroundApp(unittest.TestCase):
    WINDOW = b"[wm] Created window id=7 'EL0 App'\n"
    EXIT = b"[sched] bg PID 5 exited with code 0\n"

    def run_test(self, later):
        with patch.object(gui_test_vm.time, "sleep", no_sleep), \
                patch.object(gui_test_vm.time, "monotonic", fake_clock()):
            return gui_test_vm.test_bg_app(FakeGuest(later), Path("."))

    def test_window_and_exit_that_arrive_late_pass(self):
        self.assertTrue(self.run_test([b""] * 20 + [self.WINDOW] + [b""] * 20 + [self.EXIT]))

    def test_an_earlier_apps_exit_line_does_not_count(self):
        self.assertFalse(self.run_test([self.WINDOW]))


class SlowShell:
    """Answers ``uptime`` only after ``delay`` looks at the serial log."""

    silences = 0
    out_dir = Path("out")
    tmpdir = None

    def __init__(self, delay):
        self.delay = delay
        self.lines = []

    def send_line(self, text):
        self.lines.append(text)

    def type_serial(self, text):
        self.lines.append(text)

    def serial_bytes(self):
        self.delay -= 1
        return b"Uptime: 9s\n" if self.lines and self.delay < 0 else b""


class TestEnsureShell(unittest.TestCase):
    def setUp(self):
        failed = patch.object(gui_test_vm, "FAILED_CHECKS", [])
        self.failed = failed.start()
        self.addCleanup(failed.stop)

    def handshake(self, delay, alive=False, answered_meanwhile=False, run=None):
        vm = SlowShell(delay)

        def collect(silent_vm, _directory):
            silent_vm.lines.append("<evidence>")
            if answered_meanwhile:
                silent_vm.delay = 0
            return gui_test_vm.silent_evidence.Evidence(clock_moved=alive, uart_fifo_empty=alive)

        with patch.object(gui_test_vm.time, "sleep", no_sleep), \
                patch.object(gui_test_vm.time, "monotonic", fake_clock()), \
                patch.object(gui_test_vm.silent_evidence, "collect", collect):
            (run or gui_test_vm.ensure_shell)(vm)
        return vm.lines

    def test_slow_guest_is_sent_one_line_only(self):
        self.assertEqual(self.handshake(delay=10), ["uptime"])
        self.assertEqual(self.failed, [])

    def test_long_silence_is_recorded_before_ctrl_c_and_one_more_line(self):
        self.assertEqual(self.handshake(delay=40),
                         ["uptime", "<evidence>", gui_test_vm.CTRL_C, "uptime"])
        self.assertEqual(len(self.failed), 1)
        self.assertRegex(self.failed[0], r"^guest shell went silent \(evidence: .*silent-1\)$")

    def test_answer_during_collection_sends_no_ctrl_c_but_still_fails(self):
        lines = self.handshake(delay=40, answered_meanwhile=True)
        self.assertEqual(lines, ["uptime", "<evidence>"])
        self.assertRegex(self.failed[0], "^guest shell went silent")

    def test_late_answer_from_a_live_guest_is_named_late_and_fails(self):
        self.handshake(delay=40, alive=True, answered_meanwhile=True)
        self.assertRegex(self.failed[0], r"^guest shell answered late \(\d+ s\)")

    def test_a_recovered_silence_fails_the_test_and_the_junit_file(self):
        junit = gui_test_vm.JUnitBuilder()

        def run(vm):
            with patch.dict(gui_test_vm.TESTS, {"clock": lambda *_: True}):
                self.assertFalse(gui_test_vm.run_one_test(vm, "clock", junit))

        self.handshake(delay=40, run=run)
        failure = junit.testsuite.find("testcase/failure")
        self.assertIn("guest shell went silent", failure.get("message"))

    def test_silence_while_booting_reaches_exit_code_and_junit(self):
        vm = MagicMock()
        vm.start.side_effect = lambda: self.failed.append("guest shell went silent (x)")
        args = MagicMock(test="clock", junit=os.devnull)
        junit = gui_test_vm.JUnitBuilder()
        with patch.object(gui_test_vm, "HarnessVM", return_value=vm), \
                patch.object(gui_test_vm, "JUnitBuilder", return_value=junit), \
                patch.object(gui_test_vm, "run_one_test", return_value=True):
            self.assertEqual(gui_test_vm.run_tests(args), 1)
        failure = junit.testsuite.find("testcase/failure")
        self.assertIn("went silent", failure.get("message"))


class TestRestartClean(unittest.TestCase):
    def restart(self, forced):
        vm = gui_test_vm.HarnessVM("probe", kernel="kernel8.img")
        vm.machine = MagicMock()
        vm.machine.stop.return_value = forced
        vm.machine.is_running.return_value = False
        with patch.object(vm, "_boot") as boot, patch.object(vm, "_save_serial_log"):
            try:
                vm.restart_clean()
            finally:
                boot.assert_called_once_with()

    def test_clean_shutdown_passes(self):
        self.restart(forced=False)

    def test_forced_poweroff_fails_after_booting_again(self):
        with self.assertRaisesRegex(gui_test_vm.VmError, "forced"):
            self.restart(forced=True)


class TestStopSignals(unittest.TestCase):
    def setUp(self):
        for name in gui_test_vm.STOP_SIGNAL_NAMES:
            number = getattr(signal, name, None)
            if number is not None:
                self.addCleanup(signal.signal, number, signal.getsignal(number))
                signal.signal(number, signal.SIG_DFL)

    def run_interrupted(self, during_test):
        """Run the harness on a fake VM whose only test calls ``during_test``."""
        vm = MagicMock()
        args = MagicMock(test="clock", junit=os.devnull)
        with patch.object(gui_test_vm, "HarnessVM", return_value=vm), \
                patch.object(gui_test_vm, "run_one_test", side_effect=during_test):
            gui_test_vm.exit_on_stop_signals()
            with self.assertRaises(BaseException) as raised:
                gui_test_vm.run_tests(args)
        return vm, raised.exception

    def test_sigterm_still_stops_the_vm(self):
        vm, error = self.run_interrupted(lambda *_: signal.raise_signal(signal.SIGTERM))
        vm.stop.assert_called_once_with()
        self.assertEqual(error.code, gui_test_vm.SIGNAL_EXIT_BASE + signal.SIGTERM)

    def test_unexpected_exception_still_stops_the_vm(self):
        vm, error = self.run_interrupted(ZeroDivisionError)
        vm.stop.assert_called_once_with()
        self.assertIsInstance(error, ZeroDivisionError)

    def test_signal_during_teardown_waits_for_it_to_finish(self):
        finished = []

        def slow_stop():
            signal.raise_signal(signal.SIGTERM)
            finished.append(True)

        gui_test_vm.exit_on_stop_signals()
        with self.assertRaises(SystemExit), gui_test_vm.procctl.deferred_signals():
            slow_stop()
        self.assertEqual(finished, [True])


if __name__ == "__main__":
    unittest.main()
