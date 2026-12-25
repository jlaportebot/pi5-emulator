"""Snapshots and clones of a VM's disk.

A stopped VM of either kind uses ``qemu-img``. A running LobsterOS VM saves the
machine's memory too (``savevm``); image VMs must be stopped.
"""
import re
import shutil

from .config import CLAIM_FILE, VmConfig, VmError, run_qemu_img
from .disk import image_info
from .machine import Machine

TAG_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
#: ``savevm`` and ``loadvm`` answer when the job ends; a slow disk takes minutes.
JOB_TIMEOUT_S = 900.0


def entries(store, name):
    """``[(tag, holds_machine_state)]`` of the VM's disk, running or not."""
    path = store.disk_path(name)
    if not path.is_file():
        raise VmError(f"VM {name} has no disk at {path}")
    return [(s["name"], s.get("vm-state-size", 0) > 0)
            for s in image_info(path).get("snapshots", [])]


def tags(store, name):
    return [tag for tag, _ in entries(store, name)]


def _state_of(store, name, tag):
    for found, has_state in entries(store, name):
        if found == tag:
            return has_state
    raise VmError(f"VM {name} has no snapshot {tag!r}")


def _require_stoppable(machine):
    """An image VM's disk may only be touched while it is stopped."""
    running = machine.is_running()
    if running and machine.config.is_image:
        raise VmError(f"VM {machine.name} is running; stop it first")
    return running


def _monitor_job(machine, command, what):
    reply = machine.hmp(command, timeout=JOB_TIMEOUT_S)
    if "rror:" in reply or "Error" in reply:
        raise VmError(f"{what} failed: {reply.strip()}")


def take(store, name, tag):
    if not TAG_PATTERN.match(tag):
        raise VmError(f"invalid snapshot name {tag!r}: letters, digits, '.', '_', '-'")
    machine = Machine(name, store)
    running = _require_stoppable(machine)
    if tag in tags(store, name):
        raise VmError(f"VM {name} already has a snapshot {tag!r}")
    if running:
        _monitor_job(machine, f"savevm {tag}", "snapshot")
    else:
        run_qemu_img(["snapshot", "-c", tag, str(store.disk_path(name))])


def restore(store, name, tag):
    """Go back to ``tag``; returns True if the VM was started to do so.

    A snapshot with memory can only be continued, so a stopped VM is started
    from it: putting back the disk alone would look like a power cut.
    """
    machine = Machine(name, store)
    running = _require_stoppable(machine)
    has_state = _state_of(store, name, tag)
    if running and not has_state:
        raise VmError(f"snapshot {tag!r} was taken while stopped; stop {name} first")
    if running:
        _monitor_job(machine, f"loadvm {tag}", "restore")
    elif has_state:
        machine.start(resume=tag)
        return True
    else:
        run_qemu_img(["snapshot", "-a", tag, str(store.disk_path(name))])
    return False


def delete(store, name, tag):
    machine = Machine(name, store)
    running = _require_stoppable(machine)
    _state_of(store, name, tag)
    if running:
        _monitor_job(machine, f"delvm {tag}", "delete")
    else:
        run_qemu_img(["snapshot", "-d", tag, str(store.disk_path(name))])


def _copy_disk(source, target):
    """A full copy of the current disk; an overlay stays on its base image."""
    backing = image_info(source).get("full-backing-filename")
    base = ["-B", backing, "-F", "raw"] if backing else []
    run_qemu_img(["convert", "-f", "qcow2", "-O", "qcow2", *base, str(source), str(target)])


def clone(store, name, new_name):
    """Make ``new_name`` as a copy of the stopped VM ``name`` (no snapshots)."""
    VmConfig(name=new_name).validate()
    if Machine(name, store).is_running():
        raise VmError(f"VM {name} is running; stop it first")
    config = store.load(name)
    vm_dir, done = store.claim(new_name), False
    try:
        source_dir, disk = store.vm_dir(name), store.disk_path(name)
        shutil.copytree(source_dir, vm_dir, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns(disk.name, CLAIM_FILE, "takeover-*"))
        _copy_disk(disk, store.disk_path(new_name))
        config.name = new_name
        store.save(config)  # last: only a complete VM is listed
        done = True
    finally:
        if done:
            (vm_dir / CLAIM_FILE).unlink()
        else:
            shutil.rmtree(vm_dir, ignore_errors=True)
    return config


def used_bytes(directory):
    """Bytes of disk space the files under ``directory`` take."""
    total = 0
    for path in directory.rglob("*"):
        status = path.lstat()
        blocks = getattr(status, "st_blocks", None)
        total += status.st_size if blocks is None else blocks * 512
    return total
