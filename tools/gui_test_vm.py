#!/usr/bin/env python3
"""
LobsterOS GUI test harness on the lobstervm Machine API (E2.5).

Boots a throwaway VM with a qcow2 overlay on the pristine base image,
drives the desktop via HMP, captures screendumps, and asserts pixel
conditions with PIL. Produces a JUnit-style XML summary.

This is the one GUI harness (tools/gui_test.py only forwards here).
Commands that return to the shell prompt go through Machine.shell();
foreground GUI apps and REPL input are TYPED without waiting
(Machine.send_line) and the expected evidence is polled for afterwards.

The desktop boots clean: no app windows, only a one-time Welcome window.
Apps are launched with the guest `app <name>` command.

Usage:
  python3 gui_test_vm.py [--test name] [--junit path] [--output-dir dir]
"""
import argparse
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path

# Ensure we can import lobstervm from the repo root
REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from lobstervm import Machine, VmConfig, VmError, VmStore
from lobstervm import accel, paths, procctl
import silent_evidence

try:
    from PIL import Image
except ImportError:
    Image = None

PILLOW_MISSING_MESSAGE = "error: Pillow is required for pixel assertions (pip install pillow)"


def _default_kernel():
    """Resolve lazily so --help works without the components present."""
    try:
        return str(paths.default_kernel())
    except paths.MissingComponent:
        return "kernel8.img"


DEFAULT_KERNEL = _default_kernel()

DESKTOP_READY_MARKER = b"desktop-ready"
LOGIN_WAIT_MARKER = b"waiting for login"
UPTIME_MARKER = b"Uptime:"
EXITED_MARKER = b"exited with code"
PYTHON_EXIT_MARKER = b"interpreter exited"
CTRL_C = "\x03"
CTRL_D = "\x04"
BOOT_TIMEOUT_S = 240.0
# A guest that is asked to shut down is given this long before the plug is pulled.
SHUTDOWN_TIMEOUT_S = 120.0
MOUSE_LEFT = 1

# Shell handshake: the cooperative EL0 demo can keep the shell busy for ~2
# minutes under TCG, so the handshake must tolerate that.
SHELL_READY_TIMEOUT_S = 150.0
PKG_INSTALL_TIMEOUT_S = 180.0
# The guest echoes but discards a line typed while another is still pending
# (kernel serial_input), so the handshake resends only after a long silence.
SHELL_RESEND_S = 30.0
# Serial silence that shows a resent handshake line is no longer pending.
SHELL_QUIET_S = 3.0

# Every wait below ends as soon as the guest shows the state; the number only
# bounds how long a real failure takes. Sized for a host at load 30.
EL0_EXIT_TIMEOUT_S = 600.0  # the 600-frame demo app
BG_WINDOW_TIMEOUT_S = 90.0
PYTHON_TIMEOUT_S = 90.0
SPAWN_TIMEOUT_S = 90.0

# Input pacing, mirroring the legacy harness (mouse move settle, press
# duration, post-release settle, post-key settle).
MOVE_SETTLE_S = 0.2
CLICK_HOLD_S = 0.15
CLICK_SETTLE_S = 0.4
KEY_SETTLE_S = 0.25

# Fixed screen geometry and colours of the 1920x1080 desktop.
LAUNCHER_XY = (25, 1060)
PANEL_RGB = (17, 30, 45)
# The taskbar is translucent over the wallpaper, so its pixels vary slightly.
PANEL_TOLERANCE = 12
MENU_RGB = (26, 38, 52)
WINDOW_RGB = (30, 30, 46)
EL0_IGNORED_RGB = [(30, 30, 46), (0, 0, 0), (56, 63, 79)]
EL0_REGION = (70, 340, 630, 810)  # x0, x1, y0, y1
EL0_RENDER_MIN_PX = 2000
EL0_GONE_MAX_PX = 500
EL0_CLICK_MIN_WHITE_PX = 30
EL0_CLICK_XY = (200, 715)
RESIZED_SIZE = (1280, 720)
RESIZED_PANEL_XY = (640, 700)

# Clean-boot desktop (1920x1080). Every XY is a screen pixel.
WELCOME_TITLE = "Welcome to LobsterOS"
WELCOME_FIRST_BOOT_MARKER = b"[welcome] First boot detected"
WELCOME_SKIPPED_MARKER = b"[welcome] Welcome already seen, skipping"
WELCOME_CLOSE_XY = (1197, 377)    # red close button of the centred Welcome window
WINS_TIMEOUT_S = 90.0
# Files window body probe per window title: the O4.2 "Files" app has a dark list body;
# kernels before it opened a "File Manager" with a white list.
FILES_BODY_PROBES = {
    "Files": ((900, 400), (30, 30, 46)),
    "File Manager": ((550, 300), (246, 248, 250)),
}
CALC_TITLE_XY = (260, 154)        # Calculator title bar (focus target)
TERMINAL_TITLE_XY = (400, 94)     # Terminal title bar (focus target)
TERMINAL_BODY = (104, 816, 128, 576)  # x0, x1, y0, y1 of the Terminal text area
# x-height of the 13 px mono face is ~7 rows; descender and accent fragments of
# anti-aliased text are 1-3 rows and must not count as a text line.
MIN_TEXT_BAND_ROWS = 5
TEXT_RGB_SUM_MIN = 450            # brightness sum separating glyphs from background
TERMINAL_BANNER_MAX_LINES = 4     # welcome banner is 3 text lines; a log leak is far more
APP_LAUNCHED_MARKER = "app: launched"
WINDOW_TITLE_RE = re.compile(rb"\[wm\] Created window id=\d+ '([^']*)'")
FILES_TITLES = ("Files", "File Manager")  # current kernels first, then pre-O4.2 ones
CALC_TITLE = "Calculator"
SETTINGS_TITLE = "Settings"

# `dialog confirm` / `dialog result`: the guest prints exactly these results.
DIALOG_CONFIRM = "dialog confirm Proceed?"
DIALOG_TRUE = "Confirm(true)"
DIALOG_FALSE = "Confirm(false)"

# `deskicons` output: `deskicon N app:<Name> cell=(..) at (.., ..)`.
DESKICON_MIN_ENTRIES = 4
DESKICON_TERMINAL = "Terminal"
DESKICON_FILES = "Files"

# Persistence check: known content written through the guest shell, survived on disk.
PERSIST_FILE = "/home/user/harness_persist.txt"
PERSIST_CONTENT = "harness-persist-42"

