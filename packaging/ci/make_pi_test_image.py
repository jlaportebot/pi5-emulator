#!/usr/bin/env python3
"""Make a tiny Raspberry Pi 5 image for the smoke test.

    python3 packaging/ci/make_pi_test_image.py --out pi-test.img

The stock Raspberry Pi kernel package, a busybox initramfs, a FAT boot
partition and an ext4 root partition. It boots to a serial login prompt
(``root``, no password) and powers off with ``sudo poweroff``. Linux only:
needs sfdisk, mkfs.vfat, mcopy, mke2fs, cpio and dpkg-deb; no root.
"""
import argparse
import gzip
import os
import re
import shutil
import subprocess
import tempfile
import urllib.request
from pathlib import Path

PI_ARCHIVE = "http://archive.raspberrypi.com/debian"
DEBIAN_ARCHIVE = "http://deb.debian.org/debian"
SUITE = "trixie"
KERNEL_META = "linux-image-rpi-2712"
BUSYBOX = "busybox-static"
DTB = "bcm2712-rpi-5-b.dtb"
MIB = 1 << 20
SECTOR = 512
BOOT_START_MIB, BOOT_MIB, ROOT_MIB = 4, 124, 64
APPLETS = ("sh", "mount", "hostname", "getty", "login", "poweroff", "uname", "cat", "ls",
           "switch_root", "sleep", "mkdir")

INITRAMFS_INIT = """#!/bin/busybox sh
/bin/busybox mount -t devtmpfs dev /dev
n=0
until /bin/busybox mount -t ext4 /dev/mmcblk0p2 /newroot; do
    n=$((n + 1)); [ $n -lt 120 ] || /bin/busybox sh; /bin/busybox sleep 1
done
/bin/busybox mount --move /dev /newroot/dev
exec /bin/busybox switch_root /newroot /sbin/init
"""
INITTAB = """::sysinit:/bin/mount -t proc proc /proc
::sysinit:/bin/hostname pitest
console::respawn:/bin/getty 115200 console
::shutdown:/bin/mount -o remount,ro /
"""


def fetch(url, target):
    with urllib.request.urlopen(url, timeout=300) as response, open(target, "wb") as out:
        shutil.copyfileobj(response, out)


def package_index(archive, work):
    """``{package: fields}`` of the archive's arm64 index."""
    target = work / "Packages.gz"
    fetch(f"{archive}/dists/{SUITE}/main/binary-arm64/Packages.gz", target)
    index = {}
    for stanza in gzip.decompress(target.read_bytes()).decode().split("\n\n"):
        fields = dict(re.findall(r"^([A-Za-z-]+): (.*)$", stanza, re.MULTILINE))
        if "Package" in fields:
            index[fields["Package"]] = fields
    return index


def unpack(archive, index, name, work):
    """Download the package ``name`` and return the directory of its files."""
    deb, tree = work / f"{name}.deb", work / name
    fetch(f"{archive}/{index[name]['Filename']}", deb)
    subprocess.run(["dpkg-deb", "-x", str(deb), str(tree)], check=True)
    print(f"{name} {index[name]['Version']}")
    return tree


def kernel_tree(work):
    index = package_index(PI_ARCHIVE, work)
    image = re.search(r"linux-image-[0-9][a-z0-9.+-]*", index[KERNEL_META]["Depends"]).group(0)
    return unpack(PI_ARCHIVE, index, image, work)


def busybox_binary(work):
    index = package_index(DEBIAN_ARCHIVE, work)
    tree = unpack(DEBIAN_ARCHIVE, index, BUSYBOX, work)
    return next(tree.rglob("busybox"))


def make_initramfs(busybox, work):
    tree = work / "initramfs"
    for directory in ("bin", "dev", "newroot"):
        (tree / directory).mkdir(parents=True)
    shutil.copy(busybox, tree / "bin" / "busybox")
    (tree / "init").write_text(INITRAMFS_INIT)
    for path in (tree / "bin" / "busybox", tree / "init"):
        path.chmod(0o755)
    names = "".join(f"{p.relative_to(tree)}\n" for p in sorted(tree.rglob("*")))
    cpio = subprocess.run(["cpio", "-o", "-H", "newc", "-R", "0:0", "--quiet"], cwd=tree,
                          input=names.encode(), capture_output=True, check=True)
    return gzip.compress(cpio.stdout, mtime=0)


def make_root(busybox, work):
    tree = work / "root"
    for directory in ("bin", "sbin", "dev", "proc", "etc", "root", "usr/bin"):
        (tree / directory).mkdir(parents=True)
    shutil.copy(busybox, tree / "bin" / "busybox")
    for applet in APPLETS:
        os.symlink("busybox", tree / "bin" / applet)
    os.symlink("../bin/busybox", tree / "sbin" / "init")
    (tree / "etc" / "inittab").write_text(INITTAB)
    (tree / "etc" / "passwd").write_text("root::0:0:root:/root:/bin/sh\n")
    (tree / "etc" / "group").write_text("root:x:0:\n")
    (tree / "usr" / "bin" / "sudo").write_text('#!/bin/sh\nexec "$@"\n')
    for path in (tree / "bin" / "busybox", tree / "usr" / "bin" / "sudo"):
        path.chmod(0o755)
    return tree


def boot_files(kernel, busybox, work):
    files = work / "boot"
    files.mkdir()
    shutil.copy(next(kernel.rglob("vmlinuz-*")), files / "kernel_2712.img")
    shutil.copy(next(kernel.rglob(DTB)), files / DTB)
    (files / "initramfs_2712").write_bytes(make_initramfs(busybox, work))
    (files / "config.txt").write_text("arm_64bit=1\nauto_initramfs=1\n")
    (files / "cmdline.txt").write_text("console=serial0,115200 root=/dev/mmcblk0p2 panic=10\n")
    return files


def make_image(out, files, root, work):
    fat, ext4 = work / "boot.fat", work / "root.ext4"
    for path, size in ((fat, BOOT_MIB), (ext4, ROOT_MIB)):
        with open(path, "wb") as handle:
            handle.truncate(size * MIB)
    subprocess.run(["mkfs.vfat", "-F", "32", "-n", "bootfs", str(fat)], check=True)
    subprocess.run(["mcopy", "-i", str(fat), *map(str, sorted(files.iterdir())), "::"],
                   check=True)
    subprocess.run(["mke2fs", "-q", "-t", "ext4", "-L", "rootfs", "-E", "root_owner=0:0",
                    "-d", str(root), str(ext4)], check=True)
    start = BOOT_START_MIB * MIB // SECTOR
    boot, data = BOOT_MIB * MIB // SECTOR, ROOT_MIB * MIB // SECTOR
    with open(out, "wb") as image:
        image.truncate((BOOT_START_MIB + BOOT_MIB + ROOT_MIB) * MIB)
    table = f"label: dos\n{start},{boot},c\n{start + boot},{data},83\n"
    subprocess.run(["sfdisk", "--quiet", str(out)], input=table.encode(), check=True)
    with open(out, "r+b") as image:
        for offset, part in ((start, fat), (start + boot, ext4)):
            image.seek(offset * SECTOR)
            image.write(part.read_bytes())


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory(dir=args.out.resolve().parent) as temporary:
        work = Path(temporary)
        busybox = busybox_binary(work)
        files = boot_files(kernel_tree(work), busybox, work)
        make_image(args.out, files, make_root(busybox, work), work)
    print(f"wrote {args.out} ({args.out.stat().st_size // MIB} MiB)")


if __name__ == "__main__":
    main()
