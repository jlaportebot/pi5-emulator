"""Run one image VM: firmware, then QEMU, again after every reboot of the guest.

``python -m lobstervm.supervise NAME`` is started by ``lobstervm start``; its
pid is the VM's pid. QEMU is its child, in the same process group (job object
on Windows), and runs with ``-no-reboot``: a guest reboot arrives as the QMP
event ``SHUTDOWN`` with reason ``guest-reset``, and the boot files are read
from the card again, so a kernel updated in the guest is the one that boots.
Messages go to stderr, which is the VM's ``qemu.log``.
"""
import argparse
import collections
import contextlib
import ctypes
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time

from . import accel, guestsetup, imagevm, lastgood, paths, procctl
from .channel import Channel
from .config import VmError
from .firmware import FirmwareError, plan_boot
from .machine import Machine

QMP_CHANNEL = "qmp"
REBOOT_REASONS = ("guest-reset", "host-qmp-system-reset")
#: This many reboots in a row, none after a login prompt, within the time are a
#: boot loop. The time is long because a boot takes minutes without KVM.
LOOP_BOOTS = 5
LOOP_WINDOW_S = 3600.0
READY_TIMEOUT_S = 120.0
#: QEMU closes QMP as the last thing it does; this long for its process to go.
EXIT_GRACE_S = 60.0
PR_SET_PDEATHSIG = 1
#: What systemd prints, from the kernel's timestamp on, when the 90 s it gives
#: the boot generators run out. Both lines: other freezes are real faults.
FROZEN = re.compile(
    rb"(?m)^\[ *\d+\.\d+\] systemd\[1\]: Failed to fork off sandboxing environment "
    rb"for executing generators: Protocol error\r?\n(?:[^\n]*\n){0,8}?"
    rb"\[ *\d+\.\d+\] systemd\[1\]: Freezing execution\.\r?$")
LOGIN_PROMPT = re.compile(rb"(?m)^[\w.-]+ login: ")
#: Lines the kernel and systemd print on their own, at any moment.
SYSTEM_LINE = re.compile(rb"\[\s*(\d+\.\d+|OK|FAILED|DEPEND|INFO)")
LOGIN_FAILED = (b"Login incorrect", b"Login timed out", b"login: ")
#: Serial output kept between two looks, enough for the lines above.
KEPT_BYTES = 4096
FREEZE_RESTARTS = 2
FREEZE_POLL_S = 5.0
RESTART, GIVE_UP, REPORT = "restart", "give up", "report"


def freeze_verdict(accelerator, reached_login, restarts, name):
    """``(what to do, what to tell the user)`` about a guest whose startup froze."""
    slow = "the guest's startup timed out because this computer is slow or busy"
    if accelerator == accel.KVM:
        return REPORT, ("the guest's startup timed out under KVM, where a slow computer "
                        "does not explain it; this looks like a fault and the VM is not "
                        f"restarted. See `lobstervm serial {name}`.")
    if reached_login:
        return REPORT, (f"{slow}; not starting it again because it had reached a login "
                        f"before. Use `lobstervm stop {name} --force`, then start it.")
    if restarts < FREEZE_RESTARTS:
        return RESTART, f"{slow}; starting it again, {restarts + 1} of {FREEZE_RESTARTS}"
    return GIVE_UP, (f"{slow}, also after {FREEZE_RESTARTS} restarts; stopped. Close other "
                     "programs and try again, or give the VM fewer cores: "
                     f"`lobstervm start {name} --cpus 2`.")


def say(text):
    print(f"lobstervm: {text}", file=sys.stderr, flush=True)


def _die_with_parent():
    """Linux: QEMU must not outlive a supervisor that is killed outright."""
    ctypes.CDLL(None).prctl(PR_SET_PDEATHSIG, signal.SIGKILL)


def _child_options():
    if paths.host_os() == paths.WINDOWS:
        return {"creationflags": 0x08000000}  # CREATE_NO_WINDOW
    if paths.host_os() == paths.LINUX:
        return {"preexec_fn": _die_with_parent}
    return {}


class BootLoop:
    """Counts the guest's reboots that no login prompt came before."""

    def __init__(self):
        self.times = collections.deque(maxlen=LOOP_BOOTS)

    def rebooted(self, reached_login, now):
        """Whether the guest is now known to reboot for ever."""
        if reached_login:
            self.times.clear()
            return False
        self.times.append(now)
        return len(self.times) == LOOP_BOOTS and now - self.times[0] <= LOOP_WINDOW_S


