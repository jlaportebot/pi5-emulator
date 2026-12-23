"""FAT12/16/32 reader with long names and case-insensitive lookup.

Format: Microsoft "FAT32 File System Specification" (fatgen103),
https://academy.cba.mit.edu/classes/networking_communications/SD/FAT.pdf
Short names are decoded as CP437. The boot sector of a hostile image may claim
a table of gigabytes, so the table is read on demand, and every chain walk is
bounded. A file is read as far as its size says; a longer chain (preallocation,
an interrupted append) is valid and the rest of it is ignored.
"""
import io
import struct
from array import array
from dataclasses import dataclass
from functools import lru_cache
from itertools import islice

from .errors import FirmwareError

BPB = struct.Struct("<HBHBHHBH")
BPB_OFFSET = 11
DIR_ENTRY = struct.Struct("<11sBBBHHHHHHHI")
ENTRY_BYTES = DIR_ENTRY.size
SECTOR_SIZES = (512, 1024, 2048, 4096)
FAT12_LIMIT, FAT16_LIMIT = 4085, 65525
FAT32_MASK = 0x0FFFFFFF
MAX_DIR_ENTRIES = 65536
#: Parsed directories are kept until they hold more entries than this.
MAX_CACHED_ENTRIES = 2 * MAX_DIR_ENTRIES
MAX_LFN_PARTS = 20
LFN_CHARS = 13
MAX_FILE_BYTES = 512 << 20
MAX_CLUSTERS = 0x0FFFFFF5
TABLE_BLOCK = 4096
TABLE_BLOCKS_CACHED = 64
#: Contiguous clusters are read together, up to this much.
RUN_BYTES = 1 << 20
ATTR_VOLUME, ATTR_DIRECTORY, ATTR_LFN = 0x08, 0x10, 0x0F
DELETED = 0xE5
NT_LOWER_BASE, NT_LOWER_EXT = 0x08, 0x10


@dataclass(frozen=True)
class Entry:
    name: str
    short_name: str
    attributes: int
    cluster: int
    size: int
    #: Indexes of the directory slots used (long-name parts first).
    slots: tuple = ()

    @property
    def is_dir(self):
        return bool(self.attributes & ATTR_DIRECTORY)