# Browser navigation through the guest shell.
BROWSER_URL = "http://example.com"
BROWSER_TITLE = "Browser"
# Host-side fsck of the guest disk image (O6.1 regression guard).
E2FSCK = shutil.which("e2fsck") or "/sbin/e2fsck"
TERMINAL_TITLE = "Terminal"
APP_LAUNCH_TIMEOUT_S = 90.0
KEY_SC = {"h": 0x23, "e": 0x12, "l": 0x26, "5": 0x06, "0": 0x0B, "enter": 0x1C,
          "esc": 0x01, "c": 0x2E}
CALC_RESULT_TIMEOUT_S = 15.0
CALC_STATE_PREFIX = "Calculator state: display="
CALC_ERROR_DISPLAY = "Error"
# Shift+5 types '%'. Kernels with the HID modifier fix read Shift correctly;
# older ones swap QEMU's Shift and Ctrl bits, so "ctrl" produced Shift there.
# Try the correct chord first and fall back for older kernels.
PERCENT_MODS_ORDER = ("shift", "ctrl")
LEGACY_MODS = "ctrl"
LEGACY_KERNEL_NOTE = "[note] kernel predates the HID modifier fix"
MENU_PROBE_POINTS = ((150, 900), (300, 750))
MENU_TOLERANCE = 20  # the bare desktop is within 30 of the menu colour, so stay well under
MENU_OPENED_MARKER = b"[wm] Start menu open"
# A loaded TCG host shows the result of input seconds late (5 s measured at
# load 25). Waits end as soon as the state arrives; this only bounds a failure.
STATE_TIMEOUT_S = 60.0
STATE_POLL_S = 0.25

# Ctrl+C check: what the Terminal line holds is read back through the clipboard.
CLIPBOARD_SEED = "harness-seed"
SHIFTED_LINE = "He"
LINE_AFTER_CANCEL = "l"

# Labels of every check reported as failed: a test that printed one has failed.
FAILED_CHECKS = []

# Signals that must end the run through the normal teardown.
STOP_SIGNAL_NAMES = ("SIGINT", "SIGTERM", "SIGHUP")
SIGNAL_EXIT_BASE = 128


# ─── Helpers ─────────────────────────────────────────────────────────

def serial_count(vm, marker: bytes) -> int:
    return vm.serial_bytes().count(marker)


def wait_count_above(vm, marker: bytes, baseline: int, timeout: float) -> bool:
    """Poll until ``marker`` occurs more than ``baseline`` times on serial."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if serial_count(vm, marker) > baseline:
            return True
        time.sleep(0.5)
    return serial_count(vm, marker) > baseline


def wait_until(predicate, timeout_s: float = STATE_TIMEOUT_S) -> bool:
    """Poll ``predicate`` until it is true or ``timeout_s`` has passed."""
    deadline = time.monotonic() + timeout_s
    while not predicate():
        if time.monotonic() >= deadline:
            return False
        time.sleep(STATE_POLL_S)
    return True


def ensure_shell(vm, timeout: float = SHELL_READY_TIMEOUT_S) -> None:
    """Bring the guest back to an idle shell (legacy ``wait_ready`` handshake).

    Types ``uptime`` once and waits: the guest may be slow, and typing again
    would leave a line in flight that makes it discard the next command. After
    a long silence the guest's state is saved (``collect_silence``). The silence
    is a failed check even if the guest recovers. Unless the answer has arrived
    by then, Ctrl+C is sent once, to leave a REPL or abort a half-typed line,
    and ``uptime`` is typed again.
    """
    start = asked = time.monotonic()
    before = serial_count(vm, UPTIME_MARKER)
    sent = 0
    while time.monotonic() - start < timeout:
        vm.send_line("uptime")
        sent += 1
        if wait_count_above(vm, UPTIME_MARKER, before, SHELL_RESEND_S):
            if sent > 1:
                wait_serial_quiet(vm)
            return
        if sent == 1:
            spent, evidence, directory = collect_silence(vm)
            start += spent  # collecting does not count against the timeout
            answered = serial_count(vm, UPTIME_MARKER) > before
            report_silence(evidence, directory, answered, time.monotonic() - asked)
            if answered:
                return
            print("[harness] guest shell silent, sending Ctrl+C")
            vm.type_serial(CTRL_C)
    raise VmError(f"guest shell did not answer 'uptime' within {timeout:.0f}s")


def collect_silence(vm) -> tuple:
    """Save the silent guest's state: (seconds it took, evidence, directory)."""
    begun = time.monotonic()
    vm.silences += 1
    directory = vm.out_dir / f"silent-{vm.silences}"
    print(f"[harness] guest shell silent, saving its state to {directory}")
    evidence = silent_evidence.collect(vm, directory)
    return time.monotonic() - begun, evidence, directory


def report_silence(evidence, directory: Path, answered: bool, waited_s: float) -> None:
    """Record the failed check for a silence, whether or not the guest recovered."""
    alive = evidence.clock_moved and evidence.uart_fifo_empty
    if answered and alive:
        report(False, f"guest shell answered late ({waited_s:.0f} s) (evidence: {directory})")
    else:
        report(False, f"guest shell went silent (evidence: {directory})")


def wait_serial_quiet(vm) -> None:
    """Wait until the guest has printed nothing for SHELL_QUIET_S."""
    last = [len(vm.serial_bytes()), time.monotonic()]

    def quiet():
        size = len(vm.serial_bytes())
        if size != last[0]:
            last[:] = [size, time.monotonic()]
        return time.monotonic() - last[1] >= SHELL_QUIET_S

    wait_until(quiet)


def parse_window_titles(serial: bytes) -> list:
    """Titles of the windows the window manager logged on serial, in order."""
    return [t.decode("utf-8", "replace") for t in WINDOW_TITLE_RE.findall(serial)]


def app_window_titles(titles: list) -> list:
    """Titles that are real applications (the first-run Welcome is not one)."""
    return [t for t in titles if t != WELCOME_TITLE]


def calculator_window_rect(wins_output: str) -> tuple[int, int] | None:
    """Return the (left, top) of the Calculator window from `wins` output, or None."""
    match = re.search(r"id=\d+ 'Calculator' at \((\d+),(\d+)\)", wins_output)
    return (int(match.group(1)), int(match.group(2))) if match else None


def count_text_lines(img, box, threshold: int = TEXT_RGB_SUM_MIN) -> int:
    """Number of text lines (bands of bright rows at least MIN_TEXT_BAND_ROWS tall) in box."""
    x0, x1, y0, y1 = box
    bands, run = 0, 0
    for y in range(y0, y1):
        has_text = any(sum(img.getpixel((x, y))) > threshold for x in range(x0, x1, 2))
        run = run + 1 if has_text else 0
        if run == MIN_TEXT_BAND_ROWS:
            bands += 1
    return bands


def load_image(vm, path: Path):
    vm.screenshot(path)
    return Image.open(path).convert("RGB")


