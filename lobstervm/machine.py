"""Control one VM: start/stop, monitor commands, serial console, input, snapshots.

A running VM is a detached QEMU process plus a runtime directory:

    monitor.sock   HMP monitor (unix socket, or monitor.port with its TCP port)
    serial.sock    guest serial console (or serial.port); QEMU also appends
                   everything the guest prints to serial.log
    serial.log     everything the guest printed on serial
    qemu.log       QEMU's own stderr
    qemu.pid       QEMU's pid
    qemu.identity  QEMU's start time and executable (guards against pid reuse)

Because all state is on disk, any process (CLI, GUI, test harness) can attach
to a VM that another process started.
"""
import contextlib
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

from . import accel, features, lastgood, paths, ppm, procctl
from .channel import Channel, Endpoint
from .config import AUTO_ACCEL, VmError, VmStore
from .display import display_argument, resolve_display

HMP_PROMPT = b"(qemu) "
HMP_TIMEOUT_S = 30.0
# The guest shell prints "lobster:<cwd># " and does NOT terminate it with a
# newline (the cursor sits right after the prompt), so the pattern must not
# anchor on end-of-line.
SHELL_PROMPT_PATTERN = re.compile(rb"lobster:[^\r\n]*# ")
DESKTOP_READY_MARKER = b"desktop-ready"
LOGIN_WAIT_MARKER = b"waiting for login"
BOOT_TIMEOUT_S = 90.0
STOP_TIMEOUT_S = 20.0
POLL_INTERVAL_S = 0.2
MOUSE_LEFT = 1
MONITOR_CHANNEL = "monitor"
SERIAL_CHANNEL = "serial"
MONITOR_START_TIMEOUT_S = 60.0
SCREENSHOT_WRITE_TIMEOUT_S = 10.0
PNG_UNSUPPORTED_MESSAGE = "PNG support"
LOG_TAIL_CHARS = 600
POWEROFF_GRACE_S = 5.0
#: An image VM's supervisor finishes its own writes after QEMU has quit.
IMAGE_END_GRACE_S = 120.0
#: An image VM's firmware reads its boot files before QEMU starts.
IMAGE_START_TIMEOUT_S = 600.0
REPLACE_ATTEMPTS = 20
REPLACE_RETRY_S = 0.05
LEGACY_DEVICE_ENV = ("LBST_RES", "LBST_SHARE", "LBST_DISKIMG")
#: Modifiers the fork's ``lkey`` command understands.
KEY_MODIFIERS = ("shift", "ctrl", "alt")
MODIFIER_SEPARATORS = re.compile(r"[\s,+-]+")


