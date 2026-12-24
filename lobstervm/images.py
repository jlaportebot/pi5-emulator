"""Import an image file into the managed base directory.

The result is a read-only raw file of our own, ``<base>/<sha256>.img`` with a
``.json`` record beside it; QEMU never opens what the user downloaded. An image
is unpacked into a ``.part`` file that is removed whenever anything goes wrong,
and renamed only when it is complete and can boot.
"""
import gzip
import hashlib
import json
import lzma
import os
import shutil
import struct
import subprocess
import sys
import time
import uuid
import zipfile
import zlib
from contextlib import contextmanager
from pathlib import Path

from . import procctl
from .config import VmError, run_qemu_img
from .firmware import FirmwareError, plan_boot
from .firmware.blockio import open_disk

CHUNK = 1 << 20
ZEROS = bytes(CHUNK)
SECTOR = 512
SHA_CHARS = 16
PART_PREFIX = ".import-"
#: Left free on the file system on top of the image itself.
SPARE_BYTES = 256 << 20
MAGICS = ((b"\xfd7zXZ\x00", "xz"), (b"\x1f\x8b", "gzip"), (b"\x28\xb5\x2f\xfd", "zstd"),
          (b"PK\x03\x04", "zip"), (b"QFI\xfb", "qcow2"))
IMAGE_SUFFIXES = (".img", ".raw", ".qcow2", ".iso", ".wic", ".sdimg")
DAMAGED = "{path} is damaged or incomplete ({error}); download it again"


def container(path):
    """``xz``, ``gzip``, ``zstd``, ``zip``, ``qcow2`` or ``raw``, by content."""
    with open(path, "rb") as handle:
        head = handle.read(8)
    return next((kind for magic, kind in MAGICS if head.startswith(magic)), "raw")


def human(size):
    if size >= 1 << 30:
        return f"{size / (1 << 30):.1f} GiB"
    return f"{size / (1 << 20):.0f} MiB"


# -- how large will it be -------------------------------------------------

def _number(data, at):
    """An xz variable length integer and the position after it."""
    value = shift = 0
    while True:
        byte = data[at]
        value |= (byte & 0x7F) << shift
        at, shift = at + 1, shift + 7
        if not byte & 0x80 or shift > 63:
            return value, at


def _xz_stream(handle, end):
    """``(unpacked bytes, start)`` of the xz stream that ends at ``end``."""
    handle.seek(end - 12)
    footer = handle.read(12)
    if footer[10:] != b"YZ":
        raise ValueError("no xz footer")
    index_size = (struct.unpack_from("<I", footer, 4)[0] + 1) * 4
    if index_size > 64 * CHUNK or index_size > end - 24:
        raise ValueError("bad xz index")
    handle.seek(end - 12 - index_size)
    index = handle.read(index_size)
    count, at = _number(index, 1)
    packed = unpacked = 0
    for _ in range(count):
        unpadded, at = _number(index, at)
        size, at = _number(index, at)
        packed, unpacked = packed + (unpadded + 3) // 4 * 4, unpacked + size
    return unpacked, end - 24 - index_size - packed


def _xz_size(path):
    total, end = 0, path.stat().st_size
    with open(path, "rb") as handle:
        while end > 0:
            handle.seek(end - 4)
            if handle.read(4) == bytes(4):  # stream padding
                end -= 4
                continue
            size, start = _xz_stream(handle, end)
            if not 0 <= start < end:
                raise ValueError("bad xz index")
            total, end = total + size, start
    return total


def _gzip_size(path):
    """The footer counts modulo 4 GiB; a disk is not smaller than its archive."""
    with open(path, "rb") as handle:
        handle.seek(-4, os.SEEK_END)
        size = struct.unpack("<I", handle.read(4))[0]
    while size < path.stat().st_size * 0.99:
        size += 1 << 32
    return size


def _qcow2_size(path):
    with open(path, "rb") as handle:
        return struct.unpack(">Q", handle.read(32)[24:])[0]


def _zip_member(archive):
    members = [m for m in archive.infolist() if not m.is_dir()]
    named = [m for m in members if m.filename.lower().endswith(IMAGE_SUFFIXES)]
    chosen = named or members
    if len(chosen) != 1:
        raise VmError(f"{archive.filename} must hold exactly one image, it holds "
                      f"{len(chosen)}; unpack it and pass the image you want")
    return chosen[0]


