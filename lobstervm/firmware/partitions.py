"""MBR and GPT partition tables; the boot partition is the first FAT one.

"Partition 0 ... resolves to the first bootable FAT partition"
https://github.com/raspberrypi/documentation/blob/master/documentation/asciidoc/computers/config_txt/autoboot.adoc
Logical partitions inside an extended partition are not searched.
"""
import struct
import zlib
from dataclasses import dataclass

from .errors import FirmwareError
from .fat import FatVolume

SECTOR = 512
MBR_TABLE_OFFSET = 446
MBR_ENTRY = struct.Struct("<B3xB3xII")
MBR_ENTRIES = 4
BOOT_SIGNATURE = b"\x55\xaa"
GPT_PROTECTIVE = 0xEE
GPT_HEADER = struct.Struct("<8sIIIIQQQQ16sQIII")
GPT_CRC_OFFSET = 16
GPT_MAX_ENTRIES = 1024
GPT_ENTRY_SIZES = (128, 256, 512)


@dataclass(frozen=True)
class Partition:
    number: int
    offset: int
    size: int


def partitions(disk):
    """The partitions of ``disk``; a disk without a table is one partition."""
    if disk.size < SECTOR:
        raise FirmwareError(f"{disk.path} is too small to be a disk image")
    sector = disk.read(0, SECTOR)
    if sector[510:] != BOOT_SIGNATURE or FatVolume.looks_like(sector):
        return [Partition(0, 0, disk.size)]
    entries = [MBR_ENTRY.unpack_from(sector, MBR_TABLE_OFFSET + i * MBR_ENTRY.size)
               for i in range(MBR_ENTRIES)]
    if any(entry[1] == GPT_PROTECTIVE for entry in entries):
        return _gpt(disk)
    return [Partition(number, start * SECTOR, count * SECTOR)
            for number, (_, kind, start, count) in enumerate(entries, 1)
            if kind and count]


def _gpt_header(disk):
    raw = bytearray(disk.read(SECTOR, SECTOR))
    fields = GPT_HEADER.unpack_from(raw)
    signature, size, crc = fields[0], fields[2], fields[3]
    if signature != b"EFI PART" or not GPT_HEADER.size <= size <= SECTOR:
        raise FirmwareError(f"{disk.path}: damaged GPT header")
    raw[GPT_CRC_OFFSET:GPT_CRC_OFFSET + 4] = bytes(4)
    if zlib.crc32(bytes(raw[:size])) != crc:
        raise FirmwareError(f"{disk.path}: GPT header checksum does not match")
    return fields


def _gpt(disk):
    fields = _gpt_header(disk)
    table_lba, count, entry_size = fields[10], fields[11], fields[12]
    if count > GPT_MAX_ENTRIES or entry_size not in GPT_ENTRY_SIZES:
        raise FirmwareError(f"{disk.path}: implausible GPT partition table")
    table = disk.read(table_lba * SECTOR, count * entry_size)
    found = []
    for index in range(count):
        entry = table[index * entry_size:(index + 1) * entry_size]
        first, last = struct.unpack_from("<QQ", entry, 32)
        if entry[:16] != bytes(16) and last >= first:
            found.append(Partition(index + 1, first * SECTOR,
                                   (last - first + 1) * SECTOR))
    return found


def boot_partition(disk):
    """The first partition that holds a FAT filesystem."""
    for part in partitions(disk):
        if part.offset + SECTOR <= disk.size \
                and FatVolume.looks_like(disk.read(part.offset, SECTOR)):
            return part
    raise FirmwareError(f"{disk.path} has no FAT boot partition")


def boot_volume(disk, part=None):
    part = part or boot_partition(disk)
    return FatVolume(disk, part.offset, part.size)
