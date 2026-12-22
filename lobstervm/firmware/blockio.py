"""Read-only random access to raw and qcow2 disk images.

qcow2 is parsed here rather than through ``qemu-img map``: the map has no file
offset for compressed clusters, and reading needs no helper process.

Layout: https://www.qemu.org/docs/master/interop/qcow2.html
Not supported (refused with a message): encryption, external data files,
extended L2 entries and compression other than zlib.
"""
import os
import struct
import zlib
from functools import lru_cache
from pathlib import Path

from .errors import FirmwareError

QCOW2_MAGIC = b"QFI\xfb"
HEADER = struct.Struct(">4sIQIIQIIQQIIQ")
V3_FIELDS = struct.Struct(">QQQII")
V3_OFFSET = 72
BACKING_FORMAT_EXTENSION = 0xE2792ACA
CLUSTER_BITS_RANGE = (9, 21)
MAX_BACKING_DEPTH = 16
MAX_L1_BYTES = 32 << 20
MAX_BACKING_NAME = 1023
MAX_VIRTUAL_SIZE = 1 << 46
L2_CACHE_TABLES = 64
OFFSET_MASK = 0x00FFFFFFFFFFFE00
COMPRESSED_FLAG = 1 << 62
ZERO_FLAG = 1
SECTOR = 512
#: Incompatible features a reader may ignore: the dirty bit only concerns
#: refcounts, which reading never uses.
IGNORABLE_FEATURES = 0x1


class RawDisk:
    """A raw image file or block device."""

    def __init__(self, path):
        self.path = Path(path)
        self._file = _open(self.path)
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
    """A qcow2 image, with the chain of backing images behind it."""

    def __init__(self, path, seen=()):
        self.path = Path(path)
        self.backing = None
        self._file = _open(self.path)
        self._file_size = self._file.seek(0, os.SEEK_END)
        try:
            self._read_header()
            self._open_backing(seen + (self.path.resolve(),))
        except BaseException:
            self.close()
            raise
        self._l2 = lru_cache(maxsize=L2_CACHE_TABLES)(self._load_l2)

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
        return self._raw(offset, size).decode("utf-8", "surrogateescape")

    def _read_l1(self, offset, entries):
        covered = self.cluster_size * self.l2_entries
        needed = (self.size + covered - 1) // covered
        if self.size > MAX_VIRTUAL_SIZE or needed * 8 > MAX_L1_BYTES or entries < needed:
            raise FirmwareError(f"{self.path}: implausible size or L1 table")
        return struct.unpack(f">{needed}Q", self._raw(offset, needed * 8))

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

    def _open_backing(self, seen):
        if not self._backing_name:
            return
        path = self.path.parent / self._backing_name
        if path.resolve() in seen or len(seen) >= MAX_BACKING_DEPTH:
            raise FirmwareError(f"{self.path}: backing chain loops or is too deep")
        fmt = self._backing_format()
        if fmt not in ("raw", "qcow2"):
            raise FirmwareError(f"{self.path}: backing file format is not declared "
                                "(rebase it with qemu-img rebase -F)")
        if not path.exists():
            raise FirmwareError(f"{self.path}: backing file {path} is missing")
        self.backing = Qcow2Disk(path, seen) if fmt == "qcow2" else RawDisk(path)

    def _load_l2(self, offset):
        return struct.unpack(f">{self.l2_entries}Q", self._raw(offset, self.cluster_size))

    def _entry(self, cluster):
        l1 = self._l1[cluster // self.l2_entries] & OFFSET_MASK
        if not l1:
            return 0
        return self._l2(l1)[cluster % self.l2_entries]

    def _cluster(self, cluster, skip, length):
        entry = self._entry(cluster)
        if entry & COMPRESSED_FLAG:
            return self._inflate(entry)[skip:skip + length]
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


def _open(path):
    try:
        return open(path, "rb")
    except OSError as error:
        raise FirmwareError(f"cannot open disk image {path}: {error}") from error


def _check_range(disk, offset, length):
    if offset < 0 or length < 0 or offset + length > disk.size:
        raise FirmwareError(f"read past the end of {disk.path} "
                            f"(offset {offset}, length {length}, size {disk.size})")


def is_qcow2(path):
    with _open(path) as handle:
        return handle.read(len(QCOW2_MAGIC)) == QCOW2_MAGIC


def open_disk(path, fmt=None):
    """Open ``path`` as ``fmt`` (``raw``/``qcow2``; ``None`` looks at the magic).

    Pass the format for images of unknown origin: a raw image whose first bytes
    a guest or a download chose could otherwise name a host file as its backing.
    """
    if fmt not in (None, "raw", "qcow2"):
        raise FirmwareError(f"unknown disk format {fmt!r}")
    if fmt == "qcow2" or (fmt is None and is_qcow2(path)):
        return Qcow2Disk(path)
    return RawDisk(path)
