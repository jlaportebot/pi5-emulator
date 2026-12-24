"""``plan_boot``: which kernel, device tree, initramfs and command line a Pi 5
would start from a disk image.

Sources, under
https://github.com/raspberrypi/documentation/blob/master/documentation/asciidoc/computers/
``config_txt/boot.adoc`` (``kernel_2712.img`` then ``kernel8.img``,
``auto_initramfs`` naming, ``os_prefix`` and its ``overlays/README`` test, a
Pi 5 needs ``config.txt``), ``configuration/reference.adoc`` (overlay map),
``configuration/boot-behaviour.adoc`` ("firmware makes changes to the kernel
command line") and ``configuration/interfaces.adoc`` (the primary UART of a Pi 5
is UART10, ``/dev/ttyAMA10``).

The documentation does not list those command line changes. Modelled here, as
inference: the tree's ``/chosen/bootargs`` come first, and ``console=serial0``
is replaced by the UART that the tree's ``console`` alias names. Not modelled:
the firmware's other additions (MAC address, board serial, ``/chosen`` details)
and its automatic overlays (HAT EEPROM, camera, display, the D0 stepping).
``autoboot.txt``, ``boot.img`` and ``tryboot`` are not supported.

What QEMU's ``raspi5b`` machine with ``lobster-compat=off`` changes itself
(``hw/arm/boot.c`` and ``hw/arm/raspi5b.c``), and this module therefore does
not: it replaces the ``/memory`` nodes, sets ``/chosen/bootargs`` from
``-append`` and ``linux,initrd-start``/``-end`` from ``-initrd``, writes
``/psci``, sets each CPU's ``reg`` and, under KVM, ``dma-coherent``. Pass
:attr:`BootPlan.cmdline` with ``-append``: the plan's tree does not contain it.
"""
import io
import posixpath
import re
from dataclasses import dataclass, field
from pathlib import Path

from .blockio import open_disk
from .configtxt import parse_config
from .errors import FirmwareError
from .fdt import MAX_BLOB_BYTES, Tree
from .overlay import apply_overlay, apply_params, remap
from .partitions import boot_partition, boot_volume

DEFAULT_KERNELS = ("kernel_2712.img", "kernel8.img")
DEFAULT_DTB = "bcm2712-rpi-5-b.dtb"
OVERLAY_MAP = "overlay_map.dtb"
MAX_TEXT_BYTES = 64 << 10
MAX_OVERLAYS = 64
MAX_PARAMS = 512
#: The largest overlay shipped is about 54 KiB.
MAX_OVERLAY_BYTES = 256 << 10
MAX_KERNEL_BYTES = 128 << 20
MAX_INITRAMFS_BYTES = 512 << 20
UNSUPPORTED_FILES = ("autoboot.txt", "boot.img")


@dataclass
class BootPlan:
    kernel: bytes
    dtb: bytes
    initramfs: bytes
    cmdline: str
    warnings: list = field(default_factory=list)
    kernel_name: str = ""
    dtb_name: str = ""
    initramfs_names: list = field(default_factory=list)
    #: Overlay files applied, in order.
    overlays: list = field(default_factory=list)
    #: ``config.txt`` settings that do not change what is booted.
    ignored: list = field(default_factory=list)

    def write(self, directory):
        """Write the files QEMU takes; returns ``{"kernel": path, ...}``."""
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        content = {"kernel": self.kernel, "dtb": self.dtb, "initramfs": self.initramfs}
        paths = {}
        for name, data in content.items():
            if data is not None:
                paths[name] = directory / name
                paths[name].write_bytes(data)
        return paths


