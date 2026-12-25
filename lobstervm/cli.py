"""Command-line front end: ``lobstervm <command>`` (think VBoxManage)."""
import argparse
import getpass
import signal
import sys
import time
from dataclasses import fields

from . import accel, disk, features, firstrun, guestsetup, imagevm, paths, snapshots, supervise
from .config import (AUTO_ACCEL, MACHINE_BY_MEMORY_GB, DISPLAY_BACKENDS, VmConfig, VmError,
                     VmStore)
from .console import Notices, run_console
from .machine import Machine

DEFAULT_VM = "lobsteros"
TAIL_DEFAULT_LINES = 40
IMAGE_BOOT_TIMEOUT_S = 1800.0


def _add_config_options(parser):
    parser.add_argument("--memory", type=int, dest="memory_gb",
                        choices=sorted(MACHINE_BY_MEMORY_GB), help="RAM in GB")
    parser.add_argument("--resolution", help="e.g. 1920x1080")
    parser.add_argument("--display", choices=DISPLAY_BACKENDS)
    parser.add_argument("--audio", choices=("on", "off"))
    parser.add_argument("--accel", choices=(*accel.ACCELERATORS, AUTO_ACCEL),
                        help="tcg (software) or kvm (aarch64 Linux host with /dev/kvm); "
                             "image VMs default to auto")
    parser.add_argument("--share", dest="shared_folder",
                        help="host directory exposed to the guest as /share")
    parser.add_argument("--host-compile", dest="host_compile_libc",
                        metavar="LIBC_DIR",
                        help="let the guest's cc use the host compiler with this "
                             "libc dir ('' = off); the guest can then read host files")
    parser.add_argument("--kernel", help="kernel8.img to boot (default: bundled)")
    parser.add_argument("--description")


def _apply_config_options(config, args):
    for field in ("memory_gb", "resolution", "display", "shared_folder",
                  "host_compile_libc", "kernel", "description", "accel"):
        value = getattr(args, field, None)
        if value is not None:
            setattr(config, field, value)
    if getattr(args, "audio", None) is not None:
        config.audio = args.audio == "on"


#: Options of ``create`` and ``modify`` that only LobsterOS VMs have.
LOBSTER_OPTIONS = {"resolution": "--resolution", "display": "--display", "audio": "--audio",
                   "shared_folder": "--share", "host_compile_libc": "--host-compile",
                   "kernel": "--kernel"}
#: Options of ``create`` that need ``--image``.
IMAGE_OPTIONS = {"size": "--size", "user": "--user", "ssh": "--ssh",
                 "hostname": "--hostname", "no_setup": "--no-setup"}


def _reject_options(args, options, reason):
    given = [flag for field, flag in options.items()
             if getattr(args, field, None) not in (None, False)]
    if given:
        raise VmError(f"{', '.join(given)}: {reason}")


def _ask_password(user):
    if not sys.stdin.isatty():
        password = sys.stdin.readline().rstrip("\r\n")
        if not password:
            raise VmError(f"no password for {user}: type it as the first line of "
                          "standard input, run create in a terminal, or add --no-setup "
                          "if the image has an account of its own")
        return password
    for _ in range(3):
        password = getpass.getpass(f"Password for {user} in the VM: ")
        if password and password == getpass.getpass("The same password again: "):
            return password
        print("The passwords were empty or differed; try again.")
    raise VmError("no password set")


def _default_user():
    try:
        name = getpass.getuser().lower()
        guestsetup.validate_user(name)
    except (VmError, OSError, KeyError):
        return "pi"
    return name


def _ask_account(args):
    """The settings the user wants, asked for and checked before the long import."""
    if args.no_setup:
        return guestsetup.Settings()
    if args.hostname:
        guestsetup.Settings(hostname=args.hostname).validate()
    user = args.user
    if not user:
        user = _default_user()
        if sys.stdin.isatty():
            print("The VM gets an account for you to log in with. If the image has one "
                  "of its own (Kali does), you can stop here with Ctrl+C and add "
                  "--no-setup.")
            user = input(f"User name [{user}]: ").strip() or user
    guestsetup.validate_user(user)
    settings = guestsetup.Settings(user, _ask_password(user), args.hostname or "", args.ssh)
    settings.validate()
    return settings