def expect(vm, checks: list, label: str, tmp_path: Path) -> bool:
    """checks: list of (x, y, (r,g,b), tol). Dumps until they hold or time out."""
    fails = []

    def painted():
        img = load_image(vm, tmp_path / "lb-expect.ppm")
        fails.clear()
        for (x, y, rgb, tol) in checks:
            got = img.getpixel((x, y))
            if not all(abs(got[i] - rgb[i]) <= tol for i in range(3)):
                fails.append(f"({x},{y}) want≈{rgb} got {got}")
        return not fails

    if wait_until(painted):
        return report(True, label)
    report(False, label)
    for f in fails:
        print("      " + f)
    return False


def report(ok: bool, message: str) -> bool:
    """Print a check's final verdict; call it once, after any waiting or retrying."""
    if not ok:
        FAILED_CHECKS.append(message)
    print(f"[{'PASS' if ok else 'FAIL'}] {message}")
    return ok


def count_bright(img, box, threshold: int, step: int = 2) -> int:
    x0, x1, y0, y1 = box
    return sum(1 for y in range(y0, y1, step) for x in range(x0, x1, step)
               if sum(img.getpixel((x, y))) > threshold)


def count_gradient_px(img) -> int:
    """Colourful (non-grey, non-background) pixels in the EL0 window area."""
    x0, x1, y0, y1 = EL0_REGION
    width, height = img.size

    def colorful(px):
        c = img.getpixel(px)
        return c not in EL0_IGNORED_RGB and abs(c[0] - c[1]) + abs(c[1] - c[2]) > 50

    return sum(1 for y in range(y0, min(y1, height - 2), 3)
               for x in range(x0, min(x1, width - 2), 3)
               if colorful((x, y)))


def count_white_px(img) -> int:
    x0, x1, y0, y1 = EL0_REGION
    width, height = img.size
    return sum(1 for y in range(y0, min(y1, height - 2), 2)
               for x in range(x0, min(x1, width - 2), 2)
               if img.getpixel((x, y)) == (255, 255, 255))


# ─── Test implementations ────────────────────────────────────────────

def test_start_menu(vm, tmp_path: Path) -> bool:
    """Click the launcher, expect the start menu panel to appear."""
    ok = open_start_menu(vm, tmp_path, "start menu opens on launcher click")
    if ok:
        img = load_image(vm, tmp_path / "lb-sm.ppm")
        bright = count_bright(img, (0, 400, 700, 1040), 600)
        ok = report(bright > 20, f"menu labels render ({bright} px)")
    return close_start_menu(vm, tmp_path) and ok


def menu_is_open(vm, tmp_path: Path) -> bool:
    """True when every start-menu probe pixel shows the menu background."""
    img = load_image(vm, tmp_path / "lb-menu.ppm")
    return all(
        all(abs(img.getpixel(point)[i] - MENU_RGB[i]) <= MENU_TOLERANCE for i in range(3))
        for point in MENU_PROBE_POINTS)


def close_start_menu(vm, tmp_path: Path) -> bool:
    """Close the menu like a user: click the start button again."""
    if not menu_is_open(vm, tmp_path):
        return report(True, "start menu already closed")
    vm.click(*LAUNCHER_XY)
    return report(wait_menu_state(vm, tmp_path, want_open=False),
                  "start menu closes on second launcher click")


def wait_menu_state(vm, tmp_path: Path, want_open: bool,
                    timeout_s: float = STATE_TIMEOUT_S) -> bool:
    """Poll the menu probes until the menu is (or is not) shown, or time runs out."""
    return wait_until(lambda: menu_is_open(vm, tmp_path) == want_open, timeout_s)


def open_start_menu(vm, tmp_path: Path, label: str) -> bool:
    """Click the launcher once; wait for the guest to act, then for the paint.

    No second click: the launcher toggles, and a click the guest never logs is
    a guest bug that a retry would hide.
    """
    before = serial_count(vm, MENU_OPENED_MARKER)
    vm.click(*LAUNCHER_XY)
    if not wait_until(lambda: serial_count(vm, MENU_OPENED_MARKER) > before):
        return report(False, f"{label}: the guest logged no menu opening for the click")
    return report(wait_menu_state(vm, tmp_path, want_open=True), label)


def test_start_menu_esc(vm, tmp_path: Path) -> bool:
    """Esc closes the start menu (O3.3)."""
    if not open_start_menu(vm, tmp_path, "start menu open for the Esc check"):
        return False
    vm.key(KEY_SC["esc"])
    closed = wait_menu_state(vm, tmp_path, want_open=False)
    if not closed:
        close_start_menu(vm, tmp_path)
    return report(closed, "Esc closes the start menu")


def test_panel_clock(vm, tmp_path: Path) -> bool:
    """The panel clock must render text right of the tray."""
    expect(vm, [(900, 1070, PANEL_RGB, 40)], "panel painted", tmp_path)
    img = load_image(vm, tmp_path / "lb-clock.ppm")
    bright = count_bright(img, (1700, 1920, 1050, 1075), 450, step=1)
    return report(bright > 20, f"clock text visible ({bright} px)")


def launch_app_titled(vm, name: str, titles: tuple):
    """Run `app <name>`; the first of `titles` the guest logged a window for, or None."""
    offset = len(vm.serial_bytes())
    vm.shell(f"app {name}", timeout=APP_LAUNCH_TIMEOUT_S)
    time.sleep(1.0)  # let the compositor paint the new window
    serial = vm.serial_bytes()[offset:]
    launched = report(APP_LAUNCHED_MARKER.encode() in serial, f"app {name}: guest reports launched")
    logged = parse_window_titles(serial)
    title = next((t for t in titles if t in logged), None)
    created = report(title is not None, f"app {name}: window created (wanted one of {titles}, saw {logged})")
    return title if launched and created else None


def launch_app(vm, name: str, title: str) -> bool:
    """Run `app <name>`; true if the guest says launched and logs the window."""
    return launch_app_titled(vm, name, (title,)) is not None


def test_apps_alive(vm, tmp_path: Path) -> bool:
    """Clean boot: no app windows at boot, panel alive, then `app files` opens one."""
    boot_apps = app_window_titles(vm.boot_titles)
    clean = report(not boot_apps, f"no application windows at boot (saw {boot_apps})")
    panel = expect(vm, [(900, 1070, PANEL_RGB, 30)], "panel alive", tmp_path)
    title = launch_app_titled(vm, "files", FILES_TITLES)
    vm.screenshot(vm.out_dir / "files.png")
    visible = False
    if title is not None:
        body_xy, body_rgb = FILES_BODY_PROBES[title]
        visible = expect(vm, [(*body_xy, body_rgb, 10)], f"{title} window on screen", tmp_path)
    return clean and panel and title is not None and visible


