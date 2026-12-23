"""Run one image VM: firmware, then QEMU, again after every reboot of the guest.

``python -m lobstervm.supervise NAME`` is started by ``lobstervm start``; its
pid is the VM's pid. QEMU is its child, in the same process group (job object
on Windows), and runs with ``-no-reboot``: a guest reboot arrives as the QMP
event ``SHUTDOWN`` with reason ``guest-reset``, and the boot files are read
from the card again, so a kernel updated in the guest is the one that boots.
Messages go to stderr, which is the VM's ``qemu.log``.
"""
import argparse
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

from . import accel, imagevm, paths
from .channel import Channel
from .config import VmError
from .firmware import FirmwareError, plan_boot
from .machine import Machine

QMP_CHANNEL = "qmp"
REBOOT_REASONS = ("guest-reset", "host-qmp-system-reset")
#: This many boots in a row that each end within the time are a boot loop.
LOOP_BOOTS = 5
LOOP_SECONDS = 30.0
READY_TIMEOUT_S = 120.0
PR_SET_PDEATHSIG = 1
#: What systemd prints, from the kernel's timestamp on, when the 90 s it gives
#: the boot generators run out. Both lines: other freezes are real faults.
FROZEN = re.compile(
    rb"(?m)^\[ *\d+\.\d+\] systemd\[1\]: Failed to fork off sandboxing environment "
    rb"for executing generators: Protocol error\r?\n(?:[^\n]*\n){0,8}?"
    rb"\[ *\d+\.\d+\] systemd\[1\]: Freezing execution\.\r?$")
LOGIN_PROMPT = re.compile(rb"(?m)^[\w.-]+ login: ")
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
    def __init__(self, machine, wanted_accel, tuning=True, cpus=None):
        self.machine, self.config = machine, machine.config
        self.accelerator, notice = imagevm.choose_accel(wanted_accel)
        self.may_fall_back = wanted_accel == "auto" and self.accelerator == "kvm"
        if notice:
            say(notice)
        self.qmp = Channel(machine.runtime_dir, QMP_CHANNEL)
        self.process = None
        self.tuning, self.cpus = tuning, cpus
        self.restarts, self.verdict, self.reached_login = 0, "", False
        self._seen, self._recent = 0, b""
        self.poll = float(os.environ.get("LOBSTERVM_FREEZE_POLL", FREEZE_POLL_S))

    def _command(self):
        """What the firmware does, then the QEMU command that boots the result."""
        store, name = self.machine.store, self.machine.name
        disk = store.disk_path(name)
        plan = plan_boot(disk, fmt="qcow2", base=store.base_image_path(self.config))
        for warning in plan.warnings:
            say(f"firmware: {warning}")
        say(f"firmware: booting {plan.kernel_name}")
        files = plan.write(store.vm_dir(name) / "boot")
        endpoint = self.qmp.allocate()
        added = imagevm.guest_options(self.accelerator, self.tuning, self.cpus)
        if added:
            say(f"added to the guest's command line: {added}")
        self.machine.record_boot({"accelerator": self.accelerator, "added": added,
                                  "kernel": plan.kernel_name})
        channels = self.machine.channel_arguments() + [
            "-chardev", f"socket,id=qmp0,{endpoint.chardev_options()}",
            "-mon", "chardev=qmp0,mode=control"]
        return imagevm.qemu_command(paths.qemu_binary(), self.config, disk, files,
                                    f"{plan.cmdline} {added}".strip(), self.accelerator,
                                    channels)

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
        if LOGIN_PROMPT.search(text):
            self.reached_login, self._recent = True, b""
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
        deadline = time.monotonic() + READY_TIMEOUT_S
        while not self.qmp.is_ready():
            if self.process.poll() is not None or time.monotonic() > deadline:
                return
            time.sleep(0.2)
        self.qmp.restrict()
        try:
            with self.qmp.locate().connect() as sock:
                sock.settimeout(None)
                sock.sendall(b'{"execute": "qmp_capabilities"}\n{"execute": "cont"}\n')
                ended = threading.Event()
                watcher = threading.Thread(target=self._watch_for_freeze, daemon=True,
                                           args=(sock, ended))
                watcher.start()
                try:
                    with sock.makefile("rb") as lines:
                        yield from lines
                finally:
                    ended.set()
                    watcher.join()
                    self._look()  # a login just before a quick reboot counts
        except (OSError, VmError) as error:
            say(f"lost the QEMU control connection: {error}")

    def boot(self):
        """One run of QEMU; ``(exit status, shutdown reason)``."""
        command = self._command()
        self.verdict, self._recent = "", b""
        self._seen = self.machine.serial_log_path.stat().st_size
        self.process = subprocess.Popen(command, stdin=subprocess.DEVNULL,
                                        stdout=subprocess.DEVNULL, **_child_options())
        reason = shutdown_reason(self._events())
        return self.process.wait(), reason

    def run(self):
        quick = 0
        while True:
            began = time.monotonic()
            status, reason = self.boot()
            if status and not reason and self.may_fall_back:
                say("KVM did not work on this host; using software emulation (slower)")
                self.accelerator, self.may_fall_back = "tcg", False
                continue
            if self.verdict == RESTART:
                self.restarts += 1
                continue
            if self.verdict == GIVE_UP:
                return 1
            if reason not in REBOOT_REASONS:
                self._ended(reason, status)
                return status
            quick = quick + 1 if time.monotonic() - began < LOOP_SECONDS else 0
            if quick >= LOOP_BOOTS:
                self.tell(f"the guest rebooted {quick} times in a row right after starting; "
                          "giving up. See `lobstervm serial` for what it printed")
                return 1
            say("the guest rebooted; running the firmware again")

    def _ended(self, reason, status):
        """Tell about every end but the guest powering itself off."""
        if reason == "guest-shutdown" and not status:
            say("the guest powered off")
        elif reason == "host-qmp-quit":
            self.tell("the VM was switched off from the host, like pulling the plug")
        else:
            how = reason if reason and not status else f"QEMU exit status {status}"
            self.tell(f"the VM ended unexpectedly ({how})")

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
                                not args.no_tuning, args.cpus)
        return supervisor.run()
    except (VmError, FirmwareError, paths.MissingComponent, OSError) as error:
        failure = f"cannot run {args.name}: {error}"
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
