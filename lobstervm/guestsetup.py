"""First-boot settings of an image: account, host name, SSH.

Only what the distributions document is used:

* Raspberry Pi OS: ``userconf.txt`` (``user:hash``) and an empty ``ssh`` file on
  the boot partition,
  https://www.raspberrypi.com/documentation/computers/configuration.html; a
  host name only if the image also runs cloud-init (Trixie and later).
* cloud-init images: ``user-data`` on the boot partition (NoCloud),
  https://cloudinit.readthedocs.io/en/latest/reference/datasources/nocloud.html

Settings are written into the VM's own qcow2 overlay, never into the base.
"""
import contextlib
import re
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path

from .config import VmError, run_qemu_img
from .firmware import FirmwareError
from .firmware.blockio import open_disk
from .firmware.fatwrite import add_file, remove_file
from .firmware.partitions import boot_volume
from .sha512crypt import sha512_crypt

PIOS, CLOUD_INIT, NONE = "pios", "cloud-init", "none"
USER_PATTERN = re.compile(r"[a-z][a-z0-9_-]{0,30}")
HOSTNAME_PATTERN = re.compile(r"[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
RESERVED_USERS = ("root", "daemon", "bin", "sys", "nobody", "sync")
ISSUE_PIOS = "Raspberry Pi reference"
BLOCK = 64 << 10  # one qcow2 cluster
MAX_TEXT = 64 << 10
#: The disk as it was, while the boot partition is being changed.
EDIT_SNAPSHOT = "lobstervm-before-edit"
#: In the VM's folder while its boot partition holds a password hash we wrote.
HASH_MARKER = "remove-password"
OUR_HASH_LINE = re.compile(r'^    passwd: "\$6\$[^"\n]*"\n', re.MULTILINE)
BOUNDARY = "==lobstervm-user-data=="
#: cloud-init: the image's part adds to ours; where both set a value, ours stays.
#: https://cloudinit.readthedocs.io/en/latest/reference/merging.html
MERGE_TYPE = "dict(no_replace,recurse_list)+list(append)+str()"
SCRIPT_TYPES = (("#!", "x-shellscript"), ("#include", "x-include-url"))


@dataclass(frozen=True)
class GuestInfo:
    method: str
    takes_hostname: bool
    distribution: str
    #: What the image's own ``user-data`` holds.
    user_data: str = ""


@dataclass(frozen=True)
class Settings:
    user: str = ""
    password: str = ""
    hostname: str = ""
    ssh: bool = False

    def __bool__(self):
        return bool(self.user or self.hostname or self.ssh)

    def validate(self):
        if self.user:
            validate_user(self.user)
            if not self.password or any(c in self.password for c in "\r\n\0"):
                raise VmError("the password must be one non-empty line")
        if self.hostname and not HOSTNAME_PATTERN.fullmatch(self.hostname):
            raise VmError(f"invalid host name {self.hostname!r} "
                          "(letters, digits and -, at most 63)")


def validate_user(user):
    if not USER_PATTERN.fullmatch(user) or user in RESERVED_USERS:
        raise VmError(f"invalid user name {user!r}: start with a small letter, then small "
                      "letters, digits, - or _ (and not root)")


def _text(volume, name):
    if not volume.exists(name):
        return ""
    return volume.read(name, MAX_TEXT).decode("utf-8", "replace")


def detect(image):
    """What the raw base image ``image`` is and which settings it takes."""
    try:
        disk = open_disk(image, "raw")
        try:
            volume = boot_volume(disk)
            issue = _text(volume, "issue.txt")
            user_data = _text(volume, "user-data")
            cloud = user_data.startswith("#cloud-config")
        finally:
            disk.close()
    except FirmwareError as error:
        raise VmError(str(error)) from error
    if issue.startswith(ISSUE_PIOS):
        return GuestInfo(PIOS, cloud, issue.splitlines()[0], user_data)
    if cloud:
        return GuestInfo(CLOUD_INIT, True, "a cloud-init image", user_data)
    return GuestInfo(NONE, False, "an image without a known first-boot method")


def _cloud_config(settings, keep_default=False):
    """``keep_default``: a ``users`` list replaces cloud-init's own, so name its account."""
    lines = ["#cloud-config"]
    if settings.hostname:
        lines += [f"hostname: {settings.hostname}", "manage_etc_hosts: true"]
    if settings.user:
        lines += ["users:"] + (["  - default"] if keep_default else [])
        lines += [f"  - name: {settings.user}", "    groups: [sudo]",
                  "    shell: /bin/bash", "    lock_passwd: false",
                  f'    passwd: "{sha512_crypt(settings.password)}"',
                  '    sudo: "ALL=(ALL:ALL) ALL"']
        if settings.ssh:  # otherwise the image's own choice stands
            lines.append("ssh_pwauth: true")
    return ("\n".join(lines) + "\n").encode()


def own_account(info):
    """Whether the image comes with an account: True, False, or None if unknown."""
    if info.method == PIOS:
        return False  # Raspberry Pi OS has had none since April 2022
    return True if re.search(r"^users:", info.user_data, re.MULTILINE) else None


def usable(info, settings):
    """``(what of the settings the image takes, what to tell about the rest)``."""
    if info.method == NONE and settings:
        given = [name for name, value in (("the account", settings.user),
                 ("--hostname", settings.hostname), ("--ssh", settings.ssh)) if value]
        listed = given[0] if len(given) == 1 else f"{', '.join(given[:-1])} and {given[-1]}"
        return Settings(), [f"this image takes no first-boot settings, so {listed} "
                            f"{'is' if len(given) == 1 and given[0] != '--ssh' else 'are'} "
                            "not used; log in with the account its maker documents"]
    if settings.hostname and not info.takes_hostname:
        return replace(settings, hostname=""), [
            "this image cannot take a host name at first boot, so --hostname is not used; "
            "set it inside the VM with `sudo hostnamectl`"]
    return settings, []


def _has_content(user_data):
    """Whether cloud-init would do anything with ``user_data``."""
    if user_data.startswith(tuple(mark for mark, _ in SCRIPT_TYPES)):
        return True
    lines = (line.strip() for line in user_data.splitlines())
    return any(line and not line.startswith("#") for line in lines)


def _as_part(user_data):
    """The image's ``user-data`` as one part of a MIME message."""
    if user_data.startswith(("Content-Type:", "MIME-Version:")):
        return user_data  # already a message: cloud-init reads nested ones
    subtype = next((kind for mark, kind in SCRIPT_TYPES if user_data.startswith(mark)),
                   "cloud-config")
    return (f'Content-Type: text/{subtype}; charset="utf-8"\n'
            f"Merge-Type: {MERGE_TYPE}\n\n{user_data}")


def _merged(existing, ours):
    """``ours`` alone, or with the image's own ``user-data`` as cloud-init merges it."""
    if not _has_content(existing):
        return ours
    if BOUNDARY in existing:
        raise VmError("cannot add settings to this image's user-data; use --no-setup")
    parts = [f'Content-Type: text/cloud-config; charset="utf-8"\n\n{ours.decode()}',
             _as_part(existing)]
    body = "".join(f"--{BOUNDARY}\n{part.rstrip()}\n" for part in parts)
    return (f'Content-Type: multipart/mixed; boundary="{BOUNDARY}"\n'
            f"MIME-Version: 1.0\n\n{body}--{BOUNDARY}--\n").encode()


def settings_files(info, settings):
    """``{file name: content}`` for the boot partition; refuses what cannot be done."""
    settings.validate()
    if not settings:
        return {}
    if info.method == NONE:
        raise VmError("this image takes no first-boot settings; create the VM without "
                      "--user, --hostname and --ssh and log in with the account its "
                      "maker documents")
    if settings.hostname and not info.takes_hostname:
        raise VmError("this image cannot take a hostname at first boot; leave out "
                      "--hostname and set it inside the VM with `sudo hostnamectl`")
    if info.method == CLOUD_INIT:
        keep_default = not re.search(r"^users:", info.user_data, re.MULTILINE)
        return {"user-data": _merged(info.user_data,
                                     _cloud_config(settings, keep_default))}
    files = {}
    if settings.user:
        files["userconf.txt"] = f"{settings.user}:{sha512_crypt(settings.password)}\n".encode()
    if settings.ssh:
        files["ssh"] = b""
    if settings.hostname:
        files["user-data"] = _merged(info.user_data,
                                     _cloud_config(Settings(hostname=settings.hostname)))
    return files


class _Patched:
    """A disk with writes held in memory: what was read plus what changed."""

    def __init__(self, disk):
        self.disk, self.path, self.size = disk, disk.path, disk.size
        self.blocks = {}

    def _block(self, index):
        if index not in self.blocks:
            start = index * BLOCK
            self.blocks[index] = bytearray(
                self.disk.read(start, min(BLOCK, self.size - start)))
        return self.blocks[index]

    def read(self, offset, length):
        out = bytearray()
        while len(out) < length:
            index, at = divmod(offset + len(out), BLOCK)
            step = min(length - len(out), BLOCK - at)
            held = self.blocks.get(index)
            piece = held[at:at + step] if held is not None \
                else self.disk.read(offset + len(out), step)
            out += piece
        return bytes(out)


class _Handle:
    """The writing side of a :class:`_Patched` disk, shaped like a file."""

    def __init__(self, patched):
        self.patched, self.position = patched, 0

    def seek(self, position):
        self.position = position

    def read(self, length):
        data = self.patched.read(self.position, length)
        self.position += length
        return data

    def write(self, data):
        done = 0
        while done < len(data):
            index, at = divmod(self.position, BLOCK)
            step = min(len(data) - done, BLOCK - at)
            self.patched._block(index)[at:at + step] = data[done:done + step]
            done, self.position = done + step, self.position + step


def _option(path):
    return str(path).replace(",", ",,")


def _store(overlay, changed):
    """Write ``[(block, data)]`` into the overlay, all of them or none.

    A FAT half written (the host's disk filled up) would not boot, so a qcow2
    snapshot holds the disk as it was until every block is in.
    """
    if not changed:
        return
    run_qemu_img(["snapshot", "-c", EDIT_SNAPSHOT, str(overlay)])
    try:
        _write_blocks(overlay, changed)
    except BaseException:
        # If even this fails the snapshot stays, with the disk as it was.
        run_qemu_img(["snapshot", "-a", EDIT_SNAPSHOT, str(overlay)])
        run_qemu_img(["snapshot", "-d", EDIT_SNAPSHOT, str(overlay)])
        raise
    run_qemu_img(["snapshot", "-d", EDIT_SNAPSHOT, str(overlay)])


def _write_blocks(overlay, changed):
    with tempfile.TemporaryDirectory(dir=Path(overlay).parent) as work:
        chunk = Path(work) / "chunk"
        for index, data in changed:
            chunk.write_bytes(data)
            window = (f"driver=raw,offset={index * BLOCK},size={len(data)},"
                      "file.driver=qcow2,file.file.driver=file,"
                      f"file.file.filename={_option(overlay)}")
            run_qemu_img(["convert", "-n", "-f", "raw", "--target-image-opts",
                          str(chunk), window])


@contextlib.contextmanager
def _editing(overlay, base):
    """The boot partition of the VM disk, for changes written at the end."""
    disk = open_disk(overlay, "qcow2", base)
    try:
        patched = _Patched(disk)
        yield patched
        changed = [(index, bytes(data)) for index, data in sorted(patched.blocks.items())
                   if data != disk.read(index * BLOCK, len(data))]
    finally:
        disk.close()
    _store(overlay, changed)


def write_files(overlay, base, files):
    """Put ``files`` on the boot partition of the VM disk ``overlay``."""
    if not files:
        return
    try:
        with _editing(overlay, base) as patched:
            for name, data in files.items():
                add_file(patched, _Handle(patched), name, data)
    except FirmwareError as error:
        raise VmError(f"cannot write the first-boot settings: {error}") from error


def has_password(overlay, base):
    """Whether a password hash we wrote may still be on the boot partition."""
    try:
        disk = open_disk(overlay, "qcow2", base)
        try:
            volume = boot_volume(disk)
            return "$6$" in _text(volume, "userconf.txt") \
                or bool(OUR_HASH_LINE.search(_text(volume, "user-data")))
        finally:
            disk.close()
    except FirmwareError:
        return True


def remove_password(overlay, base):
    """Take the password hashes we wrote off the boot partition."""
    try:
        with _editing(overlay, base) as patched:
            volume = boot_volume(patched)
            if "$6$" in _text(volume, "userconf.txt"):
                remove_file(patched, _Handle(patched), "userconf.txt")
            user_data = _text(volume, "user-data")
            cleaned = OUR_HASH_LINE.sub("", user_data, count=1)  # ours comes first
            if cleaned != user_data:
                add_file(patched, _Handle(patched), "user-data", cleaned.encode())
    except FirmwareError as error:
        raise VmError(str(error)) from error