def probe_el0_window(vm, tmp_path: Path):
    """Screendump until the EL0 window shows; returns (hits, image)."""
    seen = []

    def rendered():
        img = load_image(vm, tmp_path / "lb-el0-try.ppm")
        seen.append((count_gradient_px(img), img))
        return seen[-1][0] > EL0_RENDER_MIN_PX

    wait_until(rendered)
    return seen[-1]


def click_el0_window(vm, tmp_path: Path, height: int) -> int:
    """Click the window; wait for the white cross the app draws."""
    vm.click(EL0_CLICK_XY[0], min(EL0_CLICK_XY[1], height - 40))
    whites = [0]

    def drawn():
        whites.append(count_white_px(load_image(vm, tmp_path / "lb-el0-post.ppm")))
        return whites[-1] > EL0_CLICK_MIN_WHITE_PX

    wait_until(drawn)
    return whites[-1]


def test_el0_app(vm, tmp_path: Path) -> bool:
    """Start the EL0 GUI app, verify its window renders, click it."""
    offset = len(vm.serial_bytes())
    # `run /sd/guiapp` keeps the console until the app exits, so the line is
    # typed once and the screen is polled instead of using shell().
    vm.send_line("run /sd/guiapp")
    hits, img = probe_el0_window(vm, tmp_path)
    if not report(hits > EL0_RENDER_MIN_PX, f"EL0 window renders ({hits} gradient px)"):
        return False
    whites = click_el0_window(vm, tmp_path, img.size[1])
    clicked = report(whites > EL0_CLICK_MIN_WHITE_PX,
                     f"EL0 app received the click ({whites} white cross px)")
    exited = report(wait_new_serial(vm, EXITED_MARKER, offset, EL0_EXIT_TIMEOUT_S),
                    "EL0 app ran to completion")
    return clicked and exited


def wait_new_serial(vm, marker: bytes, offset: int, timeout_s: float) -> bool:
    """Wait for ``marker`` in what the guest printed after ``offset``."""
    return wait_until(lambda: marker in vm.serial_bytes()[offset:], timeout_s)


def test_bg_app(vm, tmp_path: Path) -> bool:
    """S2: `run <path> &` spawns a sliced background EL0 app."""
    offset = len(vm.serial_bytes())
    vm.shell("run /sd/guiapp &", timeout=SHELL_READY_TIMEOUT_S)
    pid = parse_spawned_pid(vm.serial_bytes()[offset:])
    if not report(pid is not None, f"bg app spawned (PID {pid})"):
        return False

    before = serial_count(vm, UPTIME_MARKER)
    vm.send_line("uptime")
    shell_ok = report(wait_count_above(vm, UPTIME_MARKER, before, SPAWN_TIMEOUT_S),
                      "shell responds during bg app")

    # The app creates its window on a later time slice than the spawn.
    started = time.monotonic()
    windowed = wait_new_serial(vm, b"'EL0 App'", offset, BG_WINDOW_TIMEOUT_S)
    print(f"  window logged {time.monotonic() - started:.1f} s after the shell answered")
    # Earlier apps also logged exits, so wait for this PID's line.
    exit_line = f"PID {pid} exited with code".encode()
    exited = report(wait_new_serial(vm, exit_line, offset, EL0_EXIT_TIMEOUT_S),
                    f"bg app (PID {pid}) ran to completion")
    windows = vm.serial_bytes()[offset:].count(b"'EL0 App'")
    one_window = report(windowed and windows == 1, f"bg app created {windows} window (want 1)")
    return shell_ok and one_window and exited


def test_python(vm, tmp_path: Path) -> bool:
    """B8: python runs the embedded MicroPython REPL as an EL0 process."""
    vm.send_line("python")
    repl_offset = vm.wait_serial(b">>>", PYTHON_TIMEOUT_S)
    vm.send_line("print(sum(i*i for i in range(10)))")
    try:
        vm.wait_serial(b"285", PYTHON_TIMEOUT_S, since_offset=repl_offset)  # sum of squares 0..9
        ok = True
    except VmError:
        ok = False
    report(ok, "python executed code (285)")
    offset = len(vm.serial_bytes())
    vm.type_serial(CTRL_D)  # EOF leaves the REPL
    # No extra newline: while one is pending the guest discards the next command.
    left = report(wait_new_serial(vm, PYTHON_EXIT_MARKER, offset, PYTHON_TIMEOUT_S),
                  "Ctrl+D leaves the REPL")
    return ok and left


def test_calc_keys(vm, tmp_path: Path) -> bool:
    """B6.2 + Q1a regression: Calculator accepts keyboard input AND 5 % 0 must not panic."""
    boot_banners = serial_count(vm, b"initialization complete")

    # An earlier test may have left the Calculator running; launching it again
    # would log no new window.
    wins = vm.shell("wins", WINS_TIMEOUT_S)
    if CALC_TITLE not in wins:
        if not launch_app(vm, "calculator", CALC_TITLE):
            return False
        wins = vm.shell("wins", WINS_TIMEOUT_S)

    # Focus the Calculator by clicking inside its own title bar: the fixed
    # CALC_TITLE_XY can be covered by another window (the Browser opened by
    # browser_page sits at (256, 0) and covers (260, 154)), so resolve the
    # Calculator's rect from `wins` and click its top-left corner, which no
    # other window covers.
    rect = calculator_window_rect(wins)
    if rect is not None:
        left, top = rect
        vm.click(left + 20, top + 14)
    else:
        vm.click(*CALC_TITLE_XY)  # focus the Calculator window
    time.sleep(0.5)

    display, mods = enter_percent_expression(vm)
    vm.screenshot(vm.out_dir / "calculator.png")
    shows_error = report(display == CALC_ERROR_DISPLAY,
                         f"calc 5%0: display is {CALC_ERROR_DISPLAY!r} (got {display!r})")
    if shows_error and mods == LEGACY_MODS:
        print(LEGACY_KERNEL_NOTE)
    # The kernel must still be alive: a panic restart would add a boot banner.
    alive = serial_count(vm, b"initialization complete") == boot_banners
    return report(alive, "calc 5%0: no kernel panic (banner count stable)") and shows_error


def enter_percent_expression(vm):
    """Type 5 % 0 = with the first modifier choice that yields '%'.

    Returns ``(display, mods_used)``; the display is the last one read.
    """
    display = None
    for mods in PERCENT_MODS_ORDER:
        vm.key(KEY_SC["esc"])  # clear any state left by an earlier attempt
        vm.key(KEY_SC["5"])
        vm.key(KEY_SC["5"], mods=mods)
        vm.key(KEY_SC["0"])
        vm.key(KEY_SC["enter"])
        ensure_shell(vm)
        display = settled_calc_display(vm)
        if display == CALC_ERROR_DISPLAY:
            break
    return display, mods


