"""The boot files of the last boot of an image VM that worked.

"Worked" means the guest reached a login prompt or powered itself off. The set
is kept in ``<VM>/last-good`` so that ``start --last-good`` can boot it when the
guest has damaged its boot partition.
"""
import os
import shutil

DIRECTORY = "last-good"
CMDLINE = "cmdline.txt"
NAMES = ("kernel", "dtb", "initramfs")


def save(vm_dir, boot_files, cmdline):
    """Replace the saved set with ``boot_files`` (``BootPlan.write``'s) and ``cmdline``."""
    target = vm_dir / DIRECTORY
    fresh, old = vm_dir / f"{DIRECTORY}.new", vm_dir / f"{DIRECTORY}.old"
    for stale in (fresh, old):
        shutil.rmtree(stale, ignore_errors=True)
    fresh.mkdir()
    for name, path in boot_files.items():
        shutil.copyfile(path, fresh / name)
    (fresh / CMDLINE).write_text(cmdline, encoding="utf-8")
    if target.exists():
        os.replace(target, old)
    os.replace(fresh, target)
    shutil.rmtree(old, ignore_errors=True)


def load(vm_dir):
    """``(boot files, command line)`` of the saved set, or ``None``."""
    saved = vm_dir / DIRECTORY
    if not (saved / "kernel").is_file() or not (saved / CMDLINE).is_file():
        return None
    files = {name: saved / name for name in NAMES if (saved / name).is_file()}
    return files, (saved / CMDLINE).read_text(encoding="utf-8")