def unpacked_size(path):
    """The size of the disk inside ``path``, or ``None`` if it does not say."""
    path = Path(path)
    kind = container(path)
    try:
        if kind == "xz":
            return _xz_size(path)
        if kind == "gzip":
            return _gzip_size(path)
        if kind == "qcow2":
            return _qcow2_size(path)
        if kind == "zip":
            with zipfile.ZipFile(path) as archive:
                return _zip_member(archive).file_size
    except (ValueError, IndexError, OSError, struct.error, zipfile.BadZipFile) as error:
        raise VmError(DAMAGED.format(path=path, error=error)) from error
    return path.stat().st_size if kind == "raw" else None


def require_space(directory, needed, what):
    free = shutil.disk_usage(directory).free
    if needed + SPARE_BYTES > free:
        raise VmError(f"not enough disk space: {what} needs {human(needed + SPARE_BYTES)} "
                      f"in {directory}, only {human(free)} are free; free some space or "
                      "set LOBSTERVM_HOME to a larger drive")


# -- unpacking ------------------------------------------------------------

@contextmanager
def _zstd_stream(path):
    try:
        from compression import zstd  # Python 3.14
    except ImportError:
        zstd = None
    if zstd:
        with zstd.open(path, "rb") as stream:
            yield stream
        return
    tool = shutil.which("zstd")
    if not tool:
        raise VmError(f"{path} is zstd compressed: install the `zstd` program, or "
                      "unpack the file yourself and pass the .img")
    with subprocess.Popen([tool, "-dcq", "--", str(path)], stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as process:
        try:
            yield process.stdout
            if process.wait() != 0:
                raise OSError("zstd reported an error")
        finally:
            process.kill()


@contextmanager
def _stream(path, kind):
    """The unpacked bytes of ``path`` as a readable file."""
    if kind == "zstd":
        with _zstd_stream(path) as stream:
            yield stream
    elif kind == "zip":
        with zipfile.ZipFile(path) as archive, archive.open(_zip_member(archive)) as stream:
            yield stream
    else:
        opener = {"xz": lzma.open, "gzip": gzip.open}.get(kind, open)
        with opener(path, "rb") as stream:
            yield stream


class _SparseWriter:
    """Writes a file, leaving holes for zeros, and hashes what it stands for."""

    def __init__(self, handle):
        self.handle, self.size, self.digest = handle, 0, hashlib.sha256()

    def write(self, chunk):
        if chunk == ZEROS[:len(chunk)]:
            self.handle.seek(len(chunk), os.SEEK_CUR)
        else:
            self.handle.write(chunk)
        self.digest.update(chunk)
        self.size += len(chunk)

    def finish(self):
        """Pad to whole sectors and make sure it is on the disk."""
        if self.size % SECTOR:
            self.write(bytes(SECTOR - self.size % SECTOR))
        self.handle.truncate(self.size)
        self.handle.flush()
        os.fsync(self.handle.fileno())


#: The time left is told once there is this much to judge the speed by.
ETA_AFTER_S = 5.0


def time_left(seconds):
    if seconds < 60:
        return "less than a minute"
    minutes = round(seconds / 60 + 0.001)
    return f"{minutes} min" if minutes < 60 else f"{minutes // 60} h {minutes % 60} min"


class _Progress:
    """``unpacking: 40% (1.2 of 2.9 GiB), about 3 min left``, on one line."""

    def __init__(self, total, say):
        self.total, self.say, self.shown = total, say, -1
        self.began, self.width = time.monotonic(), 0
        self.live = say is None and sys.stdout.isatty()

    def update(self, done):
        if self.total:
            step = min(100, done * 100 // self.total)
            step -= step % (1 if self.live else 10)
            text = f"unpacking: {step}% ({human(done)} of {human(self.total)})"
            elapsed = time.monotonic() - self.began
            if elapsed >= ETA_AFTER_S and 0 < done < self.total:
                text += f", about {time_left(elapsed * (self.total - done) / done)} left"
        else:
            step = done >> 29
            text = f"unpacking: {human(done)}"
        if step == self.shown:
            return
        self.shown = step
        if self.say:
            self.say(text)
        elif self.live:
            print(f"\r{text:<{self.width}}", end="", flush=True)
            self.width = len(text)
        else:
            print(text, flush=True)

    def done(self):
        if self.live:
            print()


def _unpack(path, kind, target, say):
    """Unpack ``path`` into the new file ``target``; returns the writer."""
    progress = _Progress(unpacked_size(path), say)
    try:
        with _stream(path, kind) as stream, open(target, "xb") as out:
            writer = _SparseWriter(out)
            while chunk := stream.read(CHUNK):
                writer.write(chunk)
                progress.update(writer.size)
            writer.finish()
    except (EOFError, lzma.LZMAError, zlib.error, gzip.BadGzipFile, zipfile.BadZipFile,
            NotImplementedError, RuntimeError) as error:
        if isinstance(error, VmError):
            raise
        raise VmError(DAMAGED.format(path=path, error=error)) from error
    finally:
        progress.done()
    return writer


def _flatten_qcow2(source, target, say):
    """Convert our copy of a qcow2 image to raw, if it names no other file."""
    try:
        open_disk(source, "qcow2").close()  # refuses backing and data files
    except FirmwareError as error:
        raise VmError(str(error)) from error
    (say or print)("converting the qcow2 image to a raw one")
    run_qemu_img(["convert", "-f", "qcow2", "-O", "raw", str(source), str(target)])


def _digest(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _build(source, parts, say):
    """Turn ``source`` into a raw image in one of ``parts``; ``(path, sha256)``."""
    first, second = parts
    kind = container(source)
    if kind == "qcow2":
        _flatten_qcow2(source, second, say)
        return second, _digest(second)
    writer = _unpack(source, kind, first, say)
    if container(first) != "qcow2":
        return first, writer.digest.hexdigest()
    _flatten_qcow2(first, second, say)
    return second, _digest(second)


def _require_bootable(path, source):
    try:
        plan_boot(path, fmt="raw")
    except FirmwareError as error:
        reason = str(error).replace(str(path), "the image")
        raise VmError(f"{source} is not a Raspberry Pi 5 image that can boot: {reason}. "
                      "Download the 64-bit image for the Raspberry Pi 5.") from error


# -- the managed directory ------------------------------------------------

def _allow_change(path):
    """Windows neither replaces nor deletes a read-only file; only for our own."""
    if path.is_file() and not path.is_symlink():
        os.chmod(path, 0o600)


def _remove(path):
    _allow_change(path)
    path.unlink(missing_ok=True)


def _remove_stale(base_root):
    """Delete the partial files of imports whose process is gone."""
    for part in base_root.glob(PART_PREFIX + "*"):
        owner = part.name[len(PART_PREFIX):].split("-")[0]
        if not (owner.isdigit() and procctl.is_alive(int(owner))):
            _remove(part)


def read_record(image):
    try:
        return json.loads(Path(image).with_suffix(".json").read_text())
    except (OSError, ValueError):
        return {}


def _source_key(source):
    status = source.stat()
    return {"source_path": str(source.resolve()), "source_size": status.st_size,
            "source_mtime_ns": status.st_mtime_ns}


def _cached(source, base_root):
    key = _source_key(source)
    for record_path in base_root.glob("*.json"):
        image = record_path.with_suffix(".img")
        record = read_record(image)
        if all(record.get(name) == value for name, value in key.items()) \
                and image.is_file() and image.stat().st_size == record.get("size"):
            return image
    return None


def _publish(built, sha256, source, base_root):
    image = base_root / f"{sha256[:SHA_CHARS]}.img"
    record = {"sha256": sha256, "size": built.stat().st_size, "source": source.name,
              **_source_key(source)}
    if not image.is_file() or image.stat().st_size != record["size"]:
        _allow_change(image)  # a damaged earlier import
        os.replace(built, image)
        os.chmod(image, 0o444)
    image.with_suffix(".json").write_text(json.dumps(record, indent=2) + "\n")
    return image


def check_space(source, base_root):
    """Refuse an import that cannot fit, before anything else is asked or done."""
    source, base_root = Path(source), Path(base_root)
    if not source.exists():
        raise VmError(f"no such image file: {source}")
    base_root.mkdir(parents=True, exist_ok=True)
    size = unpacked_size(source)
    if size and not _cached(source, base_root):
        require_space(base_root, size, f"unpacking {source.name}")
    return size


def import_image(source, base_root, say=None):
    """The base image made from ``source``, unpacking it unless that was done.

    ``say`` receives progress lines; by default they are printed.
    """
    source, base_root = Path(source), Path(base_root)
    if not source.exists():
        raise VmError(f"no such image file: {source}")
    base_root.mkdir(parents=True, exist_ok=True)
    _remove_stale(base_root)
    cached = _cached(source, base_root)
    if cached:
        (say or print)(f"{source.name} was imported before; using that copy")
        return cached
    size = unpacked_size(source)
    if size:
        require_space(base_root, size, f"unpacking {source.name}")
    parts = [base_root / f"{PART_PREFIX}{os.getpid()}-{uuid.uuid4().hex}.part"
             for _ in range(2)]
    try:
        built, sha256 = _build(source, parts, say)
        _require_bootable(built, source)
        return _publish(built, sha256, source, base_root)
    except OSError as error:
        raise VmError(f"cannot import {source}: {error}") from error
    finally:
        for part in parts:
            _remove(part)