class _Planner:
    def __init__(self, volume, serial, partition):
        self.volume, self._texts = volume, {}
        if not volume.exists("config.txt"):
            raise FirmwareError("no config.txt on the boot partition, which a Pi 5 "
                                "needs to treat it as bootable")
        self.config = parse_config(self.text, serial=serial, partition=partition)
        self.warnings = list(self.config.warnings)
        self.warnings += [f"{name} is not supported and was ignored"
                          for name in UNSUPPORTED_FILES if volume.exists(name)]
        self.prefix = self._viable_prefix()

    def text(self, name):
        if name not in self._texts:
            self._texts[name] = self.volume.read(name, MAX_TEXT_BYTES).decode(
                "utf-8", "replace") if self.volume.exists(name) else None
        return self._texts[name]

    def path(self, name, prefix=None):
        """``name`` on the partition; a leading ``/`` bypasses ``os_prefix``."""
        prefix = self.prefix if prefix is None else prefix
        return name if name.startswith("/") else prefix + name

    def kernel_name(self, prefix):
        if self.config.kernel:
            return self.config.kernel
        preferred, fallback = DEFAULT_KERNELS
        return preferred if self.volume.exists(prefix + preferred) else fallback

    def dtb_name(self):
        name = self.config.device_tree
        if name == "":
            raise FirmwareError("config.txt sets device_tree= (no device tree); "
                                "a Linux kernel cannot boot here without one")
        return name or DEFAULT_DTB

    def _viable_prefix(self):
        prefix = self.config.os_prefix
        if not prefix:
            return ""
        needed = (self.kernel_name(prefix), self.dtb_name())
        if all(self.volume.exists(self.path(name, prefix)) for name in needed):
            return prefix
        self.warnings.append(f"os_prefix={prefix} ignored: no kernel and device "
                             "tree there")
        return ""

    def _overlay_dir(self):
        folder = self.prefix + self.config.overlay_prefix
        if self.volume.exists(folder + "README"):
            return folder
        return self.config.overlay_prefix

    def _blob(self, path, limit=MAX_OVERLAY_BYTES):
        return Tree.parse(self.volume.read(path, limit))

    def device_tree(self, dtb_name):
        tree = self._blob(self.path(dtb_name), MAX_BLOB_BYTES)
        folder, applied = self._overlay_dir(), []
        overlay_map = self._overlay_map(folder)
        self._check_steps()
        for step in self.config.steps:
            if step.overlay is None:
                apply_params(tree, step.params, self.warnings,
                             ignored=self.config.ignored)
                continue
            tree = self._overlay(tree, step, folder, overlay_map, applied)
        return tree, applied

    def _check_steps(self):
        steps = self.config.steps
        if len(steps) > MAX_OVERLAYS or sum(len(s.params) for s in steps) > MAX_PARAMS:
            raise FirmwareError(f"config.txt has more than {MAX_OVERLAYS} overlays or "
                                f"{MAX_PARAMS} device tree parameters")

    def _overlay_map(self, folder):
        if not self.volume.exists(folder + OVERLAY_MAP):
            return None
        try:
            return self._blob(folder + OVERLAY_MAP)
        except FirmwareError as error:
            self.warnings.append(f"{OVERLAY_MAP}: {error}")
            return None

    def _overlay(self, tree, step, folder, overlay_map, applied):
        """``tree`` with the step's overlay, or unchanged with a warning."""
        try:
            name, extra = remap(overlay_map, step.overlay)
            overlay = self._blob(f"{folder}{name}.dtbo")
            result = apply_overlay(tree, overlay, extra + step.params, self.warnings)
        except FirmwareError as error:
            self.warnings.append(f"overlay {step.overlay} not applied: {error}")
            return tree
        applied.append(name)
        return result

    def initramfs_names(self, kernel_name):
        if self.config.initramfs:
            return [self.path(name) for name in self.config.initramfs]
        folder, base = posixpath.split(self.path(kernel_name))
        if not self.config.auto_initramfs or not base.startswith("kernel"):
            return []
        derived = "initramfs" + posixpath.splitext(base[len("kernel"):])[0]
        return [posixpath.join(folder, derived)]

    def initramfs(self, names):
        found = [name for name in names if self.volume.exists(name)]
        self.warnings += [f"initramfs {name} not found" for name in names
                          if name not in found]
        data = io.BytesIO()
        for name in found:
            self.volume.read_into(name, data, MAX_INITRAMFS_BYTES - data.tell())
        return (data.getvalue() if found else None), found

    def cmdline(self, tree):
        path = self.path(self.config.cmdline)
        text = self.text(path)
        if text is None:
            self.warnings.append(f"{path} not found; the kernel gets no root= setting")
        chosen = tree.find("/chosen")
        parts = [chosen.string("bootargs") if chosen else None,
                 (text or "").split("\n")[0]]
        line = " ".join(part.strip() for part in parts if part and part.strip())
        return _name_serial_console(line, tree, self.warnings)


def _serial_device(tree):
    """The Linux name of the UART behind the tree's ``console`` alias."""
    aliases = tree.find("/aliases")
    path = aliases.string("console") if aliases else None
    node = tree.find(path) if path else None
    if node is None:
        return None
    compatible = node.props.get("compatible", b"").split(b"\0")
    for name in aliases.props:
        number = re.fullmatch("serial([0-9]+)", name)
        if number and aliases.string(name) == path:
            if b"arm,pl011" in compatible or b"arm,pl011-axi" in compatible:
                return f"ttyAMA{number.group(1)}"
    return "ttyS0" if b"brcm,bcm2835-aux-uart" in compatible else None


def _name_serial_console(line, tree, warnings):
    pattern = r"(?<![\w-])console=serial0(?=[, ]|$)"
    if not re.search(pattern, line):
        return line
    device = _serial_device(tree)
    if device is None:
        warnings.append("console=serial0: the device tree names no console UART")
        return line
    return re.sub(pattern, f"console={device}", line)


def _plan(volume, serial, partition):
    planner = _Planner(volume, serial, partition)
    kernel_name = planner.path(planner.kernel_name(planner.prefix))
    if not volume.exists(kernel_name):
        if planner.config.kernel:
            raise FirmwareError(f"config.txt asks for kernel {kernel_name}, which is not "
                                "on the boot partition")
        raise FirmwareError(f"kernel {kernel_name} not found on the boot partition "
                            "(is this a 64-bit Raspberry Pi 5 image?)")
    dtb_name = planner.dtb_name()
    tree, overlays = planner.device_tree(dtb_name)
    initramfs, initramfs_names = planner.initramfs(
        planner.initramfs_names(planner.kernel_name(planner.prefix)))
    return BootPlan(
        kernel=volume.read(kernel_name, MAX_KERNEL_BYTES), dtb=tree.to_bytes(), initramfs=initramfs,
        cmdline=planner.cmdline(tree), warnings=planner.warnings,
        kernel_name=kernel_name, dtb_name=planner.path(dtb_name),
        initramfs_names=initramfs_names, overlays=overlays,
        ignored=planner.config.ignored)


def plan_boot(disk, fmt=None, serial=None, base=None):
    """What a Pi 5 would boot from the image at ``disk``.

    ``fmt`` is ``raw`` or ``qcow2`` (``None`` looks at the file); ``serial`` is
    the board serial for ``[0x...]`` sections of ``config.txt``. ``base`` is the
    base image of a qcow2 overlay; a backing file is refused without it.
    """
    image = open_disk(disk, fmt, base)
    try:
        part = boot_partition(image)
        return _plan(boot_volume(image, part), serial, part.number or 1)
    finally:
        image.close()
