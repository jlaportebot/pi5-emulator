"""Image VMs: a Raspberry Pi 5 image the user brought, on the emulated card.

This module creates them, builds QEMU's command line and shuts them down
cleanly. Running one is the job of :mod:`lobstervm.supervise`.
"""
import ctypes
import os
import re
import shutil
import sys
import time

from . import accel, guestsetup, images
from .config import AUTO_ACCEL, CLAIM_FILE, IMAGE, VmConfig, VmError, run_qemu_img
from .disk import MAX_CARD_BYTES, human_size, parse_size

DEFAULT_DISK_BYTES = 32 << 30
MEMORY_CHOICES_GB = (2, 4)
#: The card: the guest flushes through, and what it zeroes takes no space
#: (the first boot of Raspberry Pi OS writes gigabytes of zeros).
DRIVE_OPTIONS = "cache=writeback,detect-zeroes=unmap,discard=unmap"
#: Emulating every instruction, a first boot can outlast systemd's 90 s for a
#: device or a service and end in emergency mode (seen with the official image).
TCG_CMDLINE = ("systemd.default_device_timeout_sec=600 "
               "systemd.default_timeout_start_sec=600")
STOP_TIMEOUT_S = 300.0
PROMPT_TIMEOUT_S = 30.0
#: How long a shell may take to echo a key, to tell it from a password prompt.
ECHO_WAIT_S = 5.0
POLL_S = 0.5
CPUS = 4  # the board has four, and QEMU does not build it with fewer
ANSI = re.compile(rb"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07\x1b]*(\x07|\x1b\\)|\r")
#: A shell waiting for input ends its prompt with "$ " or "# ".
SHELL_PROMPT = re.compile(rb"[$#] $")
LOGIN_PROMPT = re.compile(rb"(login: |Password: )$")
SUDO_PROMPT = re.compile(rb"\[sudo\] password for ([^:\n]+): ")
#: The prompt with nothing printed after it.
SUDO_WAITING = re.compile(SUDO_PROMPT.pattern + rb"\Z")
SUDO_REFUSED = re.compile(rb"Sorry, try again|incorrect password|not in the sudoers")


def host_memory_bytes():
    if sys.platform.startswith("win"):
        class Status(ctypes.Structure):
            _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [
                (name, ctypes.c_ulonglong) for name in
                ("total", "free", "page", "page_free", "virtual", "virtual_free", "more")]

        status = Status(length=ctypes.sizeof(Status))
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
        return status.total
    return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")


def default_memory_gb(host_bytes=None):
    """A quarter of the host's memory, in a size the board exists in, at most 4."""
    host_bytes = host_bytes or host_memory_bytes()
    small, large = MEMORY_CHOICES_GB
    # A "16 GB" machine reports a little less.
    return large if round(host_bytes / (1 << 30) / 4) >= large else small


def choose_accel(wanted):
    """``(accelerator, notice)`` for a start; ``notice`` explains a slow one."""
    if wanted != AUTO_ACCEL:
        return wanted, ""
    reason = accel.kvm_unavailable_reason()
    if not reason:
        return accel.KVM, ""
    return accel.TCG, accel.kvm_permission_hint() or \
        f"using software emulation, which is much slower than KVM ({reason})"


def disk_size(wanted, image_bytes):
    """The card size in bytes: a power of two (QEMU's rule) that holds the image."""
    requested = parse_size(wanted) if wanted else DEFAULT_DISK_BYTES
    if wanted and requested < image_bytes:
        raise VmError(f"--size {wanted} is smaller than the image "
                      f"({human_size(image_bytes)})")
    size = 1 << (max(requested, image_bytes) - 1).bit_length()
    if size > MAX_CARD_BYTES:
        raise VmError(f"the disk can be at most {human_size(MAX_CARD_BYTES)}")
    return size


def preflight(store, name, source, size=None):
    """Everything about ``create`` that can be refused before the import."""
    VmConfig(name=name).validate()
    store.refuse_taken(name)
    if size:
        parse_size(size)
    unpacked = images.check_space(source, store.base_dir)
    if size and unpacked:
        disk_size(size, unpacked)


def create_image_vm(store, name, source, settings_for, size=None, say=print, **options):
    """Create the VM ``name`` from the image file ``source``.

    ``settings_for(info)`` returns the :class:`guestsetup.Settings` to apply,
    given what the image supports. ``options`` are :class:`VmConfig` fields.
    Nothing of the VM is left behind if any step fails or is interrupted.
    """
    config = VmConfig(name=name, guest=IMAGE, base="pending", first_boot=True,
                      **{"memory_gb": default_memory_gb(), "accel": AUTO_ACCEL, **options})
    config.validate()
    if size:
        parse_size(size)
    vm_dir, done = store.claim(name), False  # before the long import
    try:
        base = images.import_image(source, store.base_dir,
                                   say=None if say is print else say)
        info = guestsetup.detect(base)
        say(f"the image is {info.distribution}")
        settings = settings_for(info)
        files = guestsetup.settings_files(info, settings)
        card = disk_size(size, base.stat().st_size)
        config.base = base.name
        _make_vm(store, config, base, card, files, settings.user)
        done = True
    finally:
        if done:
            (vm_dir / CLAIM_FILE).unlink()
        else:
            shutil.rmtree(vm_dir, ignore_errors=True)  # ours: nobody else made it
    say(f"disk: {human_size(card)}; it takes space only as the VM writes "
        f"({human_size(shutil.disk_usage(store.root).free)} free now)")
    return config, info


