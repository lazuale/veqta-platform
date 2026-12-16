"""Filesystem operations for a private staging directory and a service-owned archive."""

import hashlib
import os
import re
import stat
import unicodedata
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError

DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
INVALID_COMPONENT = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
RESERVED = re.compile(
    r"^(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³]|CONIN\$|CONOUT\$)$", re.IGNORECASE,
)
MAX_PATH_UNITS = 220
CHUNK_SIZE = 1024 * 1024


class ArchiveError(Exception):
    pass


class ArchiveCollision(ArchiveError):
    pass


def windows_units(text):
    return len(text.encode("utf-16-le")) // 2


def archive_parts(path):
    parts = path.split("/")
    if windows_units(path) > MAX_PATH_UNITS or any(
        not part or part != unicodedata.normalize("NFC", part)
        or part.endswith((".", " ")) or INVALID_COMPONENT.search(part)
        or RESERVED.fullmatch(part.split(".")[0].rstrip())
        for part in parts
    ):
        raise ArchiveError("Недопустимый архивный путь.")
    return parts


def safe_component(value):
    text = INVALID_COMPONENT.sub("_", unicodedata.normalize("NFC", value)).strip(" .")
    if RESERVED.fullmatch(text.split(".")[0].rstrip()):
        return f"_{text}"
    return text


def archive_folders(data, classifiers, date):
    organization = classifiers["organizations"]
    if len(organization) == 1:
        belonging = f"org-{organization[0].code}"
    else:
        belonging = "multi" if organization else "general"
    start = data["period_start"] or data["document_date"] or date
    end = data["period_end"] or start
    folders = [safe_component(classifiers["direction"][0].code), belonging, f"{end.year:04d}"]
    if (start.year, start.month) == (end.year, end.month):
        folders.append(f"{start.month:02d}")
    return folders, start, end


def archive_path(key, data, classifiers, date):
    organization = classifiers["organizations"]
    folders, start, end = archive_folders(data, classifiers, date)
    period = ""
    if data["period_start"]:
        period = f"{start:%Y%m%d}" if start == end else f"{start:%Y%m%d}-{end:%Y%m%d}"
    suffix = Path(data["original_filename"]).suffix
    extension = safe_component(suffix)
    extension = f".{extension}" if extension else ""
    stem = safe_component("_".join(filter(None, (
        str(classifiers["document_type"][0]), data["subject"],
        str(organization[0]) if len(organization) == 1 else "",
        str(classifiers["sites"][0]) if len(classifiers["sites"]) == 1 else "",
        period, data["number"],
    ))))
    directory = "/".join(folders)
    tail = f"_{key.hex}{extension}"
    budget = MAX_PATH_UNITS - windows_units(f"{directory}/{tail}")
    if budget < 1:
        raise ValidationError("Расширение файла слишком длинное для архивного пути.")
    # Slice in Windows path units without leaving an unpaired surrogate.
    stem = stem.encode("utf-16-le")[:2 * budget].decode("utf-16-le", errors="ignore")
    result = f"{directory}/{safe_component(stem)}{tail}"
    archive_parts(result)
    return result


@contextmanager
def directory(parts, *, parent=None, create=False):
    fd = os.open("/", DIR_FLAGS) if parent is None else os.dup(parent)
    try:
        device = os.fstat(fd).st_dev if parent is not None else None
        for part in parts:
            if create:
                with suppress(FileExistsError):
                    os.mkdir(part, mode=0o750, dir_fd=fd)
                os.fsync(fd)
            child = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
            if device is not None and os.fstat(fd).st_dev != device:
                raise ArchiveError("Архивный путь выходит за пределы файловой системы архива.")
        yield fd
    finally:
        os.close(fd)


def configured_root(value):
    root = Path(value) if value else Path()
    if not root.is_absolute() or ".." in root.parts or root.anchor != "/" or root == Path("/"):
        raise ArchiveError("Архивное хранилище не настроено.")
    return root