class FatVolume:
    """A FAT filesystem starting ``offset`` bytes into ``disk``, in a partition
    of ``size`` bytes (``None``: the rest of the disk)."""

    def __init__(self, disk, offset=0, size=None):
        self.disk, self.offset = disk, offset
        self.end = disk.size if size is None else min(disk.size, offset + size)
        sector = disk.read(offset, 512)
        if not self.looks_like(sector):
            raise FirmwareError(f"{disk.path}: no FAT filesystem at byte {offset}")
        self._read_geometry(sector)
        self._block = lru_cache(maxsize=TABLE_BLOCKS_CACHED)(self._load_block)
        #: ``lookup``'s directories by first cluster; not updated by writers.
        self._directories, self._cached_entries = {}, 0
        #: Blocks of the table that were changed and not yet written.
        self.changed_blocks = {}

    @staticmethod
    def looks_like(sector):
        (size, per_cluster, reserved, fats, _, _, media, _) = \
            BPB.unpack_from(sector, BPB_OFFSET)
        return (size in SECTOR_SIZES and per_cluster > 0
                and per_cluster & (per_cluster - 1) == 0 and reserved > 0
                and fats in (1, 2) and media >= 0xF0 and sector[0] in (0xEB, 0xE9))

    def _read_geometry(self, sector):
        (size, per_cluster, reserved, fats, root_entries, total16, _, fat16) = \
            BPB.unpack_from(sector, BPB_OFFSET)
        total = total16 or struct.unpack_from("<I", sector, 32)[0]
        fat_sectors = fat16 or struct.unpack_from("<I", sector, 36)[0]
        root_sectors = (root_entries * ENTRY_BYTES + size - 1) // size
        data_sector = reserved + fats * fat_sectors + root_sectors
        if fat_sectors == 0 or total <= data_sector:
            raise FirmwareError(f"{self.disk.path}: damaged FAT boot sector")
        self.clusters = (total - data_sector) // per_cluster
        if self.clusters > MAX_CLUSTERS:
            raise FirmwareError(f"{self.disk.path}: the FAT has too many clusters")
        # As Linux decides (fat_read_bpb): no 16-bit FAT size means FAT32.
        self.bits = 32 if not fat16 else 12 if self.clusters < FAT12_LIMIT else 16
        if self.bits == 16 and self.clusters >= FAT16_LIMIT:
            raise FirmwareError(f"{self.disk.path}: too many clusters for FAT16")
        self.cluster_bytes = size * per_cluster
        self.fat_start, self.fat_bytes = reserved * size, fat_sectors * size
        self.fat_copies = fats
        self.root_start = (reserved + fats * fat_sectors) * size
        self.root_bytes = root_entries * ENTRY_BYTES
        self.data_start = data_sector * size
        self.root_cluster = struct.unpack_from("<I", sector, 44)[0] \
            if self.bits == 32 else 0
        if self.bits == 32 and self.root_cluster < 2:
            raise FirmwareError(f"{self.disk.path}: damaged FAT32 boot sector")
        self.fsinfo_offset = struct.unpack_from("<H", sector, 48)[0] * size \
            if self.bits == 32 else 0
        self._check_fits()

    def _check_fits(self):
        self.table_bytes_needed = ((self.clusters + 2) * self.bits + 7) // 8
        end = self.offset + self.data_start + self.clusters * self.cluster_bytes
        if self.table_bytes_needed > self.fat_bytes or end > self.end:
            raise FirmwareError(f"{self.disk.path}: FAT filesystem does not fit its "
                                "tables or its partition (truncated image?)")

    def _load_block(self, index):
        start = index * TABLE_BLOCK
        return self.disk.read(self.offset + self.fat_start + start,
                              min(TABLE_BLOCK, self.table_bytes_needed - start))

    def _table_bytes(self, position, length):
        index, at = divmod(position, TABLE_BLOCK)
        block = self.changed_blocks.get(index) or self._block(index)
        data = block[at:at + length]
        if len(data) < length:
            data += self._table_bytes(position + len(data), length - len(data))
        return data

    def change_table(self, position, data):
        """Change the table in memory; ``changed_blocks`` is what to write."""
        for index, byte in enumerate(data, position):
            number, at = divmod(index, TABLE_BLOCK)
            if number not in self.changed_blocks:
                self.changed_blocks[number] = bytearray(self._block(number))
            self.changed_blocks[number][at] = byte

    def next_cluster(self, cluster):
        if self.bits == 12:
            raw = self._table_bytes(cluster * 3 // 2, 2)
            value = int.from_bytes(raw, "little")
            return value >> 4 if cluster & 1 else value & 0xFFF
        width = self.bits // 8
        value = int.from_bytes(self._table_bytes(cluster * width, width), "little")
        return value & FAT32_MASK

    @property
    def end_of_chain(self):
        return {12: 0xFF8, 16: 0xFFF8, 32: 0x0FFFFFF8}[self.bits]

    def walk(self, first):
        """The clusters of a chain as they are linked, without end for a loop;
        a stray value is an error."""
        cluster = first
        while cluster < self.end_of_chain:
            if not 2 <= cluster < self.clusters + 2:
                raise FirmwareError(f"{self.disk.path}: broken FAT chain at cluster "
                                    f"{cluster}")
            yield cluster
            cluster = self.next_cluster(cluster)

    def head(self, first, count):
        """Up to ``count`` clusters from the start of a chain."""
        return array("I", islice(self.walk(first), count))

    def chain(self, first, limit):
        """A whole chain of at most ``limit`` clusters; a longer one (which
        includes every loop) is an error."""
        clusters = self.head(first, limit + 1)
        if len(clusters) > limit:
            raise FirmwareError(f"{self.disk.path}: looping FAT chain or one of more "
                                f"than {limit} clusters")
        return clusters

    def clusters_for(self, size):
        return (size + self.cluster_bytes - 1) // self.cluster_bytes

    def directory_chain(self, first):
        return self.chain(first, self.clusters_for(MAX_DIR_ENTRIES * ENTRY_BYTES))

    def cluster_offset(self, cluster):
        return self.offset + self.data_start + (cluster - 2) * self.cluster_bytes

    def _runs(self, clusters):
        """``(first cluster, count)`` of the contiguous stretches of a chain."""
        longest = max(1, RUN_BYTES // self.cluster_bytes)
        first, count = 0, 0
        for cluster in clusters:
            if count and (cluster != first + count or count == longest):
                yield first, count
                count = 0
            first, count = (first, count + 1) if count else (cluster, 1)
        if count:
            yield first, count

    def _copy_chain(self, clusters, size, out):
        for first, count in self._runs(clusters):
            step = min(size, count * self.cluster_bytes)
            out.write(self.disk.read(self.cluster_offset(first), step))
            size -= step

    def directory_bytes(self, cluster):
        """The raw entries of a directory; cluster 0 is the root."""
        cluster = cluster or self.root_cluster
        if not cluster:
            return self.disk.read(self.offset + self.root_start, self.root_bytes)
        chain = self.directory_chain(cluster)
        out = io.BytesIO()
        self._copy_chain(chain, len(chain) * self.cluster_bytes, out)
        return out.getvalue()

    def entries(self, cluster=0):
        return parse_directory(self.directory_bytes(cluster))

    def _names(self, cluster):
        """A directory as ``{folded name: entry}``, parsed once."""
        cached = self._directories.get(cluster)
        if cached is not None:
            return cached
        entries = self.entries(cluster)
        names = {}
        for entry in entries:
            names.setdefault(entry.name.casefold(), entry)
            names.setdefault(entry.short_name.casefold(), entry)
        if self._cached_entries + len(entries) > MAX_CACHED_ENTRIES:
            self._directories, self._cached_entries = {}, 0
        self._directories[cluster] = names
        self._cached_entries += len(entries)
        return names

    def lookup(self, path):
        """The :class:`Entry` at ``path``, or ``None``."""
        parts = [part for part in path.split("/") if part not in ("", ".")]
        cluster, entry = 0, None
        for part in parts:
            if entry is not None and not entry.is_dir:
                return None
            entry = self._names(cluster).get(part.casefold())
            if entry is None:
                return None
            cluster = entry.cluster
        return entry

    def exists(self, path):
        return self.lookup(path) is not None

    def listdir(self, path):
        entry = self.lookup(path)
        if entry is None and path.strip("/"):
            raise FirmwareError(f"directory {path} not found on the boot partition")
        return [e.name for e in self.entries(entry.cluster if entry else 0)
                if e.name not in (".", "..")]

    def read(self, path, limit=MAX_FILE_BYTES):
        out = io.BytesIO()
        self.read_into(path, out, limit)
        return out.getvalue()

    def read_into(self, path, out, limit=MAX_FILE_BYTES):
        """Append the file at ``path``, of at most ``limit`` bytes, to ``out``."""
        entry = self.lookup(path)
        if entry is None:
            raise FirmwareError(f"{path} not found on the boot partition")
        if entry.is_dir:
            raise FirmwareError(f"{path} is a directory, not a file")
        if entry.size > limit:
            raise FirmwareError(f"{path} is larger than {limit} bytes")
        if not entry.size:
            return
        needed = self.clusters_for(entry.size)
        clusters = self.head(entry.cluster, needed)
        if len(clusters) < needed:
            raise FirmwareError(f"{path}: the FAT chain is shorter than the file")
        self._copy_chain(clusters, entry.size, out)


def short_checksum(short):
    total = 0
    for byte in short:
        total = (((total & 1) << 7) + (total >> 1) + byte) & 0xFF
    return total


def _short_name(raw, nt_flags):
    base = raw[:8].rstrip(b" ")
    if base[:1] == b"\x05":
        base = b"\xe5" + base[1:]
    base = base.decode("cp437")
    extension = raw[8:].rstrip(b" ").decode("cp437")
    if nt_flags & NT_LOWER_BASE:
        base = base.lower()
    if nt_flags & NT_LOWER_EXT:
        extension = extension.lower()
    return f"{base}.{extension}" if extension else base


class _LongName:
    """Collects the long-name entries that precede a short entry."""

    def __init__(self):
        self.parts, self.slots, self.checksum = [], [], None

    def add(self, raw, slot):
        sequence, checksum = raw[0], raw[13]
        if sequence & 0x40:
            self.__init__()
            self.checksum = checksum
        if checksum != self.checksum or len(self.parts) >= MAX_LFN_PARTS:
            self.__init__()
            return
        self.parts.insert(0, raw[1:11] + raw[14:26] + raw[28:32])
        self.slots.append(slot)

    def take(self, short):
        """The long name belonging to ``short``, if the checksum agrees."""
        parts, slots, checksum = self.parts, self.slots, self.checksum
        self.__init__()
        if not parts or checksum != short_checksum(short):
            return "", ()
        text = b"".join(parts).decode("utf-16-le", "replace")
        return text.split("\0")[0], tuple(slots)


def parse_directory(data):
    """The live entries of a raw directory."""
    found, long_name = [], _LongName()
    for slot in range(len(data) // ENTRY_BYTES):
        raw = data[slot * ENTRY_BYTES:(slot + 1) * ENTRY_BYTES]
        if raw[0] == 0:
            break
        if raw[0] == DELETED:
            long_name = _LongName()
        elif raw[11] == ATTR_LFN:
            long_name.add(raw, slot)
        else:
            fields = DIR_ENTRY.unpack(raw)
            name, slots = long_name.take(fields[0])
            if fields[1] & ATTR_VOLUME:
                continue
            short = _short_name(fields[0], fields[2])
            found.append(Entry(name or short, short, fields[1],
                               fields[7] << 16 | fields[10], fields[11], slots + (slot,)))
    return found
