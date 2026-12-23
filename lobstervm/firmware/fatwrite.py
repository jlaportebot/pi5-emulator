"""Add files to the root directory of the boot partition of a raw image.

Used once, on a freshly imported image, for the first-boot settings files. It
is not crash safe: discard the image if it is interrupted.
"""
import struct

from .blockio import RawDisk, is_qcow2, open_file
from .errors import FirmwareError
from .fat import (ATTR_LFN, DELETED, DIR_ENTRY, ENTRY_BYTES, FAT32_MASK,
                  LFN_CHARS, TABLE_BLOCK, short_checksum)
from .partitions import boot_volume

ATTR_ARCHIVE = 0x20
#: 2020-01-01 in FAT date form; a fixed stamp keeps images reproducible.
FIXED_DATE = (40 << 9) | (1 << 5) | 1
LAST_LFN = 0x40
MAX_NAME = 255
FORBIDDEN = set('"*/:<>?\\|')
FSINFO_SIGNATURE = b"RRaA"
FSINFO_COUNTS_OFFSET = 488
UNKNOWN = b"\xff" * 8
SHORT_SAFE = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")


class _Writer:
    def __init__(self, handle, volume):
        self.handle, self.volume = handle, volume

    def write(self, offset, data):
        self.handle.seek(offset)
        self.handle.write(data)

    def set_entry(self, cluster, value):
        volume = self.volume
        if volume.bits == 16:
            position, data = cluster * 2, struct.pack("<H", value & 0xFFFF)
        elif volume.bits == 32:
            position, data = cluster * 4, struct.pack("<I", value & FAT32_MASK)
        else:
            position = cluster * 3 // 2
            old = int.from_bytes(volume._table_bytes(position, 2), "little")
            new = (old & 0x000F) | ((value & 0xFFF) << 4) if cluster & 1 \
                else (old & 0xF000) | (value & 0xFFF)
            data = struct.pack("<H", new)
        volume.change_table(position, data)

    def allocate(self, count):
        """Link ``count`` free clusters into a chain and return them."""
        volume = self.volume
        free = []
        for cluster in range(2, volume.clusters + 2):
            if len(free) == count:
                break
            if volume.next_cluster(cluster) == 0:
                free.append(cluster)
        if len(free) < count:
            raise FirmwareError("the boot partition is full")
        for cluster, following in zip(free, free[1:] + [FAT32_MASK]):
            self.set_entry(cluster, following)
        return free

    def flush(self):
        volume = self.volume
        for copy in range(volume.fat_copies):
            start = volume.offset + volume.fat_start + copy * volume.fat_bytes
            for index, block in sorted(volume.changed_blocks.items()):
                self.write(start + index * TABLE_BLOCK, block)
        if volume.fsinfo_offset:
            self._forget_free_count()

    def _forget_free_count(self):
        """FAT32 caches the free count; "unknown" makes the OS recount."""
        start = self.volume.offset + self.volume.fsinfo_offset
        self.handle.seek(start)
        if self.handle.read(4) == FSINFO_SIGNATURE:
            self.write(start + FSINFO_COUNTS_OFFSET, UNKNOWN)


def _check_name(name):
    if not name or len(name) > MAX_NAME or name != name.strip(" .") \
            or FORBIDDEN & set(name) or any(ord(c) < 32 for c in name):
        raise FirmwareError(f"not a valid FAT file name: {name!r}")


def _padded_short(short_name):
    """``NAME.EXT`` as the eleven characters of a directory entry."""
    base, _, extension = short_name.upper().partition(".")
    return f"{base:8}{extension:3}"


def _short_alias(name, taken):
    """An unused 8.3 alias (11 bytes) for ``name``."""
    base, _, extension = name.upper().rpartition(".")
    if not base:
        base, extension = extension, ""
    base = "".join(c for c in base if c in SHORT_SAFE) or "FILE"
    extension = "".join(c for c in extension if c in SHORT_SAFE)[:3]
    for number in range(1, 10000):
        tail = f"~{number}"
        short = (base[:8 - len(tail)] + tail).ljust(8) + extension.ljust(3)
        if short not in taken:
            return short.encode("ascii")
    raise FirmwareError(f"no free short name for {name}")


def _long_entries(name, short):
    units = name.encode("utf-16-le")
    if len(units) % (LFN_CHARS * 2):
        units += b"\0\0"
        units += b"\xff" * (-len(units) % (LFN_CHARS * 2))
    count = len(units) // (LFN_CHARS * 2)
    out = bytearray()
    for sequence in range(count, 0, -1):
        part = units[(sequence - 1) * LFN_CHARS * 2:sequence * LFN_CHARS * 2]
        marker = sequence | (LAST_LFN if sequence == count else 0)
        out += (bytes([marker]) + part[:10] + bytes([ATTR_LFN, 0, short_checksum(short)])
                + part[10:22] + b"\0\0" + part[22:])
    return bytes(out)


def _short_entry(short, cluster, size):
    return DIR_ENTRY.pack(short, ATTR_ARCHIVE, 0, 0, 0, FIXED_DATE, FIXED_DATE,
                          cluster >> 16, 0, FIXED_DATE, cluster & 0xFFFF, size)