@contextmanager
def archive_directory():
    root = configured_root(settings.ARCHIVE_ROOT)
    with directory(root.parts[1:]) as fd:
        yield fd


@contextmanager
def storage_roots():
    archive = configured_root(settings.ARCHIVE_ROOT)
    staging = configured_root(settings.ARCHIVE_STAGING_ROOT)
    if staging.is_relative_to(archive) or archive.is_relative_to(staging):
        raise ArchiveError("Архив и временный каталог должны быть разделены.")
    with archive_directory() as archive_fd, directory(staging.parts[1:]) as staging_fd:
        info = os.fstat(staging_fd)
        archive_info = os.fstat(archive_fd)
        if (
            info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700
            or os.path.samestat(info, archive_info)
        ):
            raise ArchiveError("Временный каталог должен принадлежать службе и иметь режим 0700.")
        if info.st_dev != archive_info.st_dev:
            raise ArchiveError("Архив и временный каталог должны находиться на одном ресурсе.")
        yield archive_fd, staging_fd


def open_regular(parent, name):
    fd = os.open(name, FILE_FLAGS, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_ino == 0:
            raise ArchiveError("Невозможно подтвердить идентичность файла в хранилище.")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def assert_identity(parent, name, stream):
    named = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if not os.path.samestat(named, os.fstat(stream.fileno())):
        raise ArchiveError("Файл в хранилище изменился во время операции.")


def verify(stream, size, sha256):
    if os.fstat(stream.fileno()).st_size != size:
        raise ArchiveError("Размер файла в хранилище не совпадает с зарегистрированным.")
    stream.seek(0)
    if hashlib.file_digest(stream, "sha256").hexdigest() != sha256:
        raise ArchiveError("Контрольная сумма файла в хранилище не совпадает.")
    stream.seek(0)


def inspect_upload(upload):
    if (
        not upload.name.strip() or len(upload.name) > 255
        or re.search(r"[/\\\x00-\x1f]", upload.name)
    ):
        raise ValidationError("Недопустимое исходное имя файла.")
    digest = hashlib.sha256()
    size = 0
    for chunk in upload.chunks(CHUNK_SIZE):
        size += len(chunk)
        if size > settings.ARCHIVE_MAX_UPLOAD_BYTES:
            raise ValidationError("Файл превышает максимальный размер архива.")
        digest.update(chunk)
    if not size:
        raise ValidationError("Пустой файл нельзя зарегистрировать.")
    return size, digest.hexdigest()


def stage_upload(staging, name, upload, size, digest):
    try:
        existing = open_regular(staging, name)
    except FileNotFoundError:
        pass
    else:
        with existing:
            verify(existing, size, digest)
            os.fsync(staging)
        return False
    temporary = f"{uuid4().hex}.part"
    fd = os.open(
        temporary, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=staging,
    )
    with os.fdopen(fd, "w+b") as output:
        try:
            for chunk in upload.chunks(CHUNK_SIZE):
                output.write(chunk)
            output.flush()
            verify(output, size, digest)
            os.fchmod(fd, 0o440)
            os.fsync(fd)
            os.link(temporary, name, src_dir_fd=staging, dst_dir_fd=staging, follow_symlinks=False)
            assert_identity(staging, name, output)
        finally:
            assert_identity(staging, temporary, output)
            os.unlink(temporary, dir_fd=staging)
            os.fsync(staging)
    return True


def discard_staged(staging, name, size, digest):
    with open_regular(staging, name) as stream:
        verify(stream, size, digest)
        assert_identity(staging, name, stream)
        os.unlink(name, dir_fd=staging)
        os.fsync(staging)


@contextmanager
def publish_link(archive, parent, source_name, operation, *, source_ready=None):
    *folders, name = archive_parts(operation.target_path)
    with open_regular(parent, source_name) as source:
        verify(source, operation.size_bytes, operation.sha256)
        if source_ready is not None:
            source_ready(file_identity(source))
        with directory(folders, parent=archive, create=True) as destination:
            assert_identity(parent, source_name, source)
            with suppress(FileExistsError):
                os.link(
                    source_name, name, src_dir_fd=parent, dst_dir_fd=destination,
                    follow_symlinks=False,
                )
            try:
                assert_identity(destination, name, source)
            except ArchiveError as exc:
                raise ArchiveCollision("Целевой путь занят другим файлом.") from exc
            with open_regular(destination, name) as original:
                assert_identity(parent, source_name, original)
                verify(original, operation.size_bytes, operation.sha256)
                os.fsync(destination)
                yield file_identity(original)


def published_original(archive, staging, operation):
    return publish_link(archive, staging, operation.id.hex, operation)


@contextmanager
def moved_original(archive, operation, *, source_ready):
    *folders, name = archive_parts(operation.source_path)
    with (
        directory(folders, parent=archive) as source,
        publish_link(archive, source, name, operation, source_ready=source_ready) as identity,
    ):
        yield identity


def file_identity(stream):
    info = os.fstat(stream.fileno())
    return [info.st_dev, info.st_ino]


def clean_previous_path(archive, operation):
    *folders, name = archive_parts(operation.target_path)
    *previous_folders, previous_name = archive_parts(operation.source_path)
    with directory(folders, parent=archive) as destination, open_regular(destination, name) as original:
        verify(original, operation.size_bytes, operation.sha256)
        if file_identity(original) != operation.payload["identity"]:
            raise ArchiveError("Принадлежность целевого файла перемещению не подтверждена.")
        with directory(previous_folders, parent=archive) as source:
            try:
                previous = open_regular(source, previous_name)
            except FileNotFoundError:
                pass  # The unlink may have succeeded before the DB operation finished.
            else:
                with previous:
                    assert_identity(destination, name, previous)
                    assert_identity(source, previous_name, original)
                    os.unlink(previous_name, dir_fd=source)
            os.fsync(source)


def clean_staging(archive, staging, operation):
    *folders, name = archive_parts(operation.target_path)
    staged_name = operation.id.hex
    with directory(folders, parent=archive) as destination, open_regular(destination, name) as original:
        verify(original, operation.size_bytes, operation.sha256)
        try:
            staged = open_regular(staging, staged_name)
        except FileNotFoundError:
            pass  # The previous cleanup may have finished before the final DB update.
        else:
            with staged:
                assert_identity(destination, name, staged)
                assert_identity(staging, staged_name, original)
                os.unlink(staged_name, dir_fd=staging)
        os.fsync(staging)


def withdraw_uncommitted_link(archive, parent, source_name, operation, *, move=False):
    # The source stays in place. Only a proven duplicate of the source may be unlinked.
    *folders, name = archive_parts(operation.target_path)
    with open_regular(parent, source_name) as source, ExitStack() as stack:
        verify(source, operation.size_bytes, operation.sha256)
        expected = operation.payload.get("source_identity") if move else None
        if expected is not None and file_identity(source) != expected:
            raise ArchiveError("Исходный файл не соответствует намерению перемещения.")
        try:
            target = stack.enter_context(directory(folders, parent=archive))
        except FileNotFoundError:
            return
        try:
            assert_identity(target, name, source)
        except FileNotFoundError:
            pass  # The previous abort may have unlinked the target before fsync.
        else:
            if move and expected is None:
                raise ArchiveError("Принадлежность целевого файла перемещению не подтверждена.")
            assert_identity(parent, source_name, source)
            os.unlink(name, dir_fd=target)
        os.fsync(target)


def archive_file_exists(archive, path):
    *folders, name = archive_parts(path)
    try:
        with directory(folders, parent=archive) as destination:
            os.stat(name, dir_fd=destination, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def registered_file(document):
    *folders, name = archive_parts(document.relative_path)
    with archive_directory() as archive, directory(folders, parent=archive) as parent:
        stream = open_regular(parent, name)
        try:
            verify(stream, document.size_bytes, document.sha256)
            assert_identity(parent, name, stream)
        except BaseException:
            stream.close()
            raise
        return stream
