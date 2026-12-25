"""First-run setup for the GUI: component check and the default VM."""
from . import features, paths
from .config import VmConfig, VmError, VmStore

DEFAULT_VM_NAME = "LobsterOS"
DEFAULT_VM_MEMORY_GB = 4
DEFAULT_VM_RESOLUTION = "1280x720"
DEFAULT_VM_DISPLAY = "auto"


def missing_components_message():
    """A dialog-ready explanation of what is missing, or ``""`` when complete."""
    problems = paths.missing_components() or _old_qemu()
    if not problems:
        return ""
    return "LobsterVM cannot start because components are missing:\n\n" + "\n\n".join(problems)


def _old_qemu():
    try:
        features.require_features(paths.qemu_binary())
    except VmError as error:
        return [str(error)]
    return []


def ensure_default_vm(store=None):
    """Create the default VM when the store has none; return its name or None."""
    store = store or VmStore()
    if store.list_names():
        return None
    store.create(VmConfig(name=DEFAULT_VM_NAME, memory_gb=DEFAULT_VM_MEMORY_GB,
                          resolution=DEFAULT_VM_RESOLUTION, display=DEFAULT_VM_DISPLAY))
    return DEFAULT_VM_NAME