def _free_run(directory, count):
    """First slot of ``count`` consecutive free slots, or ``None``."""
    run = 0
    for slot in range(len(directory) // ENTRY_BYTES):
        run = run + 1 if directory[slot * ENTRY_BYTES] in (0, DELETED) else 0
        if run == count:
            return slot - count + 1
    return None


def _claimed(volume, first, seen):
    """Add the chain from ``first`` to ``seen``, up to a cluster already there.

    A damaged chain ends where it breaks: what follows is nobody's.
    """
    try:
        for cluster in volume.walk(first):
            if cluster in seen:
                return
            seen.add(cluster)
    except FirmwareError:
        return


def _other_clusters(volume, old):
    """Every cluster that belongs to something else than the file ``old``."""
    seen = set()
    if volume.root_cluster:
        _claimed(volume, volume.root_cluster, seen)
    pending, visited = [0], {0}
    while pending:
        directory = pending.pop()
        for entry in volume.entries(directory):
            # ``old`` is an entry of the root (directory 0).
            if entry.name in (".", "..") or not directory and entry.slots == old.slots:
                continue
            if entry.cluster:
                _claimed(volume, entry.cluster, seen)
            if entry.is_dir and entry.cluster not in visited:
                visited.add(entry.cluster)
                pending.append(entry.cluster)
    return seen


def _check_not_shared(volume, old):
    """Refuse to free a chain that runs into another one or the root."""
    if not old.cluster:
        return
    own = set()
    _claimed(volume, old.cluster, own)
    if own & _other_clusters(volume, old):
        raise FirmwareError(f"{old.name} is cross-linked with other data on the boot "
                            "partition; repair the image first (fsck.fat)")


def _remove(writer, directory, old):
    _check_not_shared(writer.volume, old)
    for slot in old.slots:
        directory[slot * ENTRY_BYTES] = DELETED
    # The whole chain, however long. It ends at the end mark or, for a loop, at
    # a cluster that was already freed and so links to 0. The content is wiped:
    # it may be a password hash.
    volume, cluster = writer.volume, old.cluster
    while 2 <= cluster < volume.clusters + 2:
        following = volume.next_cluster(cluster)
        writer.write(volume.cluster_offset(cluster), bytes(volume.cluster_bytes))
        writer.set_entry(cluster, 0)
        cluster = following


def _store(writer, data):
    """Write ``data`` into new clusters and return the first (0 if empty)."""
    if not data:
        return 0
    size = writer.volume.cluster_bytes
    clusters = writer.allocate((len(data) + size - 1) // size)
    for index, cluster in enumerate(clusters):
        chunk = data[index * size:(index + 1) * size]
        writer.write(writer.volume.cluster_offset(cluster), chunk.ljust(size, b"\0"))
    return clusters[0]


def _directory_slot(writer, directory, count):
    """Room for ``count`` entries; a FAT32 root grows by whole clusters."""
    slot = _free_run(directory, count)
    volume = writer.volume
    while slot is None:
        if not volume.root_cluster:
            raise FirmwareError("the root directory of the boot partition is full")
        tail = volume.directory_chain(volume.root_cluster)[-1]
        fresh = writer.allocate(1)[0]
        writer.set_entry(tail, fresh)
        writer.write(volume.cluster_offset(fresh), bytes(volume.cluster_bytes))
        directory.extend(bytes(volume.cluster_bytes))
        slot = _free_run(directory, count)
    return slot


def _write_directory(writer, directory):
    volume = writer.volume
    if not volume.root_cluster:
        writer.write(volume.offset + volume.root_start, directory)
        return
    size = volume.cluster_bytes
    for index, cluster in enumerate(volume.directory_chain(volume.root_cluster)):
        writer.write(volume.cluster_offset(cluster),
                     directory[index * size:(index + 1) * size])


def _add(writer, name, data):
    volume = writer.volume
    directory = bytearray(volume.directory_bytes(0))
    existing = volume.entries()
    old = next((e for e in existing if e.name.casefold() == name.casefold()), None)
    if old is not None:
        if old.is_dir:
            raise FirmwareError(f"{name} is a directory on the boot partition")
        _remove(writer, directory, old)
    taken = {_padded_short(e.short_name) for e in existing}
    short = _short_alias(name, taken)
    entries = _long_entries(name, short)
    slot = _directory_slot(writer, directory, len(entries) // ENTRY_BYTES + 1)
    entries += _short_entry(short, _store(writer, data), len(data))
    directory[slot * ENTRY_BYTES:slot * ENTRY_BYTES + len(entries)] = entries
    writer.flush()
    _write_directory(writer, directory)


def add_file(disk, handle, name, data):
    """Create or replace ``name`` in the boot partition of ``disk``.

    Reads go through ``disk`` and writes through ``handle`` (``seek``, ``write``,
    ``read``): two views of the same bytes.
    """
    _check_name(name)
    _add(_Writer(handle, boot_volume(disk)), name, data)


def remove_file(disk, handle, name):
    """Delete ``name`` from the boot partition's root and wipe its content."""
    writer = _Writer(handle, boot_volume(disk))
    old = next((e for e in writer.volume.entries()
                if e.name.casefold() == name.casefold() and not e.is_dir), None)
    if old is None:
        return
    directory = bytearray(writer.volume.directory_bytes(0))
    _remove(writer, directory, old)
    writer.flush()
    _write_directory(writer, directory)


def add_root_file(image, name, data):
    """Create or replace ``name`` in the boot partition of the raw ``image``."""
    _check_name(name)
    if is_qcow2(image):
        raise FirmwareError(f"{image} is qcow2; files can only be added to a raw image")
    disk = RawDisk(image)
    try:
        with open_file(image, "r+b", block_device=True) as handle:
            add_file(disk, handle, name, data)
    finally:
        disk.close()
