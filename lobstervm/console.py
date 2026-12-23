"""``lobstervm console``: the guest's serial port in this terminal.

The terminal goes into raw mode, so every key (Ctrl+C included) reaches the
guest; Ctrl+] leaves and the VM keeps running. The connection is made again
when QEMU is restarted for a reboot of the guest.
"""
import contextlib
import os
import select
import signal
import sys
import threading
import time

from .config import VmError
from .paths import WINDOWS, host_os

ESCAPE = b"\x1d"  # Ctrl+]
TAIL_BYTES = 2000
CHUNK = 4096
RECONNECT_S = 0.5
#: After the end of piped input, how long output is still shown.
DRAIN_S = 1.0
DETACH, CLOSED = "detach", "closed"
#: ``msvcrt`` key codes after a 0x00 or 0xE0 prefix, as terminal sequences.
WINDOWS_KEYS = {"H": "\x1b[A", "P": "\x1b[B", "M": "\x1b[C", "K": "\x1b[D",
                "G": "\x1b[H", "O": "\x1b[F", "R": "\x1b[2~", "S": "\x1b[3~",
                "I": "\x1b[5~", "Q": "\x1b[6~"}
ENABLE_VT_OUTPUT = 0x0004
STD_OUTPUT_HANDLE = -11


def _write_all(fd, data):
    while data:
        data = data[os.write(fd, data):]


class Notices:
    """The supervisor's messages, each handed out once."""

    def __init__(self, machine=None):
        self.machine, self.shown = machine, 0

    def new(self):
        """The messages not yet handed out, ready to show on a raw terminal."""
        lines = self.machine.notices() if self.machine else []
        fresh, self.shown = lines[self.shown:], len(lines)
        return "".join(f"\r\nlobstervm: {line}\r\n" for line in fresh).encode()


def split_at_escape(data):
    """``(bytes to send, leave?)``."""
    before, escape, _ = data.partition(ESCAPE)
    return before, bool(escape)


@contextlib.contextmanager
def _raw_terminal(fd):
    if not os.isatty(fd):
        yield
        return
    import termios
    import tty
    saved = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        yield
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)


def pump_posix(sock, input_fd, output_fd, notices=None):
    """Copy both ways until Ctrl+], the end of input, or the VM closes."""
    sources, deadline, notices = [sock, input_fd], None, notices or Notices()
    while deadline is None or time.monotonic() < deadline:
        _write_all(output_fd, notices.new())
        ready, _, _ = select.select(sources, [], [], 0.2)
        if sock in ready:
            data = sock.recv(CHUNK)
            if not data:
                return CLOSED
            _write_all(output_fd, data)
        if input_fd in ready:
            data, leave = split_at_escape(os.read(input_fd, CHUNK) or b"")
            if data:
                sock.sendall(data)
            if leave:
                return DETACH
            if not data:
                sources, deadline = [sock], time.monotonic() + DRAIN_S
    return DETACH


def _enable_windows_vt():
    import ctypes
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.GetStdHandle(STD_OUTPUT_HANDLE)
    mode = ctypes.c_ulong()
    if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
        kernel32.SetConsoleMode(handle, mode.value | ENABLE_VT_OUTPUT)


def _windows_key(msvcrt):
    key = msvcrt.getwch()
    if key in ("\x00", "\xe0"):
        return WINDOWS_KEYS.get(msvcrt.getwch(), "")
    return key


def pump_windows(sock, output, notices):
    import msvcrt
    closed = threading.Event()

    def show():
        with contextlib.suppress(OSError):
            while data := sock.recv(CHUNK):
                output.write(data)
                output.flush()
        closed.set()

    threading.Thread(target=show, daemon=True).start()
    previous = signal.signal(signal.SIGINT,
                             lambda *_: sock.sendall(b"\x03"))
    try:
        while not closed.is_set():
            output.write(notices.new())
            output.flush()
            if not msvcrt.kbhit():
                time.sleep(0.02)
                continue
            data, leave = split_at_escape(_windows_key(msvcrt).encode("utf-8"))
            if data:
                sock.sendall(data)
            if leave:
                return DETACH
        return CLOSED
    finally:
        signal.signal(signal.SIGINT, previous)


def _attach(sock, notices):
    sock.settimeout(None)
    if host_os() == WINDOWS:
        _enable_windows_vt()
        return pump_windows(sock, sys.stdout.buffer, notices)
    with _raw_terminal(sys.stdin.fileno()):
        return pump_posix(sock, sys.stdin.fileno(), sys.stdout.fileno(), notices)


def run_console(machine):
    """Attach this terminal to the VM's serial console; returns an exit status."""
    if not machine.is_running():
        told = "".join(f"\n  {line}" for line in machine.notices())
        raise VmError(f"VM {machine.name} is not running; start it with "
                      f"`lobstervm start {machine.name}`{told}")
    print(f"Console of {machine.name}. Ctrl+] leaves (the VM keeps running). A first boot "
          "can take several minutes; press Enter for a fresh login prompt.", flush=True)
    tail = machine.serial_bytes()[-TAIL_BYTES:]
    sys.stdout.buffer.write(tail)
    notices = Notices(machine)
    sys.stdout.buffer.write(notices.new())
    sys.stdout.flush()
    while machine.is_running():
        try:
            sock = machine.serial.locate().connect(timeout=RECONNECT_S)
        except VmError:
            time.sleep(RECONNECT_S)
            continue
        with sock:
            if _attach(sock, notices) == DETACH:
                print(f"\nLeft the console; {machine.name} is still running.")
                return 0
        time.sleep(RECONNECT_S)
    sys.stdout.buffer.write(notices.new())
    sys.stdout.flush()
    print(f"\n{machine.name} has stopped.")
    return 0