def _fitting_settings(wanted):
    """What ``create_image_vm`` calls once it knows what the image is."""
    def settings(info):
        used, told = guestsetup.usable(info, wanted)
        for line in told:
            print(f"Note: {line}.")
        own = guestsetup.own_account(info)
        if used.user and own is not False:
            what = "this image has an account of its own; yours is added next to it" \
                if own else "this image may have an account of its own (we cannot tell)"
            print(f"Note: {what}. To change nothing and use the image's (Kali: kali / "
                  "kali), delete this VM and create it with --no-setup.")
        elif info.method == guestsetup.NONE:
            print("Note: we cannot tell whether this image has an account of its own; "
                  "--no-setup creates the VM without asking for one.")
        return used

    return settings


NO_NETWORK = "Note: the emulated Pi 5 has no network adapter yet; the VM will be offline."
NO_SSH = ("--ssh: the emulated Pi 5 has no network adapter yet, so nothing could reach "
          "the SSH server. Create the VM without it and use `lobstervm console`.")


def _create_from_image(store, args):
    _reject_options(args, LOBSTER_OPTIONS, "only for LobsterOS VMs, not with --image")
    if args.name == DEFAULT_VM:
        raise VmError("give the VM a name: lobstervm create NAME --image FILE")
    if args.no_setup:
        _reject_options(args, {"user": "--user", "ssh": "--ssh", "hostname": "--hostname"},
                        "not with --no-setup")
    if args.ssh:
        raise VmError(NO_SSH)
    options = {key: value for key, value in (("memory_gb", args.memory_gb),
               ("accel", args.accel), ("description", args.description)) if value}
    # A closed terminal or a `kill` cancels like Ctrl+C: nothing is kept.
    previous = {number: signal.signal(number, signal.default_int_handler) for number in
                (getattr(signal, name, None) for name in ("SIGTERM", "SIGHUP")) if number}
    try:
        imagevm.preflight(store, args.name, args.image, args.size)
        print(NO_NETWORK, flush=True)
        wanted = _ask_account(args)
        config, info = imagevm.create_image_vm(
            store, args.name, args.image, _fitting_settings(wanted), size=args.size,
            **options)
    except (KeyboardInterrupt, EOFError):
        raise VmError("cancelled; nothing of the VM was kept") from None
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
    print(f"Created VM {config.name}: {config.memory_gb} GB of memory, 4 processors.")
    _print_kvm_hint(config)
    if info.method == guestsetup.NONE or args.no_setup:
        print("No first-boot settings were written. Log in with the account the image's "
              "maker documents (Kali: kali / kali).")
    print(f"Start it with: lobstervm start {config.name}")
    return 0


def _print_kvm_hint(config):
    hint = accel.kvm_permission_hint()
    if hint and config.accel != accel.TCG:  # asked for software: nothing to fix
        print(f"Note: {hint}")


def cmd_list(store, args):
    names = store.list_names()
    if not names:
        print("No VMs. Create one with: lobstervm create")
        return 0
    for name in names:
        machine = Machine(name, store)
        config = machine.config
        screen = "image" if config.is_image else \
            f"{config.resolution} display={config.display}"
        print(f"{name:<20} {machine.status():<8} {config.memory_gb}GB "
              f"{screen} accel={config.accel}")
        for line in machine.notices()[-1:] if config.is_image else []:
            print(f"  note: {line}")
    return 0


def cmd_create(store, args):
    if args.image:
        return _create_from_image(store, args)
    _reject_options(args, IMAGE_OPTIONS, "only with --image")
    config = VmConfig(name=args.name)
    _apply_config_options(config, args)
    store.create(config)
    print(f"Created VM {args.name} in {store.vm_dir(args.name)}")
    return 0


def cmd_quickstart(store, args):
    """Create the default VM from the bundled base disk unless VMs already exist."""
    problem = firstrun.missing_components_message()
    if problem:
        print(problem, file=sys.stderr)
        return 1
    created = firstrun.ensure_default_vm(store)
    if created:
        print(f"Created VM {created}. Start it with: lobstervm start {created}")
    else:
        print("A VM already exists; nothing to do.")
    return 0


def cmd_modify(store, args):
    config = store.load(args.name)
    if config.is_image:
        _reject_options(args, LOBSTER_OPTIONS, "only LobsterOS VMs have this")
    _apply_config_options(config, args)
    store.save(config)
    print(f"Updated VM {args.name}")
    return 0


