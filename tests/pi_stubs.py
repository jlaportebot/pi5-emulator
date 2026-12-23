"""A small Raspberry Pi style disk image, built in memory."""
from fw_stubs import FatBuilder, mbr_disk
from test_fw_boot import files

ISSUE = b"Raspberry Pi reference 2026-12-18\n"
USER_DATA = b"#cloud-config\n# all commented\n"


def pi_image(issue=ISSUE, user_data=USER_DATA, bits=16, config=None):
    """An MBR disk with a bootable FAT partition; ``None`` leaves a file out."""
    content = files()
    if config is not None:
        content["config.txt"] = config
    for name, data in (("issue.txt", issue), ("user-data", user_data)):
        if data is not None:
            content[name] = data
    builder = FatBuilder(bits)
    for path, data in content.items():
        builder.add(path, data)
    return mbr_disk(builder.build())