def settled_calc_display(vm):
    """The display once it shows the error, or what it shows after the wait."""
    seen = []

    def shows_error():
        seen.append(calc_display(vm))
        return seen[-1] == CALC_ERROR_DISPLAY

    wait_until(shows_error, CALC_RESULT_TIMEOUT_S)
    return seen[-1]


def calc_display(vm):
    """Read the calculator display text from the guest's `calc` shell command."""
    output = vm.shell("calc", timeout=APP_LAUNCH_TIMEOUT_S)
    for line in output.splitlines():
        if CALC_STATE_PREFIX in line:
            return line.split(CALC_STATE_PREFIX, 1)[1].strip()
    return None


def type_keys(vm, letters: str) -> None:
    for letter in letters:
        vm.key(KEY_SC[letter])


def wait_clipboard(vm, text: str) -> bool:
    """Poll `clip get` until the guest clipboard holds exactly ``text``."""
    want = f"clip: {text}"
    return wait_until(lambda: vm.shell("clip get", WINS_TIMEOUT_S).strip() == want)


def check_chords(vm) -> bool:
    """Shift, Ctrl+Shift and Ctrl reach the guest, read back from the clipboard."""
    vm.shell(f"clip set {CLIPBOARD_SEED}", WINS_TIMEOUT_S)
    vm.key(KEY_SC["h"], mods="shift")
    type_keys(vm, "e")
    vm.key(KEY_SC["c"], mods="ctrl shift")  # copies the typed line
    copied = report(wait_clipboard(vm, SHIFTED_LINE),
                    f"Shift types a capital; Ctrl+Shift+C copies the line ({SHIFTED_LINE!r})")
    vm.key(KEY_SC["c"], mods="ctrl")  # cancels the typed line
    type_keys(vm, LINE_AFTER_CANCEL)
    vm.key(KEY_SC["c"], mods="ctrl shift")
    cancelled = report(wait_clipboard(vm, LINE_AFTER_CANCEL),
                       f"Ctrl+C cancels the line (next copy is {LINE_AFTER_CANCEL!r})")
    return copied and cancelled


def terminal_text_lines(vm, tmp_path: Path) -> int:
    return count_text_lines(load_image(vm, tmp_path / "lb-term.ppm"), TERMINAL_BODY)


def test_ctrl_c(vm, tmp_path: Path) -> bool:
    """Q2/Q6 regression: Ctrl+C chord reaches the guest."""
    if not launch_app(vm, "terminal", TERMINAL_TITLE):
        return False
    vm.click(*TERMINAL_TITLE_XY)  # focus the Terminal window
    # An unpainted window has no lines at all, so wait for the banner first.
    painted = wait_until(lambda: terminal_text_lines(vm, tmp_path) > 0)
    vm.screenshot(vm.out_dir / "terminal.png")
    banner_only = report(
        painted and terminal_text_lines(vm, tmp_path) <= TERMINAL_BANNER_MAX_LINES,
        "Terminal shows only its banner (no kernel log mirrored)")
    chords = check_chords(vm)
    try:
        ensure_shell(vm)  # the guest must answer 'uptime' again
        alive = True
    except VmError as error:
        print(f"      {error}")
        alive = False
    return report(alive, "shell still alive after the chords") and chords and banner_only


def test_pkg_install(vm, tmp_path: Path) -> bool:
    """B6.4: pkg install downloads a real package, installed app must run."""
    vm.shell("pkg install hello", timeout=PKG_INSTALL_TIMEOUT_S)
    installed = report(serial_count(vm, b"installed successfully") > 0,
                       "pkg install hello (download+verify+extract)")
    if not installed:
        return False
    spawn_offset = len(vm.serial_bytes())
    vm.shell("run /apps/hello &", timeout=SHELL_READY_TIMEOUT_S)
    try:
        vm.wait_serial(b"'Hello'", SPAWN_TIMEOUT_S, since_offset=spawn_offset)
        ran = True
    except VmError:
        ran = False
    report(ran, "installed app launches (Hello window)")
    stop_spawned(vm, spawn_offset)
    return ran


def parse_spawned_pid(serial_after_offset: bytes) -> int | None:
    """Return the PID the guest logged for a `run ... &` background spawn, or None."""
    match = re.search(rb"spawned as PID (\d+)", serial_after_offset)
    return int(match.group(1)) if match else None


def stop_spawned(vm, spawn_offset: int) -> None:
    """Kill a backgrounded guest app and wait for its exit (best effort).

    The signed catalogue's hello runs until killed, so later tests (calc_keys)
    need it gone before they click the Calculator's title bar.
    """
    serial_after_offset = vm.serial_bytes()[spawn_offset:]
    pid = parse_spawned_pid(serial_after_offset)
    if pid is None:
        print("[harness] could not parse the spawned PID; cannot stop the app")
        return
    if f"Killed PID {pid}" in vm.shell(f"kill {pid}", timeout=WINS_TIMEOUT_S):
        print(f"[harness] background app PID {pid} killed")
        return
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline:
        if EXITED_MARKER in vm.serial_bytes()[spawn_offset:]:
            print(f"[harness] background app PID {pid} exited")
            return
        time.sleep(0.5)
    print(f"[harness] background app PID {pid} did not report exit within 30 s")


def rgb_near(got, want, tol: int) -> bool:
    """True when every channel of ``got`` is within ``tol`` of ``want``."""
    return all(abs(got[i] - want[i]) <= tol for i in range(3))


def resize_to_target(vm, tmp_path: Path):
    """Poll screendumps until the fb is resized and the panel repainted.

    The shell prompt returns as soon as the mode switch is requested; the
    desktop repaint (panel re-anchor) follows a few frames later, so a
    single immediate screendump sees the new size but a stale panel.
    """
    seen = []

    def repainted():
        img = load_image(vm, tmp_path / "lb-res.ppm")
        seen.append(img)
        return img.size == RESIZED_SIZE and rgb_near(
            img.getpixel(RESIZED_PANEL_XY), PANEL_RGB, PANEL_TOLERANCE)

    wait_until(repainted)
    return seen[-1]


def test_resolution(vm, tmp_path: Path) -> bool:
    """Type 'resolution 1280 720', expect fb resize and panel re-anchor."""
    img = None
    for attempt in range(3):
        vm.shell("resolution 1280 720", timeout=SHELL_READY_TIMEOUT_S)
        img = resize_to_target(vm, tmp_path)
        if img.size == RESIZED_SIZE:
            break
        print(f"[retry] fb still {img.size} (attempt {attempt + 1})")
    ok_size = report(img.size == RESIZED_SIZE,
                     f"framebuffer resized to {img.size} (want 1280x720)")
    panel_ok = report(rgb_near(img.getpixel(RESIZED_PANEL_XY), PANEL_RGB, PANEL_TOLERANCE),
                      "panel re-anchored at new bottom")
    return ok_size and panel_ok


