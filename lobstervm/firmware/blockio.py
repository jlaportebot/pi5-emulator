"""Read-only random access to raw and qcow2 disk images.

qcow2 is parsed here rather than through ``qemu-img map``: the map has no file
offset for compressed clusters, and reading needs no helper process.

Layout: https://www.qemu.org/docs/master/interop/qcow2.html
An image never chooses a host file: a backing name is followed only when it is
the file the caller passed as ``base``. Not supported (refused with a message): encryption, external data files,
extended L2 entries and compression other than zlib.
"""
import os
import stat
import struct
import sys
import zlib
from array import array
from functools import lru_cache
from pathlib import Path

from .errors import FirmwareError

QCOW2_MAGIC = b"QFI\xfb"
HEADER = struct.Struct(">4sIQIIQIIQQIIQ")
V3_FIELDS = struct.Struct(">QQQII")
V3_OFFSET = 72
BACKING_FORMAT_EXTENSION = 0xE2792ACA
CLUSTER_BITS_RANGE = (9, 21)
MAX_L1_BYTES = 32 << 20
MAX_BACKING_NAME = 1023
MAX_VIRTUAL_SIZE = 1 << 46
L2_CACHE_TABLES = 64
L2_CACHE_BYTES = 8 << 20
#: A FAT reader asks for one compressed cluster many times in a row.
INFLATED_CACHE_CLUSTERS = 4
OFFSET_MASK = 0x00FFFFFFFFFFFE00
COMPRESSED_FLAG = 1 << 62
ZERO_FLAG = 1
SECTOR = 512
#: Incompatible features a reader may ignore: the dirty bit only concerns
#: refcounts, which reading never uses.
IGNORABLE_FEATURES = 0x1


FLATTEN_HINT = "flatten it first: qemu-img convert -O raw IMAGE flat.img"


class RawDisk:
    """A raw image file or block device."""

    def __init__(self, path, block_device=True):
        self.path = Path(path)
        self._file = open_file(self.path, block_device=block_device)
        self.size = self._file.seek(0, os.SEEK_END)

    def read(self, offset, length):
        _check_range(self, offset, length)
        self._file.seek(offset)
        data = self._file.read(length)
        if len(data) != length:
            raise FirmwareError(f"{self.path} is truncated at byte {offset + len(data)}")
        return data

    def close(self):
        self._file.close()


