"""FAT12/16/32 reader with long names and case-insensitive lookup.

Format: Microsoft "FAT32 File System Specification" (fatgen103),
https://academy.cba.mit.edu/classes/networking_communications/SD/FAT.pdf
Short names are decoded as CP437. Every chain walk is bounded by the number of
clusters on the volume and every directory by ``MAX_DIR_ENTRIES``.
"""
import struct
from dataclasses import dataclass

from .errors import FirmwareError

BPB = struct.Struct("<HBHBHHBH")
BPB_OFFSET = 11
DIR_ENTRY = struct.Struct("<11sBBBHHHHHHHI")
ENTRY_BYTES = DIR_ENTRY.size
SECTOR_SIZES = (512, 1024, 2048, 4096)
FAT12_LIMIT, FAT16_LIMIT = 4085, 65525
FAT32_MASK = 0x0FFFFFFF
MAX_DIR_ENTRIES = 65536
MAX_LFN_PARTS = 20
LFN_CHARS = 13
MAX_FILE_BYTES = 512 << 20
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
    """A FAT filesystem starting ``offset`` bytes into ``disk``."""

    def __init__(self, disk, offset=0):
        self.disk, self.offset = disk, offset
        sector = disk.read(offset, 512)
        if not self.looks_like(sector):
            raise FirmwareError(f"{disk.path}: no FAT filesystem at byte {offset}")
        self._read_geometry(sector)
        #: The first FAT, as far as the volume's clusters reach.
        self.table = disk.read(offset + self.fat_start,
                                min(self.fat_bytes, self.table_bytes_needed))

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
        self.bits = 12 if self.clusters < FAT12_LIMIT else \
            16 if self.clusters < FAT16_LIMIT else 32
        self.cluster_bytes = size * per_cluster
        self.fat_start, self.fat_bytes = reserved * size, fat_sectors * size
        self.fat_copies = fats
        self.root_start = (reserved + fats * fat_sectors) * size
        self.root_bytes = root_entries * ENTRY_BYTES
        self.data_start = data_sector * size
        self.root_cluster = struct.unpack_from("<I", sector, 44)[0] \
            if self.bits == 32 else 0
        self.fsinfo_offset = struct.unpack_from("<H", sector, 48)[0] * size \
            if self.bits == 32 else 0
        self._check_fits()

    def _check_fits(self):
        self.table_bytes_needed = ((self.clusters + 2) * self.bits + 7) // 8
        end = self.offset + self.data_start + self.clusters * self.cluster_bytes
        if self.table_bytes_needed > self.fat_bytes or end > self.disk.size:
            raise FirmwareError(f"{self.disk.path}: FAT filesystem does not fit its "
                                "tables or the disk (truncated image?)")

    def next_cluster(self, cluster):
        if self.bits == 16:
            return struct.unpack_from("<H", self.table, cluster * 2)[0]
        if self.bits == 32:
            return struct.unpack_from("<I", self.table, cluster * 4)[0] & FAT32_MASK
        value = struct.unpack_from("<H", self.table, cluster * 3 // 2)[0]
        return value >> 4 if cluster & 1 else value & 0xFFF

    @property
    def end_of_chain(self):
        return {12: 0xFF8, 16: 0xFFF8, 32: 0x0FFFFFF8}[self.bits]

    def chain(self, first):
        """The clusters of a chain; loops and stray values are errors."""
        seen, cluster = {}, first
        while cluster < self.end_of_chain:
            if not 2 <= cluster < self.clusters + 2 or cluster in seen:
                raise FirmwareError(f"{self.disk.path}: broken or looping FAT chain "
                                    f"at cluster {cluster}")
            seen[cluster] = None
            cluster = self.next_cluster(cluster)
        return list(seen)

    def cluster_offset(self, cluster):
        return self.offset + self.data_start + (cluster - 2) * self.cluster_bytes

    def _read_chain(self, clusters):
        return b"".join(self.disk.read(self.cluster_offset(c), self.cluster_bytes)
                        for c in clusters)

    def directory_bytes(self, cluster):
        """The raw entries of a directory; cluster 0 is the root."""
        cluster = cluster or self.root_cluster
        if not cluster:
            return self.disk.read(self.offset + self.root_start, self.root_bytes)
        chain = self.chain(cluster)
        if len(chain) * self.cluster_bytes > MAX_DIR_ENTRIES * ENTRY_BYTES:
            raise FirmwareError(f"{self.disk.path}: a FAT directory is too large")
        return self._read_chain(chain)

    def entries(self, cluster=0):
        return parse_directory(self.directory_bytes(cluster))

    def lookup(self, path):
        """The :class:`Entry` at ``path``, or ``None``."""
        parts = [part for part in path.split("/") if part not in ("", ".")]
        cluster, entry = 0, None
        for part in parts:
            if entry is not None and not entry.is_dir:
                return None
            wanted = part.casefold()
            entry = next((e for e in self.entries(cluster)
                          if wanted in (e.name.casefold(), e.short_name.casefold())), None)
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
        entry = self.lookup(path)
        if entry is None:
            raise FirmwareError(f"{path} not found on the boot partition")
        if entry.is_dir:
            raise FirmwareError(f"{path} is a directory, not a file")
        if entry.size > limit:
            raise FirmwareError(f"{path} is larger than {limit} bytes")
        if not entry.size:
            return b""
        clusters = self.chain(entry.cluster)
        if len(clusters) * self.cluster_bytes < entry.size:
            raise FirmwareError(f"{path}: the FAT chain is shorter than the file")
        needed = (entry.size + self.cluster_bytes - 1) // self.cluster_bytes
        return self._read_chain(clusters[:needed])[:entry.size]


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