def test_welcome_once(vm, tmp_path: Path) -> bool:
    """The Welcome window is persisted as seen: a 2nd boot of the same disk skips it."""
    first = report(WELCOME_FIRST_BOOT_MARKER in vm.serial_bytes(),
                   "first boot showed the Welcome window")
    vm.restart_clean()
    serial = vm.serial_bytes()
    skipped = report(WELCOME_SKIPPED_MARKER in serial and WELCOME_FIRST_BOOT_MARKER not in serial,
                     "second boot of the same disk skips Welcome")
    ensure_shell(vm)
    no_window = report(WELCOME_TITLE not in parse_window_titles(serial) and not vm.welcome_open(),
                       "no Welcome window exists on the second boot (log and `wins`)")
    vm.screenshot(vm.out_dir / "boot-second.png")
    return first and skipped and no_window


def test_settings_app(vm, tmp_path: Path) -> bool:
    """`app settings` opens a window titled "Settings" that `wins` lists."""
    title = launch_app_titled(vm, "settings", (SETTINGS_TITLE,))
    if title is None:
        return False
    wins = vm.shell("wins", WINS_TIMEOUT_S)
    return report(SETTINGS_TITLE in wins, "`wins` lists the Settings window")


def test_dialog_keys(vm, tmp_path: Path) -> bool:
    """Enter confirms a confirm dialog, Esc cancels it (`dialog result`)."""
    vm.shell(DIALOG_CONFIRM, timeout=WINS_TIMEOUT_S)
    vm.key(KEY_SC["enter"])
    out1 = poll_dialog_result(vm)
    ok1 = report(out1 == f"dialog: result {DIALOG_TRUE}",
                 f"Enter confirms the dialog (got {out1!r})")
    vm.shell(DIALOG_CONFIRM, timeout=WINS_TIMEOUT_S)
    vm.key(KEY_SC["esc"])
    out2 = poll_dialog_result(vm)
    ok2 = report(out2 == f"dialog: result {DIALOG_FALSE}",
                 f"Esc cancels the dialog (got {out2!r})")
    return ok1 and ok2


