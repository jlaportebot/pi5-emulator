"""The Raspberry Pi 5 boot firmware as a library (ADR 0004, decision 3)."""
from .boot import BootPlan, plan_boot
from .errors import FirmwareError

__all__ = ["BootPlan", "FirmwareError", "plan_boot"]
