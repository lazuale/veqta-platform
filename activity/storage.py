"""S03 local synthetic resource only; no SMB admission or fallback."""

import hashlib
import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

PATH_PATTERN = (
    r"^d-[0-9]+/[0-9]{4}(/(0[1-9]|1[0-2]))?/k-[0-9]+/[0-9a-f]{32}(\.[a-z0-9]{1,10})?$"
)


class StorageUnknown(RuntimeError):
    """Preserve reservation, private stage and any final object; reconcile same token."""


def measure(stream):
    digest = hashlib.sha256()
    size = 0
    while chunk := stream.read(1024 * 1024):
        digest.update(chunk)
        size += len(chunk)
    return size, digest.hexdigest()


class LocalStorage:
    def __init__(self, root):
        if os.environ.get("VEQTA_ENV") != "clean-ci":
            raise StorageUnknown("local synthetic storage is not admitted")
        self.root = Path(root)
        if not self.root.is_absolute() or self.root.resolve(strict=True) != self.root:
            raise StorageUnknown("untrusted root")
        with self._root(initial=True) as fd:
            s = os.fstat(fd)
            self.namespace = [s.st_dev, s.st_ino]

    @contextmanager
    def _root(self, *, initial=False):
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            s = os.fstat(fd)
            if s.st_uid != os.geteuid() or stat.S_IMODE(s.st_mode) != 0o700:
                raise StorageUnknown("untrusted root")
            if not initial and [s.st_dev, s.st_ino] != self.namespace:
                raise StorageUnknown("resource identity changed")
            yield fd
        finally:
            os.close(fd)

    @contextmanager
    def _parent(self, parts, *, create=False):
        with self._root() as root:
            fd = os.dup(root)
            try:
                for part in parts:
                    if create:
                        try:
                            os.mkdir(part, 0o700, dir_fd=fd)
                        except FileExistsError:
                            pass
                        os.fsync(fd)
                    nxt = os.open(
                        part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd
                    )
                    os.close(fd)
                    fd = nxt
                    s = os.fstat(fd)
                    if (
                        s.st_dev != self.namespace[0]
                        or s.st_uid != os.geteuid()
                        or stat.S_IMODE(s.st_mode) != 0o700
                    ):
                        raise StorageUnknown("untrusted directory")
                yield fd
            finally:
                os.close(fd)

    def verify_root(self):
        try:
            with self._root():
                pass
        except OSError as exc:
            raise StorageUnknown("resource unavailable") from exc

    def _read(self, parent, name, size, sha):
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            s = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(s.st_mode)
                or s.st_uid != os.geteuid()
                or stat.S_IMODE(s.st_mode) != 0o400
            ):
                raise StorageUnknown("untrusted object")
            if s.st_dev != self.namespace[0] or measure(stream) != (size, sha):
                raise StorageUnknown("byte proof failed")
            os.fsync(stream.fileno())
            return {
                "version": 1,
                "namespace": self.namespace,
                "object": [s.st_dev, s.st_ino],
            }

    def seal(self, token, stream, size, sha):
        key = uuid4().hex
        try:
            with self._parent(["stage", token.hex], create=True) as parent:
                fd = os.open(
                    key,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=parent,
                )
                with os.fdopen(fd, "wb") as target:
                    while chunk := stream.read(1024 * 1024):
                        target.write(chunk)
                    target.flush()
                    os.fchmod(target.fileno(), 0o400)
                    os.fsync(target.fileno())
                os.fsync(parent)
                identity = self._read(parent, key, size, sha)
            return key, identity
        except OSError as exc:
            raise StorageUnknown("seal uncertain") from exc

    def publish(self, token, key, identity, path, size, sha):
        if (
            not re.fullmatch(r"[a-z0-9-]{1,64}", key)
            or not re.fullmatch(PATH_PATTERN, path)
            or len(path) > 240
        ):
            raise StorageUnknown("invalid bound locator")
        try:
            parts = path.split("/")
            with (
                self._parent(["stage", token.hex]) as source,
                self._parent(parts[:-1], create=True) as target,
            ):
                if self._read(source, key, size, sha) != identity:
                    raise StorageUnknown("bound stage identity mismatch")
                try:
                    os.link(
                        key,
                        parts[-1],
                        src_dir_fd=source,
                        dst_dir_fd=target,
                        follow_symlinks=False,
                    )
                except OSError:
                    # An error is not proof of absence. Require positive identity anyway.
                    pass
                if self._read(target, parts[-1], size, sha) != identity:
                    raise StorageUnknown("foreign target")
                os.fsync(target)
                if self._read(source, key, size, sha) != identity:
                    raise StorageUnknown("stage changed")
                return {
                    "stage_key": key,
                    "stage_identity": identity,
                    "relative_path": path,
                    "size_bytes": size,
                    "sha256": sha,
                }
        except OSError as exc:
            raise StorageUnknown("publication uncertain") from exc

    @contextmanager
    def open_confirmed(self, path, size, sha, identity):
        """Read the very descriptor whose provenance and bytes are checked."""
        if (
            not isinstance(path, str)
            or not re.fullmatch(PATH_PATTERN, path)
            or len(path) > 240
        ):
            raise StorageUnknown("invalid bound locator")
        try:
            parts = path.split("/")
            with self._parent(parts[:-1]) as parent:
                fd = os.open(
                    parts[-1],
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=parent,
                )
                with os.fdopen(fd, "rb") as stream:
                    s = os.fstat(stream.fileno())
                    actual = {
                        "version": 1,
                        "namespace": self.namespace,
                        "object": [s.st_dev, s.st_ino],
                    }
                    if (
                        actual != identity
                        or not stat.S_ISREG(s.st_mode)
                        or s.st_uid != os.geteuid()
                        or stat.S_IMODE(s.st_mode) != 0o400
                        or measure(stream) != (size, sha)
                    ):
                        raise StorageUnknown("confirmed byte proof failed")
                    stream.seek(0)
                    yield stream
        except OSError as exc:
            raise StorageUnknown("confirmed original unavailable") from exc