def poll_dialog_result(vm, timeout: float = STATE_TIMEOUT_S) -> str:
    """Poll `dialog result` until a key press on the open dialog registers.

    Guest-side key delivery is asynchronous, so `dialog result` briefly reads
    `none` after the dialog opens; poll instead of sleeping a fixed interval.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        out = vm.shell("dialog result", timeout=WINS_TIMEOUT_S).strip()
        if out != "dialog: result none":
            return out
        time.sleep(0.5)
    return "dialog: result none"


def test_desktop_icons(vm, tmp_path: Path) -> bool:
    """`deskicons` lists the desktop icons: >= 4 entries, including Files and Terminal."""
    out = vm.shell("deskicons", WINS_TIMEOUT_S)
    entries = [line for line in out.splitlines() if line.startswith("deskicon ")]
    ok = report(len(entries) >= DESKICON_MIN_ENTRIES,
                f"deskicons lists {len(entries)} entries (want >= {DESKICON_MIN_ENTRIES})")
    if not ok:
        return False
    apps = {line.split("app:", 1)[1].split()[0] for line in entries if "app:" in line}
    term = report(DESKICON_TERMINAL in apps,
                  f"desktop has a {DESKICON_TERMINAL} icon (saw {sorted(apps)})")
    file_ = report(DESKICON_FILES in apps,
                   f"desktop has a {DESKICON_FILES} icon (saw {sorted(apps)})")
    return ok and term and file_


def test_taskbar_entry(vm, tmp_path: Path) -> bool:
    """After `app calculator`, `taskbar` lists a Window entry for the Calculator window."""
    before = vm.shell("taskbar", WINS_TIMEOUT_S)
    n_before = before.count("taskbar: Window(")
    if launch_app_titled(vm, "calculator", (CALC_TITLE,)) is None:
        return False
    ids = re.findall(rb"\[wm\] Created window id=(\d+) 'Calculator'", vm.serial_bytes())
    if not ids:
        return report(False, "taskbar: guest logged no window creation for Calculator")
    calc_id = int(ids[-1])
    want_line = f"taskbar: Window({calc_id})"
    want_state = f"win=Some(({calc_id},"
    def listed():  # the entry appears a frame or two after the launch
        tb = vm.shell("taskbar", WINS_TIMEOUT_S)
        return (want_line in tb and want_state in tb
                and tb.count("taskbar: Window(") == n_before + 1)

    found = wait_until(listed)
    return report(found, f"`taskbar` lists a Window entry for the Calculator window (id {calc_id})")


def test_browser_page(vm, tmp_path: Path) -> bool:
    """`browser http://example.com` opens the Browser; serial + `wins` report it."""
    out = vm.shell(f"browser {BROWSER_URL}", timeout=WINS_TIMEOUT_S)
    ok = report(f"browser: opened {BROWSER_URL}" in out,
                f"guest reports the Browser opened {BROWSER_URL} (saw {out.strip()!r})")
    if not ok:
        return False
    wins = vm.shell("wins", WINS_TIMEOUT_S)
    return report(BROWSER_TITLE in wins, f"`wins` lists the {BROWSER_TITLE} window")


def test_persist_fsck(vm, tmp_path: Path) -> bool:
    """A file written through the guest shell survives a reboot, and the guest
    disk image passes a host-side e2fsck -fn check (O6.1 regression guard)."""
    vm.shell(f"echo {PERSIST_CONTENT} > {PERSIST_FILE}", timeout=WINS_TIMEOUT_S)
    vm.restart_clean()
    back = vm.shell(f"cat {PERSIST_FILE}", timeout=WINS_TIMEOUT_S)
    ok = report(back.strip() == PERSIST_CONTENT,
                f"persist file survives reboot (got {back.strip()!r})")
    if not ok:
        return False
    vm.poweroff()  # stop the guest so the host can safely read the disk image
    raw = tmp_path / "disk.raw"
    try:
        qemu_img = paths.qemu_img_binary()
        disk = vm.store.disk_path(vm.name)
        subprocess.run([qemu_img, "convert", "-O", "raw", str(disk), str(raw)],
                       check=True, capture_output=True, text=True, timeout=180.0)
        result = subprocess.run([E2FSCK, "-fn", str(raw)], capture_output=True,
                                text=True, timeout=120.0)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        return report(False, f"disk check failed: {error}")
    finally:
        raw.unlink(missing_ok=True)
    return report(result.returncode == 0,
                  f"e2fsck -fn on guest disk image -> exit {result.returncode}")


# Order: el0_app first (pristine post-boot flow), then GUI-click tests,
# then bg_app after el0's app has exited, resolution late because it
# shrinks the fb (calc_keys/ctrl_c do not sample the lower screen).
# settings_app/dialog_keys/desktop_icons/taskbar_entry/browser_page do not
# reboot; welcome_once and persist_fsck reboot, so persist_fsck is last.
TESTS = {
    "el0_app": test_el0_app,
    "start_menu": test_start_menu,
    "start_menu_esc": test_start_menu_esc,
    "clock": test_panel_clock,
    "apps": test_apps_alive,
    "settings_app": test_settings_app,
    "dialog_keys": test_dialog_keys,
    "desktop_icons": test_desktop_icons,
    "taskbar_entry": test_taskbar_entry,
    "browser_page": test_browser_page,
    "bg_app": test_bg_app,
    "python": test_python,
    "pkg_install": test_pkg_install,
    "resolution": test_resolution,
    "calc_keys": test_calc_keys,
    "ctrl_c": test_ctrl_c,
    "welcome_once": test_welcome_once,  # reboots the VM
    "persist_fsck": test_persist_fsck,  # last: reboots, then the host fscks the disk image
}


# ─── JUnit XML ───────────────────────────────────────────────────────

class JUnitBuilder:
    def __init__(self, testsuite_name: str = "lobstervm-gui-tests"):
        self.testsuite = ET.Element("testsuite", name=testsuite_name, timestamp="")
        self.start_time = time.time()

    def add_result(self, name: str, passed: bool, duration: float, failure_msg: str = ""):
        testcase = ET.SubElement(self.testsuite, "testcase",
                                  classname="gui_test_vm",
                                  name=name,
                                  time=f"{duration:.3f}")
        if not passed:
            ET.SubElement(testcase, "failure", message=failure_msg).text = failure_msg

    def write(self, path: Path):
        # Update timestamp and summary
        self.testsuite.set("timestamp", time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()))
        total = len(self.testsuite)
        failures = sum(1 for tc in self.testsuite if tc.find("failure") is not None)
        self.testsuite.set("tests", str(total))
        self.testsuite.set("failures", str(failures))
        self.testsuite.set("time", f"{time.time() - self.start_time:.3f}")
        tree = ET.ElementTree(self.testsuite)
        ET.indent(tree, space="  ")
        tree.write(path, encoding="utf-8", xml_declaration=True)


# ─── Main harness ────────────────────────────────────────────────────

class HarnessVM:
    """Throwaway VM on a qcow2 overlay, wrapping lobstervm.Machine.

    Input helpers use the legacy harness pacing so the guest has time to
    consume each event.
    """

    def __init__(self, name: str, kernel: str, display: str = "none",
                 out_dir: Path = Path("tools/gui_test_out"),
                 accel_choice: str = accel.DEFAULT_ACCEL):
        self.name = name
        self.accel_choice = accel_choice
        self.kernel = kernel
        self.display = display
        self.out_dir = Path(out_dir)
        self.store = VmStore()
        self.machine = None
        self.tmpdir = None
        self.boot_titles = []
        self.serial_logs = 0
        self.silences = 0

    def start(self) -> int:
        """Create the throwaway VM with a qcow2 overlay and boot to a clean desktop."""
        self.tmpdir = Path(tempfile.mkdtemp(prefix=f"harness-{self.name}-"))
        self.out_dir.mkdir(parents=True, exist_ok=True)
        print(f"[harness] Scratch dir: {self.tmpdir}")
        self.store.create(VmConfig(
            name=self.name, memory_gb=4, resolution="1920x1080",
            display=self.display, audio=False, kernel=self.kernel, extra_args=[],
            accel=self.accel_choice))
        self.machine = Machine(self.name, self.store)
        pid = self._boot()
        self._settle_welcome()
        return pid

    def _boot(self) -> int:
        """Boot the VM's disk to the desktop and record the windows it opened."""
        pid = self.machine.start(display=self.display)
        print(f"[harness] Started VM {self.name} (pid {pid})")
        self.machine.wait_serial(DESKTOP_READY_MARKER, BOOT_TIMEOUT_S)
        time.sleep(1.0)  # one extra desktop frame before driving the UI
        self._pass_greeter()
        self.boot_titles = parse_window_titles(self.machine.serial_bytes())
        return pid

    def restart_clean(self) -> None:
        """Clean guest shutdown, then boot the same disk again (no SIGKILL).

        A guest that had to be powered off is booted again, so later tests can
        run, and then reported as a failure.
        """
        self._save_serial_log()  # the next boot truncates it
        forced = self.machine.stop(timeout=SHUTDOWN_TIMEOUT_S)
        if self.machine.is_running():
            raise VmError(f"VM {self.name} did not shut down")
        self._boot()
        if forced:
            raise VmError(f"VM {self.name} did not shut down cleanly: power-off was forced")

    def poweroff(self) -> None:
        """Pull the plug without deleting the VM, so the host can inspect its disk image."""
        self._power_off()

    def welcome_open(self) -> bool:
        """Ask the guest (`wins`) whether the Welcome window exists.

        The QEMU build registers the window but paints nothing for it, so
        guest state, not pixels, is the evidence.
        """
        return WELCOME_TITLE in self.machine.shell("wins", WINS_TIMEOUT_S)

    def _close_welcome(self) -> None:
        self.click(*WELCOME_CLOSE_XY)
        if wait_until(lambda: not self.welcome_open()):
            return
        raise VmError("Welcome window still open after clicking its close button")

    def _settle_welcome(self) -> None:
        """Save the raw first-boot desktop, close Welcome if shown, save the clean one."""
        shown = WELCOME_TITLE in self.boot_titles
        if shown:
            ensure_shell(self)
            if not self.welcome_open():
                raise VmError("guest created Welcome but `wins` does not list it")
        self.machine.screenshot(self.out_dir / "boot-clean-raw.png")
        if shown:
            self._close_welcome()
        self.machine.screenshot(self.out_dir / "boot-clean.png")

    def _pass_greeter(self) -> None:
        """C5 greeter: with multi-user disks boot blocks at a login card."""
        for _ in range(10):
            serial = self.machine.serial_bytes()
            if LOGIN_WAIT_MARKER in serial or b"initialization complete" in serial:
                break
            time.sleep(1.0)
        serial = self.machine.serial_bytes()
        if LOGIN_WAIT_MARKER not in serial or b"[login]" in serial:
            return
        self.machine.hmp("lmouse 960 530", expect_reply=False)
        time.sleep(0.3)
        self.machine.hmp("lclick 1", expect_reply=False)
        time.sleep(0.15)
        self.machine.hmp("lclick 0", expect_reply=False)
        time.sleep(2.0)

    def stop(self) -> None:
        """Power off and delete the throwaway VM; always removes its files."""
        try:
            self._power_off()
            self._save_serial_log()
        finally:
            self._remove_files()

    def _power_off(self) -> None:
        if self.machine is None:
            return
        try:
            if self.machine.is_running():
                self.machine.poweroff()
        except (VmError, OSError) as error:
            print(f"[harness] power-off of {self.name} failed: {error}")

    def _save_serial_log(self) -> None:
        """Keep each boot's guest console beside the screenshots."""
        if self.machine is None or not self.machine.serial_log_path.exists():
            return
        self.serial_logs += 1
        target = self.out_dir / f"serial-{self.serial_logs}.log"
        shutil.copyfile(self.machine.serial_log_path, target)

    def _remove_files(self) -> None:
        try:
            self.store.delete(self.name)
        except (VmError, OSError) as error:
            print(f"[harness] could not delete VM {self.name}: {error}")
        if self.machine is not None:
            shutil.rmtree(self.machine.runtime_dir, ignore_errors=True)
        if self.tmpdir is not None:
            shutil.rmtree(self.tmpdir, ignore_errors=True)

    def serial_bytes(self) -> bytes:
        return self.machine.serial_bytes()

    def type_serial(self, text: str) -> None:
        self.machine.type_serial(text)

    def send_line(self, text: str) -> None:
        self.machine.send_line(text)

    def wait_serial(self, marker: bytes, timeout: float, since_offset: int = 0) -> int:
        return self.machine.wait_serial(marker, timeout, since_offset)

    def shell(self, command: str, timeout: float = 60.0) -> str:
        return self.machine.shell(command, timeout)

    def click(self, x: int, y: int) -> None:
        self.machine.mouse_move(x, y)
        time.sleep(MOVE_SETTLE_S)
        self.machine.mouse_button(True, MOUSE_LEFT)
        time.sleep(CLICK_HOLD_S)
        self.machine.mouse_button(False, MOUSE_LEFT)
        time.sleep(CLICK_SETTLE_S)

    def key(self, scancode: int, mods: str = "") -> None:
        self.machine.key(scancode, mods)
        time.sleep(KEY_SETTLE_S)

    def screenshot(self, path: Path) -> None:
        self.machine.screenshot(path)


