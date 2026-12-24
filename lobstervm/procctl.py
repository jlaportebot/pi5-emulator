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
import sys
import threading
from ctypes import wintypes
from pathlib import Path

from .paths import WINDOWS, host_os

CREATE_NEW_PROCESS_GROUP = 0x00000200
DETACHED_PROCESS = 0x00000008
CREATE_NO_WINDOW = 0x08000000
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_TERMINATE = 0x0001
JOB_OBJECT_TERMINATE = 0x0008
DUPLICATE_SAME_ACCESS = 0x0002
JOB_NAME = "lobstervm-job-{}"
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


def signatures():
    """``{name: (argtypes, restype)}`` of every kernel32 call made here.

    Without them ctypes passes a handle as a 32-bit int and truncates what a
    64-bit kernel returns.
    """
    handle, dword, flag = wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL
    name, code = wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)
    time_of = ctypes.POINTER(ctypes.c_ulonglong)
    return {
        "OpenProcess": ([dword, flag, dword], handle),
        "GetExitCodeProcess": ([handle, code], flag),
        "CloseHandle": ([handle], flag),
        "GetCurrentProcess": ([], handle),
        "TerminateProcess": ([handle, wintypes.UINT], flag),
        "QueryFullProcessImageNameW": ([handle, dword, wintypes.LPWSTR, code], flag),
        "GetProcessTimes": ([handle, time_of, time_of, time_of, time_of], flag),
        "CreateJobObjectW": ([ctypes.c_void_p, name], handle),
        "OpenJobObjectW": ([dword, flag, name], handle),
        "AssignProcessToJobObject": ([handle, handle], flag),
        "TerminateJobObject": ([handle, wintypes.UINT], flag),
        "DuplicateHandle": ([handle, handle, handle, ctypes.POINTER(handle), dword,
                             flag, dword], flag),
    }


def _declare(library):
    for name, (arguments, result) in signatures().items():
        function = getattr(library, name)
        function.argtypes, function.restype = arguments, result
    return library


def _kernel32():
    # A private instance: the declarations do not leak into ctypes.windll.
    return _declare(ctypes.WinDLL("kernel32", use_last_error=True))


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


def _raise_all(numbers):
    """Raise every signal in turn, also when an earlier one's handler raises."""
    if not numbers:
        return
    try:
        signal.raise_signal(numbers[0])
    finally:
        _raise_all(numbers[1:])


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
        _raise_all(received)


def adopt(process):
    """Make a just started child killable together with whatever it starts.

    On POSIX :func:`detach_options` already gave it a session of its own. On
    Windows it goes into a job object named after its pid. The job does not
    kill on close, as a VM outlives the command that started it; a handle
    duplicated into the child keeps the name open for later commands.
    """
    if host_os() != WINDOWS:
        return
    kernel32 = _kernel32()
    job = kernel32.CreateJobObjectW(None, JOB_NAME.format(process.pid))
    if not job:
        _report_job_failure("CreateJobObjectW", process.pid)
        return
    child = int(process._handle)
    try:
        if not kernel32.AssignProcessToJobObject(job, child):
            _report_job_failure("AssignProcessToJobObject", process.pid)
            return
        unused = wintypes.HANDLE()
        if not kernel32.DuplicateHandle(kernel32.GetCurrentProcess(), job, child,
                                        ctypes.byref(unused), 0, False,
                                        DUPLICATE_SAME_ACCESS):
            _report_job_failure("DuplicateHandle", process.pid)
    finally:
        kernel32.CloseHandle(job)


def _report_job_failure(call, pid):
    error = getattr(ctypes, "get_last_error", lambda: 0)()
    print(f"lobstervm: warning: {call} failed (Windows error {error}); stopping the "
          f"VM with --force may leave processes started by pid {pid} running",
          file=sys.stderr)


def _terminate_job(kernel32, pid):
    job = kernel32.OpenJobObjectW(JOB_OBJECT_TERMINATE, False, JOB_NAME.format(pid))
    if not job:
        return
    try:
        kernel32.TerminateJobObject(job, FORCED_EXIT_CODE)
    finally:
        kernel32.CloseHandle(job)


def _leads_own_group(pid):
    """True if ``pid`` heads a process group other than the caller's."""
    try:
        return os.getpgid(pid) == pid and pid != os.getpgrp()
    except OSError:
        return False


def force_kill(pid):
    """Kill ``pid`` and what it started (SIGKILL / TerminateJobObject).

    ``pid`` must be a process :func:`detach_options` detached: only then is
    its group one that lobstervm created.
    """
    if host_os() != WINDOWS:
        if _leads_own_group(pid):
            os.killpg(pid, signal.SIGKILL)
        else:
            os.kill(pid, signal.SIGKILL)
        return
    kernel32 = _kernel32()
    _terminate_job(kernel32, pid)
    handle = kernel32.OpenProcess(PROCESS_TERMINATE, False, pid)
    if not handle:
        return
    try:
        kernel32.TerminateProcess(handle, FORCED_EXIT_CODE)
    finally:
        kernel32.CloseHandle(handle)


def kill_child(process):
    """Kill and reap a child this process started, with whatever it started.

    The group is named by the child's pid even after the child itself has
    exited, so what a wrapper left behind is still reached.
    """
    if host_os() != WINDOWS:
        # Gone already, or (macOS) only zombies are left in the group.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
    else:
        _terminate_job(_kernel32(), process.pid)
    process.kill()
    process.wait()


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