def cmd_show(store, args):
    machine = Machine(args.name, store)
    print(f"status       {machine.status()}")
    for field in fields(VmConfig):
        print(f"{field.name:<12} {getattr(machine.config, field.name)}")
    print(f"disk         {store.disk_path(args.name)}")
    print(f"runtime      {machine.runtime_dir}")
    return 0


def cmd_delete(store, args):
    machine = Machine(args.name, store)
    if machine.is_running():
        raise VmError(f"VM {args.name} is running; stop it first")
    base = store.base_dir / machine.config.base if machine.config.is_image else None
    freed = snapshots.used_bytes(store.vm_dir(args.name))
    store.delete(args.name)
    print(f"Deleted VM {args.name}; {disk.human_size(freed)} freed")
    if base and base.is_file() and not any(
            store.load(other).base == base.name for other in store.list_names()):
        print(f"The unpacked image is kept for next time: {base} "
              f"({disk.human_size(base.stat().st_size)}). Delete it if you do not need it.")
    return 0


def cmd_clone(store, args):
    snapshots.clone(store, args.name, args.new_name)
    print(f"Cloned {args.name} to {args.new_name} (without its snapshots).")
    print("The guest keeps its host name, machine id and keys; change them inside it "
          "if both run on one network.")
    return 0


def cmd_start(store, args):
    if not store.exists(args.name) and args.name == DEFAULT_VM:
        store.create(VmConfig(name=DEFAULT_VM))
        print(f"Created default VM {DEFAULT_VM}")
    machine = Machine(args.name, store)
    display = "none" if args.headless else args.display
    if machine.config.is_image:
        return _start_image_vm(store, machine, args)
    if args.cpus or args.no_tuning or args.last_good:
        raise VmError("--cpus, --no-tuning and --last-good are for image VMs only")
    pid = machine.start(display=display, resume=args.resume,
                         accel_override=args.accel)
    print(f"Started {args.name} (pid {pid})")
    if args.wait:
        boot_ms = machine.wait_desktop()
        print(f"Desktop ready (guest boot {boot_ms} ms)")
    return 0


def _start_image_vm(store, machine, args):
    if not machine.is_running():
        for line in machine.notices():
            print(f"Last time: {line}")
    accelerator, notice = imagevm.choose_accel(args.accel or machine.config.accel)
    if notice:
        print(f"Note: {notice}")
    print(f"Reading the boot files of {args.name} and starting it...", flush=True)
    pid = machine.start(accel_override=args.accel, tuning=not args.no_tuning,
                        cpus=args.cpus, last_good=args.last_good)
    print(f"Started {args.name} (pid {pid}).")
    if machine.config.first_boot:
        print("This is its first boot: it can take a few minutes, and the guest reboots "
              "once by itself.\nThe login prompt can show before your account exists: if the "
              "login is refused, wait a minute and try again.")
        machine.config.first_boot = False
        store.save(machine.config)
    if args.wait:
        print("Waiting for the login prompt...", flush=True)
        _wait_for_login(machine)
        print("The guest is at its login prompt.")
    elif accelerator != accel.KVM:
        print("If this computer is so slow that the guest's startup times out, it is "
              f"started again (twice at most); `lobstervm status {args.name}` tells.")
    print(f"Console: lobstervm console {args.name}    Stop: lobstervm stop {args.name}")
    return 0


def _wait_for_login(machine):
    """Until the login prompt, telling what happens meanwhile."""
    notices, deadline = Notices(machine), time.monotonic() + IMAGE_BOOT_TIMEOUT_S
    while True:
        running = machine.is_running()
        print(notices.new().decode().replace("\r", "").strip("\n"), end="", flush=True)
        if b"login: " in machine.serial_bytes():
            return
        if not running or time.monotonic() > deadline:
            raise VmError(f"{machine.name} did not reach a login prompt; see "
                          f"`lobstervm status {machine.name}` and `lobstervm serial "
                          f"{machine.name}`")
        time.sleep(1)


def _print_hash_note(store, machine):
    """Say so if the password hash has not left the guest's boot partition."""
    marker = store.vm_dir(machine.name) / guestsetup.HASH_MARKER
    if not marker.is_file():
        return
    if not machine.is_running() and not guestsetup.has_password(
            store.disk_path(machine.name), store.base_image_path(machine.config)):
        marker.unlink()  # the guest removed it itself
        return
    user = marker.read_text().strip() or "your account"
    print(f"Note: the password hash of {user} is still on the guest's boot partition. It "
          f"is removed once you have logged in as {user} on `lobstervm console "
          f"{machine.name}` and the VM has stopped. To remove it yourself, in the guest: "
          "delete the `passwd:` line of user-data, or userconf.txt, in /boot/firmware "
          "(/boot in some images).")


