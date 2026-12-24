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
#: Undoes what a program in the guest may have left switched on: the second
#: screen, mouse reports, bracketed paste, hidden cursor, application keys,
#: the scroll region, colours and the line-drawing character set.
RESET_TERMINAL = (b"\x1b[?1047l\x1b[?47l"
                  b"\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1006l\x1b[?1015l\x1b[?1004l"
                  b"\x1b[?2004l\x1b[?25h\x1b[?1l\x1b>\x1b[?7h\x1b7\x1b[r\x1b8"
                  b"\x1b[0m\x1b(B\x0f")
#: Signals that end the console; each must still restore the terminal.
END_SIGNALS = ("SIGTERM", "SIGHUP", "SIGQUIT")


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


def _end_on_signal(number, _frame):
    raise SystemExit(128 + number)


@contextlib.contextmanager
def _terminal(input_fd, output_fd):
    """The terminal in raw mode, and as it was again however this is left."""
    if not os.isatty(input_fd):
        yield
        return
    import termios
    import tty
    saved = termios.tcgetattr(input_fd)
    handlers = {number: signal.signal(number, _end_on_signal) for number in
                (getattr(signal, name, None) for name in END_SIGNALS) if number}
    try:
        tty.setraw(input_fd)
        yield
    finally:
        # After a hang-up the terminal is gone; nothing is left to restore then.
        with contextlib.suppress(OSError):
            if os.isatty(output_fd):
                _write_all(output_fd, RESET_TERMINAL)
        with contextlib.suppress(OSError, termios.error):
            termios.tcsetattr(input_fd, termios.TCSADRAIN, saved)
        for number, handler in handlers.items():
            signal.signal(number, handler)


#: Shown when the connection goes: QEMU ends at every reboot of the guest.
LOST = (b"\r\nlobstervm: the console connection closed (a restarting guest does this); "
        b"what you type until it is back is not sent\r\n")
BACK = b"\r\nlobstervm: connected again\r\n"


def _receive(sock):
    """What the guest printed; empty once the connection is gone, however it went."""
    try:
        return sock.recv(CHUNK)
    except OSError:  # reset or aborted: QEMU ended with input it had not read
        return b""


def _transmit(sock, data):
    """Send ``data``; False if the connection is gone."""
    try:
        sock.sendall(data)
    except OSError:
        return False
    return True


def pump_posix(sock, input_fd, output_fd, notices=None):
    """Copy both ways until Ctrl+], the end of input, or the VM closes."""
    sources, deadline, notices = [sock, input_fd], None, notices or Notices()
    while deadline is None or time.monotonic() < deadline:
        _write_all(output_fd, notices.new())
        ready, _, _ = select.select(sources, [], [], 0.2)
        if sock in ready:
            data = _receive(sock)
            if not data:
                return CLOSED
            _write_all(output_fd, data)
        if input_fd in ready:
            data, leave = split_at_escape(os.read(input_fd, CHUNK) or b"")
            if data and not _transmit(sock, data):
                return DETACH if leave else CLOSED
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
                             lambda *_: _transmit(sock, b"\x03"))
    try:
        while not closed.is_set():
            output.write(notices.new())
            output.flush()
            if not msvcrt.kbhit():
                time.sleep(0.02)
                continue
            data, leave = split_at_escape(_windows_key(msvcrt).encode("utf-8"))
            sent = not data or _transmit(sock, data)
            if leave:
                return DETACH
            if not sent:
                return CLOSED
        return CLOSED
    finally:
        signal.signal(signal.SIGINT, previous)


@contextlib.contextmanager
def _whole_terminal():
    """The terminal as the console needs it, from the first connection to the end."""
    if host_os() == WINDOWS:
        _enable_windows_vt()
        try:
            yield
        finally:
            sys.stdout.buffer.write(RESET_TERMINAL)
            sys.stdout.flush()
    else:
        with _terminal(sys.stdin.fileno(), sys.stdout.fileno()):
            yield


def _attach(sock, notices):
    sock.settimeout(None)
    if host_os() == WINDOWS:
        return pump_windows(sock, sys.stdout.buffer, notices)
    return pump_posix(sock, sys.stdin.fileno(), sys.stdout.fileno(), notices)


def _drop_typed(seconds):
    """Discard what is typed for ``seconds``; True if Ctrl+] was among it.

    Nothing typed while there is no guest to see it may reach a later prompt: it
    could be a password, and a shell would show it. Piped input is left alone.
    """
    if not sys.stdin.isatty():
        time.sleep(seconds)
        return False
    deadline = time.monotonic() + seconds
    if host_os() == WINDOWS:
        import msvcrt
        while True:
            while msvcrt.kbhit():
                if _windows_key(msvcrt).encode("utf-8") == ESCAPE:
                    return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)
    fd = sys.stdin.fileno()
    while True:
        if select.select([fd], [], [], max(0.0, deadline - time.monotonic()))[0]:
            data = os.read(fd, CHUNK)
            if not data or ESCAPE in data:
                return ESCAPE in data
        elif time.monotonic() >= deadline:
            return False


def _show(data):
    sys.stdout.buffer.write(data)
    sys.stdout.flush()


def _converse(machine, notices):
    """Stay with the guest across its reboots; True if the user left."""
    waited = False  # there was a time without a connection
    while machine.is_running():
        try:
            sock = machine.serial.locate().connect(timeout=RECONNECT_S)
        except VmError:
            waited = True
            if _drop_typed(RECONNECT_S):
                return True
            continue
        with sock:
            if waited:
                if _drop_typed(0):
                    return True
                _show(BACK)
            if _attach(sock, notices) == DETACH:
                return True
        waited = True
        if _drop_typed(RECONNECT_S):
            return True
        if machine.is_running():
            _show(LOST)
    return False


def run_console(machine):
    """Attach this terminal to the VM's serial console; returns an exit status."""
    if not machine.is_running():
        told = "".join(f"\n  {line}" for line in machine.notices())
        raise VmError(f"VM {machine.name} is not running; start it with "
                      f"`lobstervm start {machine.name}`{told}")
    print(f"Console of {machine.name}. Ctrl+] leaves (the VM keeps running). A first boot "
          "can take several minutes; press Enter for a fresh login prompt.", flush=True)
    _show(machine.serial_bytes()[-TAIL_BYTES:])
    notices = Notices(machine)
    _show(notices.new())
    with _whole_terminal():
        left = _converse(machine, notices)
    if left:
        print(f"\nLeft the console; {machine.name} is still running.")
        return 0
    _show(notices.new())
    print(f"\n{machine.name} has stopped.")
    return 0