class Qcow2Disk:
    """A qcow2 image and, if the caller named it, the base image behind it."""

    def __init__(self, path, base=None, is_base=False):
        self.path = Path(path)
        self.backing = None
        self._file = open_file(self.path, block_device=not is_base)
        self._file_size = self._file.seek(0, os.SEEK_END)
        try:
            self._read_header()
            self._open_backing(base, is_base)
        except BaseException:
            self.close()
            raise
        tables = min(L2_CACHE_TABLES, max(2, L2_CACHE_BYTES // self.cluster_size))
        self._l2 = lru_cache(maxsize=tables)(self._load_l2)
        self._inflated = lru_cache(maxsize=INFLATED_CACHE_CLUSTERS)(self._inflate)

    def _raw(self, offset, length):
        data = b""
        if offset + length <= self._file_size:
            self._file.seek(offset)
            data = self._file.read(length)
        if len(data) != length:
            raise FirmwareError(f"{self.path} is truncated (needed {length} bytes "
                                f"at {offset})")
        return data

    def _read_header(self):
        fields = HEADER.unpack(self._raw(0, HEADER.size))
        (_, version, backing_offset, backing_size, self.cluster_bits, self.size,
         encrypted, l1_size, l1_offset) = fields[:9]
        low, high = CLUSTER_BITS_RANGE
        if version not in (2, 3) or not low <= self.cluster_bits <= high:
            raise FirmwareError(f"{self.path}: unsupported qcow2 header")
        if encrypted:
            raise FirmwareError(f"{self.path} is encrypted; convert it to plain qcow2")
        if version == 3:
            self._check_features()
        self.cluster_size = 1 << self.cluster_bits
        self.l2_entries = self.cluster_size // 8
        self._backing_name = self._read_name(backing_offset, backing_size)
        self._l1 = self._read_l1(l1_offset, l1_size)

    def _check_features(self):
        incompatible = V3_FIELDS.unpack(self._raw(V3_OFFSET, V3_FIELDS.size))[0]
        if incompatible & ~IGNORABLE_FEATURES:
            raise FirmwareError(f"{self.path} uses qcow2 features that are not supported "
                                f"(bits 0x{incompatible:x}: corrupt image, external data "
                                "file, extended L2 or zstd); convert it with qemu-img")

    def _read_name(self, offset, size):
        if not offset:
            return ""
        if size > MAX_BACKING_NAME:
            raise FirmwareError(f"{self.path}: backing file name is too long")
        try:
            name = self._raw(offset, size).decode("utf-8")
        except UnicodeDecodeError:
            name = "\0"
        if "\0" in name:
            raise FirmwareError(f"{self.path}: damaged backing file name")
        return name

    def _read_l1(self, offset, entries):
        covered = self.cluster_size * self.l2_entries
        needed = (self.size + covered - 1) // covered
        if self.size > MAX_VIRTUAL_SIZE or needed * 8 > MAX_L1_BYTES or entries < needed:
            raise FirmwareError(f"{self.path}: implausible size or L1 table")
        return self._table(offset, needed)

    def _backing_format(self):
        """The declared format of the backing file, from the header extensions."""
        version = HEADER.unpack(self._raw(0, HEADER.size))[1]
        offset = struct.unpack(">I", self._raw(100, 4))[0] if version == 3 else V3_OFFSET
        while offset + 8 <= self.cluster_size:
            kind, length = struct.unpack(">II", self._raw(offset, 8))
            if kind == 0 or length > self.cluster_size:
                break
            if kind == BACKING_FORMAT_EXTENSION:
                return self._raw(offset + 8, length).decode("ascii", "replace")
            offset += 8 + (length + 7) // 8 * 8
        return ""

    def _open_backing(self, base, is_base):
        if not self._backing_name:
            return
        if is_base:
            raise FirmwareError(f"{self.path}: a base image must not have a backing "
                                f"file; {FLATTEN_HINT}")
        if base is None:
            raise FirmwareError(f"{self.path} has a backing file, which an image may "
                                f"not choose; {FLATTEN_HINT}")
        self._check_is_base(self.path.parent / self._backing_name, base)
        fmt = self._backing_format()
        if fmt not in ("raw", "qcow2"):
            raise FirmwareError(f"{self.path}: backing file format is not declared "
                                "(rebase it with qemu-img rebase -F)")
        # The caller's path is opened, never the one from the header.
        self.backing = Qcow2Disk(base, is_base=True) if fmt == "qcow2" \
            else RawDisk(base, block_device=False)

    def _check_is_base(self, named, base):
        # Looking at a network name (\\\\server\\share) already contacts it.
        if self._backing_name.replace("\\", "/").startswith("//"):
            raise FirmwareError(f"{self.path}: its backing file is a network path, "
                                "which an image may not name")
        try:
            same = os.path.samefile(named, base)
        except (OSError, ValueError):
            same = False
        if not same:
            raise FirmwareError(f"{self.path}: its backing file {named} is not the "
                                f"expected base {base}")

    def _table(self, offset, entries):
        """Big-endian 64-bit entries, eight bytes of memory each."""
        table = array("Q", self._raw(offset, entries * 8))
        if sys.byteorder == "little":
            table.byteswap()
        return table

    def _load_l2(self, offset):
        return self._table(offset, self.l2_entries)

    def _entry(self, cluster):
        l1 = self._l1[cluster // self.l2_entries] & OFFSET_MASK
        if not l1:
            return 0
        return self._l2(l1)[cluster % self.l2_entries]

    def _cluster(self, cluster, skip, length):
        entry = self._entry(cluster)
        if entry & COMPRESSED_FLAG:
            return self._inflated(entry)[skip:skip + length]
        if entry & ZERO_FLAG:
            return bytes(length)
        host = entry & OFFSET_MASK
        if host:
            return self._raw(host + skip, length)
        return self._from_backing(cluster * self.cluster_size + skip, length)

    def _from_backing(self, offset, length):
        available = 0 if self.backing is None else max(0, self.backing.size - offset)
        data = self.backing.read(offset, min(length, available)) if available else b""
        return data + bytes(length - len(data))

    def _inflate(self, entry):
        shift = 62 - (self.cluster_bits - 8)
        offset = entry & ((1 << shift) - 1)
        sectors = ((entry >> shift) & ((1 << (self.cluster_bits - 8)) - 1)) + 1
        if offset >= self._file_size:
            raise FirmwareError(f"{self.path}: compressed cluster outside the file")
        self._file.seek(offset)
        packed = self._file.read(sectors * SECTOR - offset % SECTOR)
        try:
            data = zlib.decompressobj(-12).decompress(packed, self.cluster_size)
        except zlib.error as error:
            raise FirmwareError(f"{self.path}: bad compressed cluster ({error})") from error
        if len(data) != self.cluster_size:
            raise FirmwareError(f"{self.path}: truncated compressed cluster")
        return data

    def read(self, offset, length):
        _check_range(self, offset, length)
        parts = []
        while length:
            cluster, skip = divmod(offset, self.cluster_size)
            step = min(length, self.cluster_size - skip)
            parts.append(self._cluster(cluster, skip, step))
            offset, length = offset + step, length - step
        return b"".join(parts)

    def close(self):
        self._file.close()
        if self.backing is not None:
            self.backing.close()


def open_file(path, mode="rb", block_device=False):
    """Open a regular file (or, if asked, a block device) and nothing else.

    A FIFO cannot block the open, and the check is made on the open descriptor.
    """
    def opener(name, flags):
        return os.open(name, flags | getattr(os, "O_NONBLOCK", 0))

    try:
        handle = open(path, mode, opener=opener)
    except (OSError, ValueError) as error:
        raise FirmwareError(f"cannot open disk image {path}: {error}") from error
    kind = os.fstat(handle.fileno()).st_mode
    if not (stat.S_ISREG(kind) or (block_device and stat.S_ISBLK(kind))):
        handle.close()
        raise FirmwareError(f"{path} is not a regular file")
    return handle


def _check_range(disk, offset, length):
    if offset < 0 or length < 0 or offset + length > disk.size:
        raise FirmwareError(f"read past the end of {disk.path} "
                            f"(offset {offset}, length {length}, size {disk.size})")


def is_qcow2(path):
    with open_file(path, block_device=True) as handle:
        return handle.read(len(QCOW2_MAGIC)) == QCOW2_MAGIC


def open_disk(path, fmt=None, base=None):
    """Open ``path`` as ``fmt`` (``raw``/``qcow2``; ``None`` looks at the magic).

    ``base`` is the only file a qcow2 image at ``path`` may name as its backing
    file; it must be raw or a qcow2 image without one. Pass the format for
    images of unknown origin.
    """
    if fmt not in (None, "raw", "qcow2"):
        raise FirmwareError(f"unknown disk format {fmt!r}")
    if fmt == "qcow2" or (fmt is None and is_qcow2(path)):
        return Qcow2Disk(path, base)
    return RawDisk(path)