def cmd_status(store, args):
    machine = Machine(args.name, store)
    print(f"{args.name}: {machine.status()}")
    for line in machine.notices():
        print(line)
    if machine.config.is_image:
        _print_kvm_hint(machine.config)
        _print_hash_note(store, machine)
    record = machine.boot_record()
    if args.verbose and record:
        print(f"accelerator: {record['accelerator']}")
        print(f"kernel: {record['kernel']}")
        print(f"added to the guest's command line: {record['added'] or 'nothing'}")
    return 0


def cmd_console(store, args):
    return run_console(Machine(args.name, store))


def _sudo_password(user):
    """The guest's ``sudo`` asked: from the terminal, or one line of input."""
    try:
        if sys.stdin.isatty():
            return getpass.getpass(f"Password of {user} in the VM (for sudo poweroff): ")
        return sys.stdin.readline().rstrip("\r\n")
    except (EOFError, KeyboardInterrupt):
        return ""


def cmd_stop(store, args):
    machine = Machine(args.name, store)
    forced = False
    if args.force:
        machine.poweroff()
    else:
        forced = machine.stop(password_for=_sudo_password)
    note = " (the guest did not shut down; powered off)" if forced else ""
    print(f"Stopped {args.name}{note}")
    return 0


def cmd_simple(action):
    def run(store, args):
        getattr(Machine(args.name, store), action)()
        print(f"{action}: {args.name}")
        return 0
    return run


def cmd_factory_reset(store, args):
    machine = Machine(args.name, store)
    if machine.is_running():
        raise VmError(f"VM {args.name} is running; stop it first")
    store.reset_disk(args.name)
    print(f"Disk of {args.name} reset to the pristine system image")
    return 0


def cmd_snapshot(store, args):
    machine = Machine(args.name, store)
    if args.action == "list":
        for tag in machine.snapshot_list():
            print(tag)
        return 0
    if not args.tag:
        raise VmError(f"snapshot {args.action} needs a tag")
    if args.action == "take":
        machine.snapshot_take(args.tag)
    elif args.action == "restore":
        if machine.snapshot_restore(args.tag):
            print(f"Started {args.name} from the snapshot.")
    else:
        machine.snapshot_delete(args.tag)
    print(f"snapshot {args.action}: {args.tag}")
    return 0


GROW_IN_GUEST = ("The guest uses the new space once its partition grows. If it does not by "
                 "itself at the next boot, run inside it: sudo growpart /dev/mmcblk0 2 && "
                 "sudo resize2fs /dev/mmcblk0p2")


def cmd_disk(store, args):
    if args.disk_action == "info":
        print("\n".join(disk.describe(store, args.name)))
    elif args.disk_action == "export":
        target = disk.export_disk(store, args.name, args.output, args.format, args.force)
        print(f"Exported {args.name} to {target} ({args.format}, standalone)")
    elif args.disk_action == "import":
        disk.import_disk(store, args.name, args.image, args.yes)
        print(f"Imported {args.image} as the disk of {args.name}")
    else:
        size = disk.resize_disk(store, args.name, args.size)
        print(f"Disk of {args.name} is now {disk.human_size(size)}.")
        print(GROW_IN_GUEST)
    return 0


def cmd_screenshot(store, args):
    print(Machine(args.name, store).screenshot(args.path))
    return 0


def cmd_click(store, args):
    machine = Machine(args.name, store)
    if args.double:
        machine.double_click(args.x, args.y)
    else:
        machine.click(args.x, args.y, button=2 if args.right else 1)
    return 0


def cmd_move(store, args):
    Machine(args.name, store).mouse_move(args.x, args.y)
    return 0


def cmd_wheel(store, args):
    Machine(args.name, store).mouse_wheel(args.dy, args.dx)
    return 0


def cmd_drag(store, args):
    Machine(args.name, store).drag(args.x0, args.y0, args.x1, args.y1)
    return 0


def cmd_key(store, args):
    Machine(args.name, store).key(int(args.scancode, 0), " ".join(args.mods))
    return 0


def cmd_type(store, args):
    Machine(args.name, store).type_serial(args.text.replace("\\n", "\n"))
    return 0