class Machine:
    """Handle to a VM defined in a :class:`VmStore`."""

    def __init__(self, name, store=None):
        self.store = store or VmStore()
        self.name = name
        self.config = self.store.load(name)
        self.runtime_dir = paths.runtime_home() / name
        self.monitor = Channel(self.runtime_dir, MONITOR_CHANNEL)
        self.serial = Channel(self.runtime_dir, SERIAL_CHANNEL)
        self.monitor_path = self.monitor.socket_path
        self.monitor_endpoint = Endpoint(path=str(self.monitor.socket_path))
        self.serial_endpoint = Endpoint(path=str(self.serial.socket_path))
        self.serial_log_path = self.runtime_dir / "serial.log"
        self.qemu_log_path = self.runtime_dir / "qemu.log"
        self.pid_path = self.runtime_dir / "qemu.pid"
        self.identity_path = self.runtime_dir / "qemu.identity"
        #: Image VMs: what the supervisor has to tell, and how it last booted.
        self.notices_path = self.runtime_dir / "notices.log"
        self.boot_record_path = self.runtime_dir / "boot.json"
        #: Exists while a supervisor has not yet said how its VM ended.
        self.supervised_path = self.runtime_dir / "supervised"

    # ── lifecycle ────────────────────────────────────────────────────

    def pid(self):
        """PID of the running QEMU, or None when the VM is stopped."""
        try:
            pid = int(self.pid_path.read_text().strip())
        except (FileNotFoundError, ValueError):
            return None
        recorded = self._recorded_identity(pid)
        if recorded is None:
            alive = procctl.is_qemu_process(pid)
        else:
            alive = procctl.is_same_process(pid, recorded)
        return pid if alive else None

    def is_running(self):
        return self.pid() is not None

    def start(self, display=None, resume=None, accel_override=None, tuning=True, cpus=None,
              last_good=False):
        """Boot the VM detached. ``resume`` restores a snapshot tag first.

        ``accel_override`` replaces the configured accelerator for this run only.
        """
        if self.is_running():
            raise VmError(f"VM {self.name} is already running (pid {self.pid()})")
        kind = features.IMAGE if self.config.is_image else features.LOBSTER
        features.require_features(paths.qemu_binary(), (kind,))
        if self.config.is_image:
            return self._start_image(resume, accel_override, tuning, cpus, last_good)
        if cpus or not tuning or last_good:
            raise VmError("--cpus, --no-tuning and --last-good are for image VMs only")
        chosen_accel = accel_override or self.config.accel
        require_accel(chosen_accel)
        self._prepare_runtime_dir()
        if not self.store.disk_path(self.name).exists():
            self.store.reset_disk(self.name)
        display = resolve_display(display or self.config.display, paths.qemu_binary())
        command = self._qemu_command(display, resume, chosen_accel)
        return self._launch(command, headless=display == "none").pid

    def add_notice(self, text):
        with open(self.notices_path, "a", encoding="utf-8") as notices:
            notices.write(text + "\n")

    def notices(self):
        """What the last run of an image VM had to tell, oldest first."""
        try:
            lines = self.notices_path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            lines = []
        if self.supervised_path.exists() and not self.is_running():
            lines.append("the VM's process ended without saying why (it was killed, or "
                         f"the computer went down). Log: {self.qemu_log_path}")
        return lines

    def record_boot(self, record):
        self.boot_record_path.write_text(json.dumps(record) + "\n")

    def boot_record(self):
        try:
            return json.loads(self.boot_record_path.read_text())
        except (FileNotFoundError, ValueError):
            return {}

    def _start_image(self, resume, accel_override, tuning, cpus, last_good):
        """Start the supervisor, which runs the firmware and QEMU."""
        if resume:
            raise VmError("snapshots are not supported for image VMs yet")
        chosen = accel_override or self.config.accel
        if chosen != AUTO_ACCEL:
            require_accel(chosen)
        self.store.base_image_path(self.config)
        paths.qemu_binary()
        if last_good and not lastgood.load(self.store.vm_dir(self.name)):
            raise VmError(f"{self.name} has no boot files that worked saved yet: they are "
                          "kept from the first boot that reaches a login prompt")
        self._prepare_runtime_dir()
        command = [sys.executable, "-m", "lobstervm.supervise"]
        if getattr(sys, "frozen", False):
            command = [sys.executable, "_supervise"]
        command += [self.name, "--accel", chosen]
        if not tuning:
            command.append("--no-tuning")
        if cpus:
            command += ["--cpus", str(cpus)]
        if last_good:
            command.append("--last-good")
        return self._launch(command, headless=True).pid

    def _launch(self, command, headless):
        """Spawn QEMU and wait for its monitor; never leaves an orphan behind."""
        process = None
        ready = False
        try:
            # A signal must not land between the spawn and the assignment.
            with procctl.deferred_signals():
                process = self._spawn(command, headless)
            self._wait_for_monitor(process)
            self._record_executable(process.pid)
            ready = True
        finally:
            if not ready and process is not None:
                procctl.kill_child(process)
                self._forget_process()
        return process

    def _spawn(self, command, headless):
        with open(self.qemu_log_path, "wb") as qemu_log:
            process = subprocess.Popen(
                command, env=self._qemu_env(), stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=qemu_log,
                **procctl.detach_options(headless=headless))
        try:
            procctl.adopt(process)
            # The executable is recorded once QEMU is up: a wrapper may still exec.
            self._record_identity(process.pid, executable=False)
            self.pid_path.write_text(f"{process.pid}\n")
        except BaseException:
            procctl.kill_child(process)
            self._forget_process()
            raise
        return process

    def _record_identity(self, pid, executable=True):
        identity = procctl.process_identity(pid)
        if identity is None:
            return
        if not executable:
            identity["exe"] = ""
        # Replace atomically: another process may be reading it.
        partial = self.identity_path.with_suffix(".partial")
        partial.write_text(json.dumps({"pid": pid, **identity}) + "\n")
        _replace_shared_file(partial, self.identity_path)

    def _record_executable(self, pid):
        """Add the executable to the identity of a QEMU that is up and healthy.

        The record written at spawn already identifies it, so a failure here
        is reported and the VM is left running.
        """
        try:
            self._record_identity(pid)
        except VmError as error:
            print(f"lobstervm: {error}; VM {self.name} keeps running", file=sys.stderr)

    def _recorded_identity(self, pid):
        """The identity stored for ``pid``, or None (VM started by an older lobstervm)."""
        try:
            recorded = json.loads(self.identity_path.read_text())
        except (FileNotFoundError, ValueError):
            return None
        return recorded if recorded.get("pid") == pid else None

    def _forget_process(self):
        self.pid_path.unlink(missing_ok=True)
        self.identity_path.unlink(missing_ok=True)

    def _require_lobster(self, what):
        if self.config.is_image:
            raise VmError(f"{what} works only with LobsterOS VMs; use "
                          f"`lobstervm console {self.name}` for this one")

    def wait_desktop(self, timeout=BOOT_TIMEOUT_S):
        """Block until the guest reports its desktop is up; returns boot ms."""
        self._require_lobster("waiting for the desktop")
        self.wait_serial(DESKTOP_READY_MARKER, timeout)
        match = re.search(rb"desktop-ready t_ms=(\d+)", self.serial_bytes())
        return int(match.group(1)) if match else None

    def stop(self, timeout=STOP_TIMEOUT_S, password_for=None):
        """Ask the guest to shut down cleanly; fall back to power-off.

        Returns True if the guest did not shut down and had to be powered off.
        An image VM is never powered off here; ``password_for(user)`` supplies
        the password if ``sudo`` in the guest asks for one.
        """
        if not self.is_running():
            return False
        if self.config.is_image:
            from .imagevm import clean_stop  # imagevm builds on this module

            clean_stop(self, password_for=password_for)
            self._forget_process()
            return False
        self.type_serial("shutdown\n")
        if self._wait_exit(timeout):
            return False
        self.poweroff()
        return True

    def poweroff(self):
        """Pull the plug: quit QEMU immediately."""
        pid = self.pid()
        if pid is None:
            return
        if not self._ask_to_quit() and self.config.is_image:
            # No QEMU to ask: the firmware is being read, or one just ended.
            _end_supervisor(pid)
        grace = IMAGE_END_GRACE_S if self.config.is_image else POWEROFF_GRACE_S
        if not self._wait_exit(grace):
            procctl.force_kill(pid)
            self._wait_exit(POWEROFF_GRACE_S)
        self._forget_process()

    def _ask_to_quit(self):
        """Tell QEMU to quit; False if there is none that listens."""
        if self.config.is_image and not self.monitor.is_ready():
            return False
        try:
            self.hmp("quit", expect_reply=False)
        except (VmError, OSError):
            return False
        return True

    def reset(self):
        self.hmp("system_reset")

    def pause(self):
        self.hmp("stop")

    def resume(self):
        self.hmp("cont")

    def status(self):
        if not self.is_running():
            return "stopped"
        if self.config.is_image and not self.monitor.is_ready():
            return "starting"
        try:
            reply = self.hmp("info status")
        except VmError:
            if not self.config.is_image:
                raise
            return "starting"  # QEMU ended just now: a reboot of the guest
        return "paused" if "paused" in reply else "running"

    # ── monitor ──────────────────────────────────────────────────────

    def hmp(self, line, expect_reply=True):
        """Run one HMP monitor command and return its text output."""
        if not self.is_running():
            raise VmError(f"VM {self.name} is not running")
        with self.monitor.locate().connect() as sock:
            try:
                sock.settimeout(HMP_TIMEOUT_S)
                _read_until_prompt(sock)
                sock.sendall(line.encode() + b"\n")
                if not expect_reply:
                    return ""
                reply = _read_until_prompt(sock)
            except OSError as error:
                raise VmError(f"the connection to the QEMU monitor was lost: {error}") \
                    from error
        return _strip_hmp_echo(reply)

    # ── snapshots ────────────────────────────────────────────────────

    def snapshot_take(self, tag):
        self._require_lobster("a snapshot")
        reply = self.hmp(f"savevm {tag}")
        if "Error" in reply or "rror:" in reply:
            raise VmError(f"snapshot failed: {reply.strip()}")

    def snapshot_restore(self, tag):
        self._require_lobster("a snapshot")
        reply = self.hmp(f"loadvm {tag}")
        if "Error" in reply or "rror:" in reply:
            raise VmError(f"restore failed: {reply.strip()}")

    def snapshot_list(self):
        if self.is_running():
            return _parse_snapshot_table(self.hmp("info snapshots"))
        return self.store.snapshots(self.name)

    def snapshot_delete(self, tag):
        if self.is_running():
            self.hmp(f"delvm {tag}")
        else:
            self.store.delete_snapshot(self.name, tag)

    # ── display + input ──────────────────────────────────────────────

    def screenshot(self, path):
        """Write the guest framebuffer to ``path`` (.png or .ppm)."""
        self._require_lobster("a screenshot (there is no emulated display)")
        path = Path(path).resolve()
        path.unlink(missing_ok=True)
        if path.suffix.lower() != ".png":
            self._screendump(path, "")
        elif PNG_UNSUPPORTED_MESSAGE in self._screendump(path, " -f png"):
            self._screendump_png_via_ppm(path)
        return path

    def _screendump(self, path, fmt):
        """Run HMP ``screendump`` and wait for the file; returns the monitor reply."""
        # HMP unescapes backslashes in strings, so Windows paths need forward slashes.
        reply = self.hmp(f'screendump "{path.as_posix()}"{fmt}')
        if PNG_UNSUPPORTED_MESSAGE not in reply:
            self._wait_file_written(path, reply)
        return reply

    def _screendump_png_via_ppm(self, path):
        """QEMU built without libpng (Windows archive): dump PPM and encode it here."""
        ppm_path = path.with_suffix(".ppm")
        self._screendump(ppm_path, "")
        try:
            path.write_bytes(ppm.ppm_to_png(ppm_path.read_bytes()))
        finally:
            ppm_path.unlink(missing_ok=True)

    def _wait_file_written(self, path, monitor_reply=""):
        """QEMU may reply before the dump is flushed (Windows): wait for a stable size."""
        deadline = time.monotonic() + SCREENSHOT_WRITE_TIMEOUT_S
        last_size = -1
        while time.monotonic() < deadline:
            size = path.stat().st_size if path.exists() else 0
            if size > 0 and size == last_size:
                return
            last_size = size
            time.sleep(POLL_INTERVAL_S)
        raise VmError(f"screenshot was not written to {path} "
                      f"(monitor said: {monitor_reply.strip() or 'nothing'})")

    def mouse_move(self, x, y):
        self.hmp(f"lmouse {int(x)} {int(y)}")

    def mouse_wheel(self, dy, dx=0):
        """Scroll the wheel: ``dy`` notches (+ up, - down), ``dx`` (+ right, - left)."""
        self.hmp(f"lwheel {int(dy)} {int(dx)}")

    def mouse_button(self, pressed, button=MOUSE_LEFT):
        self.hmp(f"lclick {button if pressed else 0}")

    def click(self, x, y, button=MOUSE_LEFT, hold_s=0.15):
        self.mouse_move(x, y)
        self.mouse_button(True, button)
        time.sleep(hold_s)
        self.mouse_button(False, button)

    def double_click(self, x, y):
        self.click(x, y, hold_s=0.05)
        time.sleep(0.08)
        self.click(x, y, hold_s=0.05)

    def drag(self, x0, y0, x1, y1, steps=8):
        self.mouse_move(x0, y0)
        self.mouse_button(True)
        for step in range(1, steps + 1):
            self.mouse_move(x0 + (x1 - x0) * step // steps,
                            y0 + (y1 - y0) * step // steps)
        self.mouse_button(False)

    def key(self, scancode, mods=""):
        """Press+release a Set-1 scancode; ``mods`` like "ctrl shift"."""
        self.hmp(f"lkey {scancode:#x} {_modifier_argument(mods)}".rstrip())

    # ── serial console ───────────────────────────────────────────────

    def serial_bytes(self):
        try:
            return self.serial_log_path.read_bytes()
        except FileNotFoundError:
            return b""

    def type_serial(self, text):
        """Send raw text to the guest's serial console."""
        if not self.is_running():
            raise VmError(f"VM {self.name} is not running")
        self.serial.locate().send(text.encode())

    def shell(self, command, timeout=60.0):
        """Run a guest shell command over serial; return what it printed.

        Completion is detected by the shell prompt: the guest prints its
        prompt before reading a command and reprints it once the command
        finishes, so the prompt count must grow by one.
        """
        self._require_lobster("`shell`")
        offset = len(self.serial_bytes())
        prompts_before = len(SHELL_PROMPT_PATTERN.findall(self.serial_bytes()))
        self.type_serial(command + "\n")
        deadline = time.monotonic() + timeout
        encoded = command.encode()
        while time.monotonic() < deadline:
            output = self.serial_bytes()[offset:]
            if len(SHELL_PROMPT_PATTERN.findall(self.serial_bytes())) > prompts_before:
                echoed = output.find(encoded)
                if echoed >= 0:
                    return _shell_output(output[echoed:], command)
                return ""
            time.sleep(POLL_INTERVAL_S)
        raise VmError(f"guest shell did not finish {command!r} in {timeout:.0f}s")

    def send_line(self, text):
        """Type one line on the serial console and return without waiting.

        Use this for foreground programs and REPLs that do not hand the
        console back to the shell prompt; poll the log with
        :meth:`wait_serial` for the evidence you expect.
        """
        self.type_serial(text + "\n")

    def wait_serial(self, marker, timeout, since_offset=0):
        """Block until ``marker`` appears on serial at/after ``since_offset``.

        Returns the offset just past the match. Raises :class:`VmError` on
        timeout or when the VM exits while waiting.
        """
        deadline = time.monotonic() + timeout
        while True:
            found = self.serial_bytes().find(marker, since_offset)
            if found >= 0:
                return found + len(marker)
            if not self.is_running():
                raise VmError(f"VM {self.name} exited while waiting for {marker!r}")
            if time.monotonic() >= deadline:
                break
            time.sleep(POLL_INTERVAL_S)
        raise VmError(f"timed out after {timeout:.0f}s waiting for {marker!r} on serial")

    # ── internals ────────────────────────────────────────────────────

    def _prepare_runtime_dir(self):
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self._forget_process()
        self.serial_log_path.write_bytes(b"")
        self.notices_path.unlink(missing_ok=True)
        self.boot_record_path.unlink(missing_ok=True)
        self.supervised_path.unlink(missing_ok=True)
        self.monitor_endpoint = self.monitor.allocate()
        self.serial_endpoint = self.serial.allocate()

    def _qemu_command(self, display, resume, accel_choice=None):
        config = self.config
        disk = self.store.disk_path(self.name)
        command = [
            str(paths.qemu_binary()),
            "-M", f"{config.machine_type},graphics=on",
            "-m", f"{config.memory_gb}G",
            *accel.qemu_arguments(accel_choice or config.accel),
            "-kernel", str(config.kernel_path),
            "-dtb", str(paths.default_dtb()),
            "-drive", f"if=none,id=lobsterdisk,file={disk},format=qcow2",
            *self.channel_arguments(),
            "-display", display_argument(display),
        ]
        command += _device_arguments(config)
        if not config.audio or display == "none":
            command += ["-audio", "none"]
        if resume:
            command += ["-loadvm", resume]
        return command + list(config.extra_args)

    def channel_arguments(self):
        """The monitor and serial console options, at the recorded endpoints."""
        self.monitor_endpoint = self.monitor.locate()
        self.serial_endpoint = self.serial.locate()
        log = _qemu_option_value(str(self.serial_log_path))
        return [
            "-chardev", f"socket,id=mon0,{self.monitor_endpoint.chardev_options()}",
            "-mon", "chardev=mon0,mode=readline",
            "-chardev", f"socket,id=ser0,{self.serial_endpoint.chardev_options()},"
                        f"logfile={log},logappend=on",
            "-serial", "chardev:ser0",
        ]

    def _qemu_env(self):
        env = dict(os.environ)
        for stale in LEGACY_DEVICE_ENV:
            env.pop(stale, None)
        if self.config.is_image:
            # The supervisor must find this package and this VM store.
            package_root = str(Path(__file__).resolve().parent.parent)
            old = env.get("PYTHONPATH")
            env["PYTHONPATH"] = package_root + (os.pathsep + old if old else "")
            env["LOBSTERVM_HOME"] = str(self.store.root.resolve())
        return env

    def _wait_for_monitor(self, process):
        timeout = IMAGE_START_TIMEOUT_S if self.config.is_image else MONITOR_START_TIMEOUT_S
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if process.poll() is not None:
                if self.config.is_image and self.notices():
                    raise VmError(self.notices()[-1])
                tail = self.qemu_log_path.read_text(errors="replace")[-LOG_TAIL_CHARS:]
                who = "the VM's process" if self.config.is_image else "QEMU"
                raise VmError(f"{who} exited during startup:\n{tail}")
            if self.monitor.is_ready():
                self.monitor.restrict()
                self.serial.restrict()
                return
            time.sleep(POLL_INTERVAL_S)
        log = self.qemu_log_path.read_text(errors="replace")[-LOG_TAIL_CHARS:]
        raise VmError(f"QEMU monitor never became reachable; qemu.log:\n{log}")

    def _wait_exit(self, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.is_running():
                self._forget_process()
                return True
            time.sleep(POLL_INTERVAL_S)
        return False


def _end_supervisor(pid):
    """Tell an image VM's supervisor to end. It finishes a write it is making."""
    if paths.host_os() == paths.WINDOWS:
        procctl.force_kill(pid)
        return
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGTERM)


def _modifier_argument(mods):
    """``lkey`` takes one argument, so several modifiers are joined by commas.

    Separated by spaces, the monitor rejects the whole command and no key is sent.
    """
    names = [name for name in MODIFIER_SEPARATORS.split(mods.lower()) if name]
    unknown = [name for name in names if name not in KEY_MODIFIERS]
    if unknown:
        raise VmError(f"unknown key modifier {unknown[0]!r}; use {', '.join(KEY_MODIFIERS)}")
    return ",".join(names)


def _replace_shared_file(source, target):
    """``os.replace``, retried while another process holds ``target`` open.

    Windows refuses the replacement for as long as a reader has the file.
    """
    for attempt in range(1, REPLACE_ATTEMPTS + 1):
        try:
            os.replace(source, target)
            return
        except PermissionError as error:
            if attempt == REPLACE_ATTEMPTS:
                source.unlink(missing_ok=True)
                raise VmError(f"cannot update {target}: {error}") from error
        time.sleep(REPLACE_RETRY_S)


def require_accel(choice):
    """Raise a ``VmError`` that explains why ``choice`` cannot run on this host."""
    if choice != accel.KVM:
        return
    reason = accel.kvm_unavailable_reason()
    if reason:
        raise VmError(f"accel=kvm is not available: {reason}; "
                      f"{accel.SWITCH_BACK_HINT}, or start once with `--accel tcg`")


def _qemu_option_value(text):
    """QEMU option values treat a comma as a separator; a literal one is doubled."""
    return text.replace(",", ",,")


def _device_arguments(config):
    width, height = config.resolution.split("x")
    arguments = [
        "-global", f"lobster-sys.width={width}",
        "-global", f"lobster-sys.height={height}",
    ]
    if config.shared_folder:
        folder = _qemu_option_value(config.shared_folder)
        arguments += ["-global", f"lobster-share.dir={folder}"]
    if config.host_compile_libc:
        libc = _qemu_option_value(config.host_compile_libc)
        arguments += ["-global", f"lobster-net.compile-libc={libc}"]
    return arguments


def _read_until_prompt(sock):
    data = b""
    while not data.endswith(HMP_PROMPT):
        try:
            chunk = sock.recv(65536)
        except socket.timeout as error:
            raise VmError("QEMU monitor did not answer") from error
        if not chunk:
            break
        data += chunk
    return data


def _strip_hmp_echo(reply):
    """Drop the echoed command line (with its readline escapes) and prompt."""
    text = reply.decode("utf-8", "replace")
    if text.endswith(HMP_PROMPT.decode()):
        text = text[: -len(HMP_PROMPT)]
    _, _, body = text.partition("\n")
    return body.replace("\r", "")


def _parse_snapshot_table(table):
    tags = []
    for line in table.splitlines():
        parts = line.split()
        if len(parts) >= 2 and (parts[0].isdigit() or parts[0] == "--"):
            tags.append(parts[1])
    return tags


def _shell_output(raw, command):
    """Text between the echoed command line and the next shell prompt."""
    text = raw.decode("utf-8", "replace").replace("\r", "")
    _, _, after_echo = text.partition(command)
    body, _, _ = after_echo.rpartition("\n")
    return body.strip("\n")