def run_one_test(vm: HarnessVM, name: str, junit: JUnitBuilder) -> bool:
    """Run one test from a known guest state and record it in the JUnit report."""
    start = time.time()
    failed_before = len(FAILED_CHECKS)
    errors = []
    try:
        ensure_shell(vm)
        result = TESTS[name](vm, vm.tmpdir)
    except (VmError, OSError) as error:
        print(f"[FAIL] {name}: {error}")
        result, errors = False, [str(error)]
    checks = FAILED_CHECKS[failed_before:]
    result = bool(result) and not checks
    message = "" if result else "; ".join(checks + errors) or f"Test {name} failed"
    junit.add_result(name, result, time.time() - start, message)
    return result


def run_tests(args) -> int:
    """Run the selected tests and produce JUnit XML."""
    harness_name = f"harness-{uuid.uuid4().hex[:8]}"
    junit = JUnitBuilder()
    vm = HarnessVM(harness_name, kernel=args.kernel, display=args.display,
                   out_dir=Path(args.output_dir), accel_choice=args.accel)
    names = list(TESTS) if args.test == "all" else [args.test]
    results = {}
    failed_before = len(FAILED_CHECKS)
    try:
        try:
            vm.start()
        except (VmError, OSError) as error:
            print(f"[FAIL] VM startup: {error}")
            junit.add_result("vm_startup", False, 0.0, str(error))
            return finish(junit, args, results, startup_failed=True)
        record_startup_failures(junit, results, FAILED_CHECKS[failed_before:])
        for name in names:
            results[name] = run_one_test(vm, name, junit)
    finally:
        with procctl.deferred_signals():  # a second signal must not cut teardown short
            vm.stop()
    return finish(junit, args, results)


def record_startup_failures(junit: JUnitBuilder, results: dict, checks: list) -> None:
    """A check that failed while booting belongs to no test; count it on its own."""
    if checks:
        results["vm_startup"] = False
        junit.add_result("vm_startup", False, 0.0, "; ".join(checks))


def exit_on_stop_signals() -> None:
    """Turn SIGINT/SIGTERM/SIGHUP into SystemExit so the VM is torn down.

    Signals the parent asked us to ignore (nohup) stay ignored.
    """
    numbers = [getattr(signal, name) for name in STOP_SIGNAL_NAMES if hasattr(signal, name)]
    handled = [number for number in numbers if signal.getsignal(number) != signal.SIG_IGN]

    def stop(number, _frame):
        for other in handled:
            signal.signal(other, signal.SIG_IGN)
        raise SystemExit(SIGNAL_EXIT_BASE + number)

    for number in handled:
        signal.signal(number, stop)


def finish(junit: JUnitBuilder, args, results: dict, startup_failed: bool = False) -> int:
    junit.write(Path(args.junit))
    print(f"\nJUnit results written to {args.junit}")
    if startup_failed:
        return 1
    passed = sum(1 for v in results.values() if v)
    print(f"\n{passed}/{len(results)} tests passed")
    if passed != len(results):
        for name, result in results.items():
            print(f"  [{'PASS' if result else 'FAIL'}] {name}")
    return 0 if passed == len(results) else 1


def main():
    ap = argparse.ArgumentParser(description="LobsterOS GUI test harness on lobstervm")
    ap.add_argument("--kernel", default=DEFAULT_KERNEL,
                    help="kernel8.img to boot (default: bundled)")
    ap.add_argument("--display", choices=["none", "auto", "gtk", "sdl", "cocoa", "vnc"], default="none",
                    help="QEMU display backend (default: none)")
    ap.add_argument("--accel", choices=accel.ACCELERATORS, default=accel.DEFAULT_ACCEL,
                    help="CPU acceleration for the VMs it creates (default: tcg)")
    ap.add_argument("--test", default="all",
                    choices=["all"] + list(TESTS),
                    help="Run a single test or all (default: all)")
    ap.add_argument("--junit", default="tools/gui_test_results.xml",
                    help="Path to write JUnit XML results (default: tools/gui_test_results.xml)")
    ap.add_argument("--output-dir", default="tools/gui_test_out",
                    help="Directory for screenshots (default: tools/gui_test_out)")
    ap.add_argument("--verbose", "-v", action="store_true", help="Verbose output")
    args = ap.parse_args()

    if Image is None:
        print(PILLOW_MISSING_MESSAGE, file=sys.stderr)
        return 2
    exit_on_stop_signals()
    # A run takes many minutes: a redirected log must still show each check as it happens.
    sys.stdout.reconfigure(line_buffering=True)
    return run_tests(args)


if __name__ == "__main__":
    sys.exit(main())
