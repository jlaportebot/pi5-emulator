"""Builders for the small synthetic images the firmware tests use.

They are written independently of ``lobstervm.firmware`` so that the reader is
never checked against its own writer.
"""
import functools
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

SECTOR = 512
#: (FAT type) -> data clusters, chosen inside the range that defines the type.
CLUSTERS = {12: 1000, 16: 5000, 32: 66000}
RESERVED = {12: 1, 16: 1, 32: 32}
ROOT_ENTRIES = {12: 224, 16: 512, 32: 0}
END_MARK = {12: 0xFFF, 16: 0xFFFF, 32: 0x0FFFFFFF}
ATTR_DIR, ATTR_ARCHIVE, ATTR_LFN = 0x10, 0x20, 0x0F


class TempCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)


#: Names the test a child process was started for.
CHILD_VARIABLE = "LOBSTERVM_FW_CHILD"


def _limit_memory(limit):
    try:
        import resource
    except ImportError:  # Windows: only the time limit applies
        return
    try:
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    except ValueError:
        if sys.platform != "darwin":  # macOS may refuse to limit address space
            raise


def _run_child(case, name, seconds):
    try:
        done = subprocess.run(
            [sys.executable, "-m", "unittest", name], cwd=REPO_ROOT / "tests",
            env=dict(os.environ, **{CHILD_VARIABLE: name}), capture_output=True,
            text=True, errors="replace", timeout=seconds)
    except subprocess.TimeoutExpired:
        case.fail(f"{name} did not finish in {seconds} s")
    if done.returncode:
        case.fail(f"{name} failed in its child process:\n{done.stderr[-4000:]}")


def isolated(seconds=60, memory=2 << 30):
    """Run a test in a process of its own with a time and a memory limit, so
    that a hang or a runaway allocation is a failure and not a stuck suite."""
    def wrap(test):
        @functools.wraps(test)
        def run(case):
            module = type(case).__module__
            if module == "__main__":
                module = Path(sys.modules[module].__file__).stem
            name = (f"{module.rsplit('.', 1)[-1]}.{type(case).__name__}."
                    f"{test.__name__}")
            if os.environ.get(CHILD_VARIABLE) != name:
                return _run_child(case, name, seconds)
            _limit_memory(memory)
            return test(case)
        return run
    return wrap