def logged_in_as(text, user):
    """Whether ``login`` let ``user`` in, in the serial output ``text``.

    No shell prompt is assumed: after the name and ``Password:`` the first line
    that is not the system's own is either ``login``'s refusal or the session.
    """
    for after in re.split(rb"login: " + re.escape(user.encode()) + rb"[ \t]*\n", text)[1:]:
        for line in after.partition(b"Password:")[2].split(b"\n")[1:]:
            line = line.strip()
            if not line or SYSTEM_LINE.match(line):
                continue
            # The end of the output may hold the first half of a refusal.
            if not any(word in line or word.startswith(line) for word in LOGIN_FAILED):
                return True
            break
    return False


def shutdown_reason(lines):
    """The reason of the last QMP ``SHUTDOWN`` event in ``lines``, read to the end."""
    reason = ""
    for line in lines:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if message.get("event") == "SHUTDOWN":
            reason = message.get("data", {}).get("reason", "")
    return reason


class Supervisor:
    def __init__(self, machine, wanted_accel, tuning=True, cpus=None, last_good=False):
        self.machine, self.config = machine, machine.config
        self.use_last_good = last_good
        self.boot_files, self.cmdline, self.boot_worked = {}, "", False
        self.accelerator, notice = imagevm.choose_accel(wanted_accel)
        self.may_fall_back = wanted_accel == "auto" and self.accelerator == "kvm"
        if notice:
            say(notice)
        self.qmp = Channel(machine.runtime_dir, QMP_CHANNEL)
        self.process = None
        self.tuning, self.cpus = tuning, cpus
        self.restarts, self.verdict, self.reached_login = 0, "", False
        self.logged_in, self._session = False, b""
        marker = machine.store.vm_dir(machine.name) / guestsetup.HASH_MARKER
        #: The account whose password hash is on the boot partition, if any.
        self.account = marker.read_text().strip() if marker.is_file() else ""
        self._seen, self._recent = 0, b""
        self.poll = float(os.environ.get("LOBSTERVM_FREEZE_POLL", FREEZE_POLL_S))
        self.ready_timeout = float(os.environ.get("LOBSTERVM_QMP_TIMEOUT", READY_TIMEOUT_S))
        self.qmp_failure = ""

    def repair_hint(self):
        """How to get into a guest that no longer boots, if there is a way."""
        if not lastgood.load(self.machine.store.vm_dir(self.machine.name)):
            return ""
        return (" To repair it from inside the guest, boot the last set of boot files "
                f"that worked, once: `lobstervm start {self.machine.name} --last-good`")

    def _boot_set(self, disk):
        """The boot files and command line of this boot, and the kernel's name."""
        store, name = self.machine.store, self.machine.name
        if self.use_last_good:
            saved = lastgood.load(store.vm_dir(name))
            if not saved:
                raise VmError("no boot files that worked have been saved yet")
            say("booting the last boot files that worked, not those on the boot partition")
            return (*saved, "the last one that worked")
        base = store.base_image_path(self.config)
        try:
            plan = plan_boot(disk, fmt="qcow2", base=base)
        except FirmwareError as error:
            raise VmError(f"{str(error).rstrip('.')}.{self.repair_hint()}") from error
        for warning in plan.warnings:
            say(f"firmware: {warning}")
        say(f"firmware: booting {plan.kernel_name}")
        return plan.write(store.vm_dir(name) / "boot"), plan.cmdline, plan.kernel_name

    def _command(self):
        """What the firmware does, then the QEMU command that boots the result."""
        disk = self.machine.store.disk_path(self.machine.name)
        self.boot_files, self.cmdline, kernel = self._boot_set(disk)
        endpoint = self.qmp.allocate()
        added = imagevm.guest_options(self.accelerator, self.tuning, self.cpus)
        if added:
            say(f"added to the guest's command line: {added}")
        self.machine.record_boot({"accelerator": self.accelerator, "added": added,
                                  "kernel": kernel})
        channels = self.machine.channel_arguments() + [
            "-chardev", f"socket,id=qmp0,{endpoint.chardev_options()}",
            "-mon", "chardev=qmp0,mode=control"]
        return imagevm.qemu_command(paths.qemu_binary(), self.config, disk,
                                    self.boot_files, f"{self.cmdline} {added}".strip(),
                                    self.accelerator, channels)

    def _worked(self):
        """This boot worked: keep its files for ``--last-good``."""
        if self.boot_worked:
            return
        self.boot_worked = True
        if self.use_last_good:
            return
        try:
            with procctl.deferred_signals():
                lastgood.save(self.machine.store.vm_dir(self.machine.name),
                              self.boot_files, self.cmdline)
        except OSError as error:
            say(f"could not keep a copy of the boot files: {error}")

    def tell(self, message):
        """Say ``message`` in the log and keep it for ``status`` and friends."""
        say(message)
        self.machine.add_notice(f"{message.rstrip('.')}. Log: {self.machine.qemu_log_path}")

    def _look(self):
        """Read the new serial output; the verdict if the startup just froze."""
        with open(self.machine.serial_log_path, "rb") as serial:
            serial.seek(self._seen)
            new = serial.read()
        self._seen += len(new)
        text = self._recent + new
        self._recent = text[-KEPT_BYTES:]
        if self.account and not self.logged_in:
            self._session = (self._session + new)[-KEPT_BYTES:]
            self.logged_in = logged_in_as(imagevm.ANSI.sub(b"", self._session), self.account)
        if LOGIN_PROMPT.search(text):
            self.reached_login, self._recent = True, b""
            self._worked()
        if not FROZEN.search(text):
            return ""
        self._recent = b""  # told once
        verdict, message = freeze_verdict(self.accelerator, self.reached_login,
                                          self.restarts, self.machine.name)
        if verdict == RESTART:
            say(message)
            self.machine.add_notice(message)
        else:
            self.tell(message)
        return verdict

    def _watch_for_freeze(self, control, ended):
        """Quit QEMU over ``control`` if a restart or giving up is due."""
        while not ended.wait(self.poll):
            verdict = self._look()
            if verdict in (RESTART, GIVE_UP):
                self.verdict = verdict
                with contextlib.suppress(OSError):
                    control.sendall(b'{"execute": "quit"}\n')
                return

    def _events(self):
        """Lines from QMP until QEMU closes the connection."""
        deadline = time.monotonic() + self.ready_timeout
        while not self.qmp.is_ready():
            if self.process.poll() is not None:
                return
            if time.monotonic() > deadline:
                self.qmp_failure = "QEMU did not open its control channel"
                return
            time.sleep(0.2)
        self.qmp_ready = True
        self.qmp.restrict()
        try:
            with self.qmp.locate().connect() as sock:
                sock.settimeout(self.ready_timeout)  # for the greeting
                sock.sendall(b'{"execute": "qmp_capabilities"}\n{"execute": "cont"}\n')
                ended = threading.Event()
                watcher = threading.Thread(target=self._watch_for_freeze, daemon=True,
                                           args=(sock, ended))
                watcher.start()
                try:
                    with sock.makefile("rb") as lines:
                        greeting = lines.readline()
                        if not greeting:
                            self.qmp_failure = "QEMU closed the control connection"
                        sock.settimeout(None)
                        yield greeting
                        yield from lines
                finally:
                    ended.set()
                    watcher.join()
                    self._look()  # a login just before a quick reboot counts
        except (OSError, VmError) as error:
            self.qmp_failure = f"the control connection failed: {error}"

    def _remove_password(self):
        """Between two boots: the password hash need not stay on the boot partition."""
        store, name = self.machine.store, self.machine.name
        marker = store.vm_dir(name) / guestsetup.HASH_MARKER
        if not self.logged_in or not marker.exists():
            return
        try:
            with procctl.deferred_signals():  # `stop --force` waits for the write
                guestsetup.remove_password(store.disk_path(name),
                                           store.base_image_path(self.config))
                marker.unlink()
        except (VmError, OSError) as error:
            self.tell(f"the password hash could not be removed from the boot partition: "
                      f"{error}")

    def boot(self):
        """One run of QEMU; ``(exit status, shutdown reason)``."""
        self.boot_worked, self.qmp_failure, self.qmp_ready = False, "", False
        command = self._command()
        self.verdict, self._recent = "", b""
        self._seen = self._serial_start = self.machine.serial_log_path.stat().st_size
        log = self.machine.qemu_log_path
        self._log_start = log.stat().st_size if log.is_file() else 0
        self.process = subprocess.Popen(command, stdin=subprocess.DEVNULL,
                                        stdout=subprocess.DEVNULL, **_child_options())
        reason = shutdown_reason(self._events())
        return self._exit_status(reason), reason

    def _exit_status(self, reason):
        """Wait for QEMU to end; stop it if it can no longer be controlled."""
        # A guest that said why it ends is ending, even if the connection was reset.
        grace = EXIT_GRACE_S if reason or not self.qmp_failure else 2.0
        try:
            status = self.process.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            self.qmp_failure = self.qmp_failure or "QEMU closed the control connection"
            self.process.kill()
            return self.process.wait()
        self.qmp_failure = ""  # it ended by itself: the reason or exit status tells
        return status

    def _kvm_refusal(self, status, reason):
        """What QEMU said if KVM itself did not start, else ``""``.

        That is: QEMU gave up by itself (not by a signal) before it could be
        controlled or before the guest wrote anything, and its error names KVM.
        """
        if not self.may_fall_back or reason or status <= 0:
            return ""
        wrote = self.machine.serial_log_path.stat().st_size > self._serial_start
        if self.qmp_ready and wrote:
            return ""
        try:
            with open(self.machine.qemu_log_path, "rb") as log:
                log.seek(self._log_start)
                lines = log.read().decode("utf-8", "replace").splitlines()
        except FileNotFoundError:
            return ""
        named = [line.strip() for line in lines
                 if "kvm" in line.lower() and not line.startswith("lobstervm:")]
        return named[-1] if named else ""

    def run(self):
        loop = BootLoop()
        while True:
            status, reason = self.boot()
            self._remove_password()
            if self.qmp_failure:
                self.tell(f"lost the control of QEMU ({self.qmp_failure}); it was stopped")
                return 1
            refusal = self._kvm_refusal(status, reason)
            self.may_fall_back = False  # only the very first start can fall back
            if refusal:
                self.tell("this VM runs in software, which is much slower, because KVM "
                          f"did not start: {refusal}")
                self.accelerator = "tcg"
                continue
            if self.verdict == RESTART:
                self.restarts += 1
                continue
            if self.verdict == GIVE_UP:
                return 1
            if reason == "guest-shutdown" and not status:
                self._worked()
            if reason not in REBOOT_REASONS:
                self._ended(reason, status)
                return status
            if loop.rebooted(self.boot_worked, time.monotonic()):
                self.tell(f"the guest rebooted {LOOP_BOOTS} times without reaching a login "
                          "prompt; stopped. See `lobstervm serial` for what it printed."
                          f"{self.repair_hint()}")
                return 1
            self.use_last_good = False
            say("the guest rebooted; running the firmware again")

    def _ended(self, reason, status):
        """Tell about every end but the guest powering itself off."""
        if reason == "guest-shutdown" and not status:
            say("the guest powered off")
        elif reason == "host-qmp-quit":
            self.tell("the VM was switched off from the host, like pulling the plug")
        else:
            if reason and not status:
                how = reason
            elif status < 0:
                how = f"QEMU was killed by signal {-status}"
            else:
                how = f"QEMU exit status {status}"
            self.tell(f"the VM ended unexpectedly ({how}).{self.repair_hint()}")

    def close(self):
        if self.process and self.process.poll() is None:
            self.process.kill()
            self.process.wait()