def _make_vm(store, config, base, card, files, user):
    disk = store.new_image_disk(config.name)
    run_qemu_img(["create", "-q", "-f", "qcow2", "-b", str(base.resolve()), "-F", "raw",
                  str(disk), str(card)])
    guestsetup.write_files(disk, base.resolve(), files)
    if any(b"$6$" in data for data in files.values()):
        (disk.parent / guestsetup.HASH_MARKER).write_text(f"{user}\n")
    store.save(config)  # last: only a complete VM is listed


def guest_options(accelerator, tuning=True, cpus=None, now=None):
    """What is added to the guest's kernel command line for this run.

    ``systemd.clock_usec`` sets the guest's clock early in the boot: the emulated
    Pi 5 has no real-time clock. Guests without systemd ignore it.
    """
    now = time.time() if now is None else now
    options = [f"systemd.clock_usec={int(now * 1_000_000)}"]
    if accelerator != accel.KVM and tuning:
        options.append(TCG_CMDLINE)
    if cpus and cpus < CPUS:
        options.append(f"maxcpus={cpus}")
    return " ".join(options)


def qemu_command(qemu, config, disk, boot_files, cmdline, accelerator, channels):
    """QEMU for one boot of an image VM. ``boot_files`` is ``BootPlan.write``'s."""
    if accelerator == accel.KVM:
        how = ["-accel", "kvm", "-cpu", "host"]
    else:
        how = ["-accel", "tcg,thread=multi"]
    command = [str(qemu), "-M", f"{config.machine_type},lobster-compat=off",
               "-m", f"{config.memory_gb}G", *how,
               "-kernel", str(boot_files["kernel"]), "-dtb", str(boot_files["dtb"])]
    if "initramfs" in boot_files:
        command += ["-initrd", str(boot_files["initramfs"])]
    drive = f"if=sd,format=qcow2,file={str(disk).replace(',', ',,')},{DRIVE_OPTIONS}"
    # -no-reboot: a reboot ends QEMU, and the firmware runs again. -S: the guest
    # waits until the supervisor listens on QMP, so that reboot is not missed.
    command += ["-append", cmdline, "-drive", drive, *channels,
                "-display", "none", "-audio", "none", "-no-reboot", "-S"]
    return command + list(config.extra_args)


def _screen(machine, since=0):
    return ANSI.sub(b"", machine.serial_bytes()[since:][-4096:])


def _wait_for(machine, since, patterns, timeout):
    """The first of ``patterns`` seen in the output after ``since``, or None."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and machine.is_running():
        text = _screen(machine, since)
        for pattern in patterns:
            if pattern.search(text):
                return pattern
        time.sleep(POLL_S)
    return None


def _sudo_still_waits(machine, since):
    """Whether what is typed now goes to ``sudo``'s prompt, which echoes nothing.

    ``sudo`` gives up after a while, and then a shell would take the password
    as a command and show it. So: its prompt must still be the last thing
    printed, and a space typed now must not appear.
    """
    if not SUDO_WAITING.search(_screen(machine, since)):
        return False
    printed = len(machine.serial_bytes())
    machine.type_serial(" ")
    time.sleep(ECHO_WAIT_S)
    silent = len(machine.serial_bytes()) == printed
    machine.type_serial("\x15")  # remove the space again
    return silent


def clean_stop(machine, say=print, timeout=STOP_TIMEOUT_S, password_for=None):
    """Shut the guest down through its console, if somebody is logged in there.

    The emulated board has no power button, so nothing else can ask the guest.
    ``password_for(user)`` is called if ``sudo`` in the guest wants a password
    and returns it (or ``""``). Raises :class:`VmError`, and leaves the VM
    running, when the guest cannot be shut down.
    """
    name = machine.name
    hint = (f"Log in with `lobstervm console {name}` and run `sudo poweroff`, or "
            f"`lobstervm stop {name} --force` (like pulling the plug).")
    since = len(machine.serial_bytes())
    machine.type_serial("\x15\r")  # clear the line and ask for a fresh prompt
    seen = _wait_for(machine, since, (SHELL_PROMPT, LOGIN_PROMPT), PROMPT_TIMEOUT_S)
    if seen is not SHELL_PROMPT:
        why = "nobody is logged in on the serial console" if seen else \
            "the serial console does not answer (is `lobstervm console` still open?)"
        raise VmError(f"{name} is still running: {why}. {hint}")
    since = len(machine.serial_bytes())
    say("asking the guest to power off; this can take a few minutes")
    machine.type_serial("sudo poweroff\r")
    _power_off(machine, since, timeout, password_for, hint)


def _power_off(machine, since, timeout, password_for, hint):
    name, answered = machine.name, False
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not machine.is_running():
            return
        text = _screen(machine, since)
        asked = SUDO_PROMPT.search(text)
        if SUDO_REFUSED.search(text):
            machine.type_serial("\x03")
            raise VmError(f"{name} is still running: `sudo` in the guest refused. {hint}")
        if asked and not answered:
            user = asked.group(1).decode("utf-8", "replace")
            password = password_for(user) if password_for else ""
            if not password:
                machine.type_serial("\x03")
                raise VmError(f"{name} is still running: `sudo` in the guest asks for a "
                              f"password. {hint}")
            if not _sudo_still_waits(machine, since):
                raise VmError(f"{name} is still running: `sudo` in the guest no longer "
                              "waits for the password, so the password was not typed. "
                              f"Shut down inside the guest: `lobstervm console {name}`, "
                              "then `sudo poweroff`.")
            answered = True
            machine.type_serial(password + "\r")  # sudo does not echo it
            deadline = time.monotonic() + timeout
        time.sleep(POLL_S)
    raise VmError(f"{name} did not power off within {timeout:.0f} s. {hint}")