def _fat_sectors(bits, clusters):
    return ((clusters + 2) * bits // 8 + SECTOR) // SECTOR


def _boot_sector(bits, total, fat_sectors):
    sector = bytearray(SECTOR)
    sector[0:3] = b"\xeb\x3c\x90"
    sector[3:11] = b"MSWIN4.1"
    root = ROOT_ENTRIES[bits]
    struct.pack_into("<HBHBHHBH", sector, 11, SECTOR, 1, RESERVED[bits], 2, root,
                     total if total < 0x10000 else 0, 0xF8,
                     0 if bits == 32 else fat_sectors)
    struct.pack_into("<I", sector, 32, total if total >= 0x10000 else 0)
    if bits == 32:
        struct.pack_into("<IHHIH", sector, 36, fat_sectors, 0, 0, 2, 1)
    sector[510:512] = b"\x55\xaa"
    return sector


class FatBuilder:
    """A FAT volume held in memory, one sector per cluster."""

    def __init__(self, bits=16):
        self.bits = bits
        clusters = CLUSTERS[bits]
        self.fat_sectors = _fat_sectors(bits, clusters)
        self.root_sectors = ROOT_ENTRIES[bits] * 32 // SECTOR
        self.data_start = (RESERVED[bits] + 2 * self.fat_sectors + self.root_sectors)
        total = self.data_start + clusters
        self.image = bytearray(total * SECTOR)
        self.image[:SECTOR] = _boot_sector(bits, total, self.fat_sectors)
        self.fat = [0] * (clusters + 2)
        self.fat[0], self.fat[1] = END_MARK[bits] - 7, END_MARK[bits]
        self.next_free = 2
        self.dirs = {"": []}
        if bits == 32:
            self._chain(1)

    def _chain(self, count):
        first = self.next_free
        for index in range(count):
            last = index == count - 1
            self.fat[first + index] = END_MARK[self.bits] if last else first + index + 1
        self.next_free += count
        return first

    def _put(self, cluster, data):
        start = (self.data_start + cluster - 2) * SECTOR
        self.image[start:start + len(data)] = data

    def add(self, path, data):
        parent, _, name = path.rpartition("/")
        self._ensure_dir(parent)
        first = 0
        if data:
            first = self._chain((len(data) + SECTOR - 1) // SECTOR)
            self._put(first, data)
        self.dirs[parent].append((name, ATTR_ARCHIVE, first, len(data)))

    def _ensure_dir(self, path):
        if path in self.dirs:
            return
        parent, _, name = path.rpartition("/")
        self._ensure_dir(parent)
        self.dirs[path] = []
        self.dirs[parent].append((name, ATTR_DIR, path, 0))

    def build(self):
        clusters = {path: self._chain(8) for path in self.dirs if path}
        if self.bits == 32:
            clusters[""] = 2
            extra = self._chain(15)
            self.fat[2] = extra
        for path, entries in self.dirs.items():
            blob = self._directory(entries, clusters)
            if path or self.bits == 32:
                self._put_chain(clusters[path], blob)
            else:
                start = (RESERVED[self.bits] + 2 * self.fat_sectors) * SECTOR
                self.image[start:start + len(blob)] = blob
        self._write_fats()
        return bytes(self.image)

    def _put_chain(self, cluster, blob):
        for offset in range(0, len(blob), SECTOR):
            self._put(cluster, blob[offset:offset + SECTOR])
            cluster = self.fat[cluster]

    def _directory(self, entries, clusters):
        blob = bytearray()
        for index, (name, attr, first, size) in enumerate(entries):
            if attr == ATTR_DIR:
                first = clusters[first]
            blob += _entries(name, index, attr, first, size)
        return bytes(blob)

    def _write_fats(self):
        table = bytearray(self.fat_sectors * SECTOR)
        for cluster, value in enumerate(self.fat):
            _set_entry(table, self.bits, cluster, value)
        for copy in range(2):
            start = (RESERVED[self.bits] + copy * self.fat_sectors) * SECTOR
            self.image[start:start + len(table)] = table


def _set_entry(table, bits, cluster, value):
    if bits == 16:
        struct.pack_into("<H", table, cluster * 2, value)
    elif bits == 32:
        struct.pack_into("<I", table, cluster * 4, value)
    else:
        offset = cluster * 3 // 2
        old = struct.unpack_from("<H", table, offset)[0]
        new = (old & 0x000F) | (value << 4) if cluster & 1 else (old & 0xF000) | value
        struct.pack_into("<H", table, offset, new)


def _entries(name, index, attr, first, size):
    """Long-name entries followed by the 8.3 entry (alias ``F<index>~1``)."""
    short = f"F{index:04d}~1".ljust(8)[:8].encode() + b"DAT"
    checksum = 0
    for byte in short:
        checksum = (((checksum & 1) << 7) + (checksum >> 1) + byte) & 0xFF
    units = list(struct.unpack(f"<{len(name)}H", name.encode("utf-16-le")))
    if len(units) % 13:
        units += [0] + [0xFFFF] * (12 - len(units) % 13)
    out = bytearray()
    count = len(units) // 13
    for sequence in range(count, 0, -1):
        part = struct.pack("<13H", *units[(sequence - 1) * 13:sequence * 13])
        marker = sequence | (0x40 if sequence == count else 0)
        out += (bytes([marker]) + part[:10] + bytes([ATTR_LFN, 0, checksum])
                + part[10:22] + b"\0\0" + part[22:])
    entry = struct.pack("<11sB8xHHHHI", short, attr, first >> 16, 0, 0,
                        first & 0xFFFF, size)
    return out + entry


def fat_volume(files, bits=16):
    builder = FatBuilder(bits)
    for path, data in files.items():
        builder.add(path, data)
    return builder.build()


def mbr_disk(volume, start_sector=2048, kind=0x0C):
    disk = bytearray(start_sector * SECTOR) + volume
    struct.pack_into("<B3xB3xII", disk, 446, 0x80, kind, start_sector,
                     len(volume) // SECTOR)
    disk[510:512] = b"\x55\xaa"
    return bytes(disk)


def gpt_disk(volume, start_sector=2048):
    disk = bytearray(start_sector * SECTOR) + volume + bytearray(34 * SECTOR)
    struct.pack_into("<B3xB3xII", disk, 446, 0, 0xEE, 1, len(disk) // SECTOR - 1)
    disk[510:512] = b"\x55\xaa"
    entry = struct.pack("<16s16sQQQ72s", b"\x01" * 16, b"\x02" * 16, start_sector,
                        start_sector + len(volume) // SECTOR - 1, 0, b"")
    table = entry.ljust(128 * 128, b"\0")
    disk[2 * SECTOR:2 * SECTOR + len(table)] = table
    header = bytearray(struct.pack(
        "<8sIIIIQQQQ16sQIII", b"EFI PART", 0x10000, 92, 0, 0, 1,
        len(disk) // SECTOR - 1, 34, len(disk) // SECTOR - 34, b"\x03" * 16, 2,
        128, 128, zlib.crc32(table)))
    struct.pack_into("<I", header, 16, zlib.crc32(bytes(header)))
    disk[SECTOR:SECTOR + len(header)] = header
    return bytes(disk)