def cmd_shell(store, args):
    print(Machine(args.name, store).shell(" ".join(args.command), args.timeout))
    return 0


def cmd_hmp(store, args):
    print(Machine(args.name, store).hmp(" ".join(args.command)), end="")
    return 0


def cmd_serial(store, args):
    machine = Machine(args.name, store)
    text = machine.serial_bytes().decode("utf-8", "replace")
    print("\n".join(text.splitlines()[-args.lines:]))
    offset = len(machine.serial_bytes())
    while args.follow and machine.is_running():
        data = machine.serial_bytes()
        if len(data) > offset:
            sys.stdout.write(data[offset:].decode("utf-8", "replace"))
            sys.stdout.flush()
            offset = len(data)
        time.sleep(0.3)
    return 0


def _check_features():
    """1 and a FAIL line if the QEMU found lacks what the manager needs."""
    try:
        features.require_features(paths.qemu_binary())
    except paths.MissingComponent:
        return 0  # already reported
    except VmError as error:
        print(f"FAIL  {'QEMU features':<12} {error}")
        return 1
    print(f"ok    {'QEMU features':<12} all there")
    return 0


def cmd_doctor(store, args):
    checks = [("QEMU fork", paths.qemu_binary), ("kernel", paths.default_kernel),
              ("device tree", paths.default_dtb), ("base disk", paths.base_disk)]
    failed = 0
    for label, finder in checks:
        try:
            print(f"ok    {label:<12} {finder()}")
        except paths.MissingComponent as error:
            failed += 1
            print(f"FAIL  {label:<12} {error}")
    failed += _check_features()
    print(f"      {'VM store':<12} {store.root}")
    return 1 if failed else 0


def cmd_gui(store, args):
    from .gui import run_manager
    return run_manager(store)


def build_parser():
    parser = argparse.ArgumentParser(
        prog="lobstervm", description="LobsterOS Pi 5 virtual machine manager")
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name, handler, help_text, named=True):
        command = sub.add_parser(name, help=help_text)
        command.set_defaults(handler=handler)
        if named:
            command.add_argument("name", nargs="?", default=DEFAULT_VM,
                                 help=f"VM name (default: {DEFAULT_VM})")
        return command

    add("list", cmd_list, "list VMs and their state", named=False)
    add("doctor", cmd_doctor, "check that QEMU, kernel and disk are found", named=False)
    add("quickstart", cmd_quickstart, "create the default LobsterOS VM on first use",
        named=False)
    add("gui", cmd_gui, "open the graphical VM manager", named=False)
    create = add("create", cmd_create, "create a VM (LobsterOS, or from a Pi 5 image)")
    _add_config_options(create)
    _add_image_options(create)
    _add_config_options(add("modify", cmd_modify, "change a VM's settings"))
    add("show", cmd_show, "show a VM's settings and state")
    add("delete", cmd_delete, "delete a VM and its disk")
    start = add("start", cmd_start, "boot a VM")
    start.add_argument("--headless", action="store_true", help="no window")
    start.add_argument("--display", choices=DISPLAY_BACKENDS)
    start.add_argument("--accel", choices=accel.ACCELERATORS,
                       help="override the VM's accelerator for this run")
    start.add_argument("--resume", metavar="TAG", help="restore a snapshot")
    start.add_argument("--cpus", type=int, choices=range(1, imagevm.CPUS + 1),
                       help="image VMs: let the guest use fewer of the 4 cores")
    start.add_argument("--no-tuning", action="store_true",
                       help="image VMs: do not raise systemd's time limits under "
                            "software emulation")
    start.add_argument("--last-good", action="store_true",
                       help="image VMs: boot, once, the last boot files that worked")
    start.add_argument("--wait", action="store_true",
                       help="wait for the desktop (image VMs: the login prompt)")
    stop = add("stop", cmd_stop, "shut the guest down cleanly")
    stop.add_argument("--force", action="store_true", help="power off immediately")
    status = add("status", cmd_status, "is the VM running, and what happened to it")
    status.add_argument("--verbose", action="store_true",
                        help="also how an image VM was booted")
    add("console", cmd_console, "use the guest's serial console (Ctrl+] leaves)")
    add("reset", cmd_simple("reset"), "hard-reset the VM")
    add("pause", cmd_simple("pause"), "freeze the VM")
    add("resume", cmd_simple("resume"), "unfreeze the VM")
    add("factory-reset", cmd_factory_reset, "discard all guest disk changes")
    _add_disk_commands(add("disk", cmd_disk, "inspect/export/import/resize a VM disk",
                           named=False))
    _add_runtime_commands(add)
    return parser


