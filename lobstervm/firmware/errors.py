"""The one error type of the firmware library."""
from ..config import VmError


class FirmwareError(VmError):
    """The image cannot be booted the way the firmware would; says why."""