def _exit_on_signal(number, _frame):
    sys.exit(128 + number)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="lobstervm.supervise")
    parser.add_argument("name")
    parser.add_argument("--accel")
    parser.add_argument("--no-tuning", action="store_true")
    parser.add_argument("--cpus", type=int)
    parser.add_argument("--last-good", action="store_true")
    args = parser.parse_args(argv)
    for name in ("SIGTERM", "SIGINT", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _exit_on_signal)
    try:
        machine = Machine(args.name)
    except (VmError, OSError, ValueError) as error:
        say(f"cannot run {args.name}: {error}")
        return 1
    return _supervise(machine, args)


def _supervise(machine, args):
    """Run the VM; whatever ends this, a notice or a normal power-off is left."""
    supervisor, failure = None, ""
    machine.supervised_path.write_text(f"{os.getpid()}\n")
    try:
        supervisor = Supervisor(machine, args.accel or machine.config.accel,
                                not args.no_tuning, args.cpus, args.last_good)
        return supervisor.run()
    except (VmError, FirmwareError, paths.MissingComponent, OSError) as error:
        failure = f"cannot start {args.name}: {error}"
        return 1
    except SystemExit:
        failure = "the VM's process was told to end, and the VM with it"
        raise
    except BaseException as error:  # recorded, then raised again
        failure = f"lobstervm itself failed ({type(error).__name__}: {error})"
        raise
    finally:
        if supervisor:
            supervisor.close()
        if failure:
            say(failure)
            machine.add_notice(f"{failure.rstrip('.')}. Log: {machine.qemu_log_path}")
        machine.supervised_path.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
