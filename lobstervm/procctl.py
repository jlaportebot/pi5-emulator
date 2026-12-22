"""Process control that works on POSIX and Windows.

Detaching a child from the launching terminal, asking whether a pid is still
the process that was launched, and killing it differ per OS; everything else
in lobstervm goes through this module.
"""
import contextlib
import ctypes
import os
import signal
import subprocess
import threading
from pathlib import Path

from .paths import WINDOWS, host_os

CREATE_NEW_PROCESS_GROUP = 0x00000200
DETACHED_PROCESS = 0x00000008
CREATE_NO_WINDOW = 0x08000000
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_TERMINATE = 0x0001
STILL_ACTIVE = 259
FORCED_EXIT_CODE = 1
IMAGE_NAME_CHARS = 1024
QEMU_IMAGE_PREFIX = "qemu-system"
PS_TIMEOUT_S = 5
#: Suffix Linux adds to ``/proc/<pid>/exe`` once the file was replaced on disk.
DELETED_SUFFIX = " (deleted)"
#: Position of ``starttime`` among the ``/proc/<pid>/stat`` fields after the name.
STAT_START_INDEX = 19
#: Words ``ps -o lstart=`` prints: weekday, month, day, time, year.
LSTART_WORDS = 5


def detach_options(headless):
    """``subprocess.Popen`` keyword arguments that detach the child."""
    if host_os() != WINDOWS:
        return {"start_new_session": True}
    flags = CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS
    if headless:
        flags |= CREATE_NO_WINDOW
    return {"creationflags": flags}


def _kernel32():
    return ctypes.windll.kernel32


def _windows_exit_code(pid):
    """Exit code of ``pid`` (``STILL_ACTIVE`` while running), or None."""
    kernel32 = _kernel32()
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return None
        return code.value
    finally:
        kernel32.CloseHandle(handle)


def is_alive(pid):
    """True while a process with this pid exists (and is not a zombie shell)."""
    if host_os() == WINDOWS:
        return _windows_exit_code(pid) == STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@contextlib.contextmanager
def deferred_signals():
    """Hold SIGINT/SIGTERM/SIGHUP until the block ends, then deliver them.

    Keeps a signal handler that raises from interrupting a step that must not
    be left half done. Signal handlers exist only in the main thread; other
    threads run the block unprotected, as they never receive the exception.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    names = ("SIGINT", "SIGTERM", "SIGHUP")
    received = []
    previous = {}
    for number in (getattr(signal, name) for name in names if hasattr(signal, name)):
        previous[number] = signal.signal(number, lambda got, _frame: received.append(got))
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, signal.SIG_DFL if handler is None else handler)
        for number in received:
            signal.raise_signal(number)


def force_kill(pid):
    """Terminate ``pid`` immediately (SIGKILL / TerminateProcess)."""
    if host_os() != WINDOWS:
        os.kill(pid, signal.SIGKILL)
        return
    kernel32 = _kernel32()
    handle = kernel32.OpenProcess(PROCESS_TERMINATE, False, pid)
    if not handle:
        return
    try:
        kernel32.TerminateProcess(handle, FORCED_EXIT_CODE)
    finally:
        kernel32.CloseHandle(handle)


def _linux_is_qemu(pid):
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return False
    return QEMU_IMAGE_PREFIX.encode() in cmdline and state != "Z"


def _ps_is_qemu(pid):
    try:
        result = subprocess.run(["ps", "-p", str(pid), "-o", "comm="],
                                capture_output=True, text=True, timeout=PS_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return QEMU_IMAGE_PREFIX in result.stdout


def _windows_image_name(pid):
    kernel32 = _kernel32()
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buffer = ctypes.create_unicode_buffer(IMAGE_NAME_CHARS)
        size = ctypes.c_ulong(IMAGE_NAME_CHARS)
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return ""
        return buffer.value
    finally:
        kernel32.CloseHandle(handle)


def _linux_identity(pid):
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        state, start = fields[0], fields[STAT_START_INDEX]
    except (OSError, IndexError):
        return None
    if state == "Z":
        return None
    try:
        executable = os.readlink(f"/proc/{pid}/exe").removesuffix(DELETED_SUFFIX)
    except OSError:
        executable = ""
    return {"start": start, "exe": executable}


def _ps_identity(pid):
    # The start time is compared as text, so every caller must format it alike.
    environment = {**os.environ, "LC_ALL": "C", "TZ": "UTC"}
    try:
        result = subprocess.run(["ps", "-p", str(pid), "-o", "state=,lstart=,comm="],
                                capture_output=True, text=True, timeout=PS_TIMEOUT_S,
                                env=environment)
    except (OSError, subprocess.TimeoutExpired):
        return None
    words = result.stdout.split(maxsplit=1 + LSTART_WORDS)
    if len(words) < 2 + LSTART_WORDS or words[0].startswith("Z"):
        return None
    return {"start": " ".join(words[1:1 + LSTART_WORDS]), "exe": words[-1].strip()}


def _windows_start_time(pid):
    """Creation time of ``pid`` as a FILETIME number in text, or ""."""
    kernel32 = _kernel32()
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        times = [ctypes.c_ulonglong() for _ in range(4)]
        if not kernel32.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            return ""
        return str(times[0].value)
    finally:
        kernel32.CloseHandle(handle)


def process_identity(pid):
    """``{"start", "exe"}`` of a live process, or None when there is none.

    A pid can be reused; the same pid with the same start time cannot.
    """
    system = host_os()
    if system == WINDOWS:
        if not is_alive(pid):
            return None
        return {"start": _windows_start_time(pid), "exe": _windows_image_name(pid)}
    if system == "macos":
        return _ps_identity(pid)
    return _linux_identity(pid)


def is_same_process(pid, recorded):
    """True while ``pid`` is the process ``recorded`` by :func:`process_identity`.

    An empty recorded executable matches any: a wrapper script may still be on
    its way to ``exec`` the real binary.
    """
    current = process_identity(pid)
    if current is None or current["start"] != recorded.get("start"):
        return False
    return recorded.get("exe") in ("", current["exe"])


def is_qemu_process(pid):
    """Name-based check for a VM started without a recorded identity."""
    system = host_os()
    if system == WINDOWS:
        image = _windows_image_name(pid).replace("\\", "/").rsplit("/", 1)[-1]
        return image.lower().startswith(QEMU_IMAGE_PREFIX) and is_alive(pid)
    if system == "macos":
        return _ps_is_qemu(pid)
    return _linux_is_qemu(pid)
