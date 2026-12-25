"""What the manager needs from QEMU, and whether a binary has it.

One list, checked by asking the binary (``-M <machine>,help``), so that a
release that bundles an older QEMU fails with a clear message instead of an
error at the first start.
"""
import subprocess

from .config import MACHINE_BY_MEMORY_GB, VmError

HELP_TIMEOUT_S = 30.0
#: Machine option -> which VMs need it: LobsterOS disks, images, or both.
LOBSTER, IMAGE = "lobsteros", "image"
REQUIRED_OPTIONS = {
    "graphics": (LOBSTER,),
    "lobster-compat": (IMAGE,),
}
REQUIRED_MACHINES = (MACHINE_BY_MEMORY_GB[2], MACHINE_BY_MEMORY_GB[4])


def _ask(qemu, *args):
    try:
        result = subprocess.run([str(qemu), *args], capture_output=True, text=True,
                                timeout=HELP_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise VmError(f"cannot run {qemu}: {error}") from error
    return result.stdout + result.stderr


def _first_words(text):
    return {line.split()[0].split("=")[0] for line in text.splitlines() if line.split()}


def missing_features(qemu, kinds=(LOBSTER, IMAGE)):
    """Names of the machines and options ``qemu`` lacks for VMs of ``kinds``."""
    machines = _first_words(_ask(qemu, "-M", "help"))
    missing = [f"machine {name}" for name in REQUIRED_MACHINES if name not in machines]
    if missing:
        return missing
    options = _first_words(_ask(qemu, "-M", f"{REQUIRED_MACHINES[-1]},help"))
    return [f"machine option {name}" for name, needed_by in REQUIRED_OPTIONS.items()
            if name not in options and set(needed_by) & set(kinds)]


def require_features(qemu, kinds=(LOBSTER, IMAGE)):
    """Raise :class:`VmError` unless ``qemu`` can run VMs of ``kinds``."""
    missing = missing_features(qemu, kinds)
    if missing:
        raise VmError(
            f"this QEMU is too old or not the LobsterOS fork: {qemu} lacks "
            f"{', '.join(missing)}. Reinstall LobsterVM, or point LOBSTER_QEMU at a "
            "current build of jlaportebot/lobster-qemu.")
