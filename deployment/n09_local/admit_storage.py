"""Create a root-owned immutable-by-runtime admission for a fresh empty ext4 root."""

import json
import os
import stat
from pathlib import Path

from activity.storage import DEV_ADMISSION, DEV_ROOT, _local_mount, _trusted_parents


def admit():
    if os.geteuid() != 0:
        raise RuntimeError("Administrator required")
    _trusted_parents(DEV_ROOT)
    _trusted_parents(DEV_ADMISSION)
    _local_mount(DEV_ROOT)
    if DEV_ROOT.resolve(strict=True) != DEV_ROOT or any(DEV_ROOT.iterdir()):
        raise RuntimeError("Only a new empty canonical directory may be admitted")
    info = DEV_ROOT.lstat()
    if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700:
        raise RuntimeError("Unexpected root permissions")
    fd = os.open(DEV_ADMISSION, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o444)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump([info.st_dev, info.st_ino], stream)
        stream.flush()
        os.fchmod(stream.fileno(), 0o444)
        os.fsync(stream.fileno())
    # No automatic re-admission on restart or after a restore.
    fd = os.open(Path(DEV_ADMISSION).parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


if __name__ == "__main__":
    admit()