def _add_image_options(parser):
    group = parser.add_argument_group("a VM from a Raspberry Pi 5 image")
    group.add_argument("--image", help=".img, .img.xz, .img.gz, .img.zst, .zip or .qcow2")
    group.add_argument("--size", help="disk size, e.g. 16G (default 32G; grows with use)")
    group.add_argument("--user", help="account to make at first boot; the password is "
                       "asked for, or read from the first line of standard input")
    group.add_argument("--ssh", action="store_true", help="refused until the machine has a network")
    group.add_argument("--hostname", help="host name of the guest")
    group.add_argument("--no-setup", action="store_true",
                       help="change nothing on the image's disk")


def _add_disk_commands(disk_parser):
    actions = disk_parser.add_subparsers(dest="disk_action", required=True)

    def action(name, help_text):
        parser = actions.add_parser(name, help=help_text, description=help_text)
        parser.add_argument("name", help="VM name")
        return parser

    action("info", "show format, sizes, backing file and snapshots")
    export = action("export", "write a standalone flattened copy (VM must be stopped)")
    export.add_argument("output", help="destination file")
    export.add_argument("--format", choices=disk.EXPORT_FORMATS, default="raw")
    export.add_argument("--force", action="store_true", help="overwrite the output")
    import_ = action("import", "replace the disk with an ext2 image (raw or qcow2); "
                     "existing data and snapshots are lost")
    import_.add_argument("image", help="raw or qcow2 image holding an ext2 volume")
    import_.add_argument("--yes", action="store_true", help="confirm the data loss")
    resize = action("resize", "grow the disk of a VM made from an image (VM stopped)")
    resize.add_argument("size", help="new size, e.g. 32G; rounded up to a power of two")


def _add_runtime_commands(add):
    add("clone", cmd_clone, "copy a stopped VM").add_argument("new_name")
    snapshot = add("snapshot", cmd_snapshot, "take/restore/list/delete snapshots")
    snapshot.add_argument("action", choices=("take", "restore", "list", "delete"))
    snapshot.add_argument("tag", nargs="?")
    add("screenshot", cmd_screenshot, "save the guest screen").add_argument("path")
    click = add("click", cmd_click, "click at guest coordinates")
    click.add_argument("x", type=int)
    click.add_argument("y", type=int)
    click.add_argument("--double", action="store_true")
    click.add_argument("--right", action="store_true")
    move = add("move", cmd_move, "move the guest pointer")
    move.add_argument("x", type=int)
    move.add_argument("y", type=int)
    wheel = add("wheel", cmd_wheel, "scroll the guest mouse wheel (+ up, - down)")
    wheel.add_argument("dy", type=int, help="notches; + up, - down")
    wheel.add_argument("--dx", type=int, default=0,
                       help="horizontal notches; + right, - left")
    drag = add("drag", cmd_drag, "drag from one point to another")
    for coordinate in ("x0", "y0", "x1", "y1"):
        drag.add_argument(coordinate, type=int)
    key = add("key", cmd_key, "press a Set-1 scancode, e.g. 0x1C [ctrl]")
    key.add_argument("scancode")
    key.add_argument("mods", nargs="*")
    add("type", cmd_type, "type text on the serial console").add_argument("text")
    shell = add("shell", cmd_shell, "run a guest shell command, print output")
    shell.add_argument("command", nargs="+")
    shell.add_argument("--timeout", type=float, default=60.0)
    add("hmp", cmd_hmp, "run a raw QEMU monitor command").add_argument(
        "command", nargs="+")
    serial = add("serial", cmd_serial, "show the guest serial log")
    serial.add_argument("-n", "--lines", type=int, default=TAIL_DEFAULT_LINES)
    serial.add_argument("-f", "--follow", action="store_true")


def _make_output_utf8():
    """Guest text holds non-ASCII; never die on a legacy (cp1252) console."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def main(argv=None):
    _make_output_utf8()
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["_supervise"]:  # how the frozen application starts a supervisor
        return supervise.main(argv[1:])
    args = build_parser().parse_args(argv)
    try:
        return args.handler(VmStore(), args)
    except (VmError, paths.MissingComponent) as error:
        print(f"lobstervm: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
