"""Run one image VM: firmware, then QEMU, again after every reboot of the guest.

``python -m lobstervm.supervise NAME`` is started by ``lobstervm start``; its
pid is the VM's pid. QEMU is its child, in the same process group (job object
on Windows), and runs with ``-no-reboot``: a guest reboot arrives as the QMP
event ``SHUTDOWN`` with reason ``guest-reset``, and the boot files are read
from the card again, so a kernel updated in the guest is the one that boots.
Messages go to stderr, which is the VM's ``qemu.log``.
"""
import argparse
import ctypes
import json
import signal
import subprocess
import sys
import time

from . import imagevm, paths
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
    def __init__(self, machine, wanted_accel):
        self.machine, self.config = machine, machine.config
        self.accelerator, notice = imagevm.choose_accel(wanted_accel)
        self.may_fall_back = wanted_accel == "auto" and self.accelerator == "kvm"
        if notice:
            say(notice)
        self.qmp = Channel(machine.runtime_dir, QMP_CHANNEL)
        self.process = None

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
        channels = self.machine.channel_arguments() + [
            "-chardev", f"socket,id=qmp0,{endpoint.chardev_options()}",
            "-mon", "chardev=qmp0,mode=control"]
        return imagevm.qemu_command(paths.qemu_binary(), self.config, disk, files,
                                    plan.cmdline, self.accelerator, channels)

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
                with sock.makefile("rb") as lines:
                    yield from lines
        except (OSError, VmError) as error:
            say(f"lost the QEMU control connection: {error}")

    def boot(self):
        """One run of QEMU; ``(exit status, shutdown reason)``."""
        self.process = subprocess.Popen(self._command(), stdin=subprocess.DEVNULL,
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
            if reason not in REBOOT_REASONS:
                say(f"the VM ended ({reason or f'QEMU exit status {status}'})")
                return status
            quick = quick + 1 if time.monotonic() - began < LOOP_SECONDS else 0
            if quick >= LOOP_BOOTS:
                say(f"the guest rebooted {quick} times in a row right after starting; "
                    "giving up. See `lobstervm serial` for what it printed")
                return 1
            say("the guest rebooted; running the firmware again")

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
    args = parser.parse_args(argv)
    for name in ("SIGTERM", "SIGINT", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _exit_on_signal)
    supervisor = None
    try:
        machine = Machine(args.name)
        supervisor = Supervisor(machine, args.accel or machine.config.accel)
        return supervisor.run()
    except (VmError, FirmwareError, paths.MissingComponent, OSError) as error:
        say(f"cannot run {args.name}: {error}")
        return 1
    finally:
        if supervisor:
            supervisor.close()


if __name__ == "__main__":
    sys.exit(main())
