"""Файловые примитивы Documents; не управляют транзакциями PostgreSQL."""

import hashlib
import os
import stat
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

from django.conf import settings

from .validators import validate_archive_path


@dataclass(frozen=True)
class StagedFile:
    path: Path
    size_bytes: int
    sha256: str

    @property
    def registration_key(self) -> UUID:
        key = UUID(self.path.stem)
        if self.path.name != f"{key.hex}.part":
            raise ValueError("Недопустимый идентификатор staging.")
        return key


def _directory(path: Path) -> Path:
    if not path.is_absolute():
        raise ValueError("Требуется абсолютный путь к хранилищу.")
    directory = path.resolve(strict=True)
    if not directory.is_dir():
        raise NotADirectoryError(directory)
    return directory


def storage_roots() -> tuple[Path, Path]:
    """Проверяет выделенные корни на действующем CIFS, без локального fallback."""
    root = settings.DOCUMENTS_ROOT
    archive = root / "archive"
    staging = root / "staging"
    mount = Path("/mnt/analytics")
    for path in (mount, root, archive, staging):
        if _directory(path) != path:
            raise ValueError(f"Недопустимый каталог Documents: {path}")
        types = subprocess.check_output(
            ["/usr/bin/findmnt", "-n", "-T", str(path), "-o", "FSTYPE"],
            text=True, timeout=10,
        ).splitlines()
        if not types or types[-1].strip() != "cifs":
            raise ValueError(f"Каталог не находится на штатном CIFS: {path}")
        if path.stat().st_dev != mount.stat().st_dev:
            raise ValueError(f"Каталог находится на другом ресурсе: {path}")
    return archive, staging


def _sync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def prepare_archive_directory(archive_root: Path, relative_path: str) -> Path:
    """Создаёт только рассчитанные каталоги, не следует за ссылками."""
    validate_archive_path(relative_path)
    root = _directory(archive_root)
    if root != archive_root:
        raise ValueError("Недопустимый корень архива.")
    device = root.stat().st_dev
    directory = root
    for part in relative_path.split("/")[:-1]:
        child = directory / part
        child.mkdir(exist_ok=True)
        if _directory(child) != child or child.stat().st_dev != device:
            raise ValueError("Недопустимый каталог архива.")
        _sync_directory(directory)
        directory = child
    return directory


def stage_upload(
    staging_root: Path, chunks: Iterable[bytes], *, key: UUID | None = None
) -> StagedFile:
    """Записывает оригинал в закрытый каталог на том же файловом ресурсе."""
    directory = _directory(staging_root)
    path = directory / f"{(key or uuid4()).hex}.part"
    digest = hashlib.sha256()
    size = 0
    file = path.open("xb")
    try:
        with file:
            for chunk in chunks:
                file.write(chunk)
                digest.update(chunk)
                size += len(chunk)
            file.flush()
            os.fsync(file.fileno())
        if path.stat().st_size != size:
            raise OSError("Размер сохранённого файла не совпадает с исходным.")
        _sync_directory(directory)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return StagedFile(path=path, size_bytes=size, sha256=digest.hexdigest())


def verify_original(path: Path, staged: StagedFile) -> None:
    with path.open("rb") as file:
        if (
            os.fstat(file.fileno()).st_size != staged.size_bytes
            or hashlib.file_digest(file, "sha256").hexdigest() != staged.sha256
        ):
            raise OSError("Нарушена целостность оригинала.")


def publish_staged_file(
    staged: StagedFile, archive_root: Path, relative_path: str, *, resume: bool = False
) -> Path:
    """Публикует готовый оригинал без перезаписи; staging остаётся для сверки."""
    validate_archive_path(relative_path)
    root = _directory(archive_root)
    staging = _directory(staged.path.parent)
    if staging == root or staging.is_relative_to(root) or root.is_relative_to(staging):
        raise ValueError("Рабочий архив и закрытый staging должны быть раздельными.")
    if staged.path.is_symlink() or not staged.path.is_file():
        raise ValueError("Staging должен содержать обычный файл.")
    destination = root / relative_path
    # Каталоги создаёт вызывающий сервис. Не следуем за ссылками в архиве.
    if _directory(destination.parent) != destination.parent:
        raise ValueError("Ссылки в архивном пути недопустимы.")
    verify_original(staged.path, staged)
    # FileExistsError — коллизия имени. Никакого fallback на rename/copy.
    try:
        os.link(staged.path, destination)
    except FileExistsError:
        # Только повтор той же физической публикации, а не совпадение хеша.
        if (
            not resume
            or destination.is_symlink()
            or not destination.is_file()
            or not destination.samefile(staged.path)
        ):
            raise
    _sync_directory(destination.parent)
    # Проверяем чтение именно по опубликованному пути до фиксации БД.
    verify_original(destination, staged)
    return destination


def archive_path_if_parent_exists(root: Path, relative: str) -> Path | None:
    """Отсутствующий вложенный каталог допустим только под проверенным корнем."""
    validate_archive_path(relative)
    if _directory(root) != root:
        raise ValueError("Недопустимый корень оригинала.")
    device = root.stat().st_dev
    parent = root
    for part in relative.split("/")[:-1]:
        parent /= part
        try:
            info = parent.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISDIR(info.st_mode) or info.st_dev != device:
            raise ValueError("Недопустимый каталог оригинала.")
    return root / relative


def archive_original_path(root: Path, relative: str) -> Path:
    path = archive_path_if_parent_exists(root, relative)
    if path is None:
        raise FileNotFoundError("Каталог оригинала отсутствует.")
    return path


def verify_archive_original(root: Path, relative: str, metadata: StagedFile) -> Path:
    path = archive_original_path(root, relative)
    if not stat.S_ISREG(path.lstat().st_mode):
        raise OSError("Оригинал недоступен.")
    verify_original(path, metadata)
    return path


def link_archive_original(
    root: Path, source: str, target: str, metadata: StagedFile, *, target_root: Path | None = None,
) -> None:
    """Без перезаписи; исходный путь сохраняется до фиксации PostgreSQL."""
    new = archive_original_path(target_root or root, target)
    old = verify_archive_original(root, source, metadata)
    if old == new:
        return
    try:
        os.link(old, new)
    except FileExistsError:
        if new.is_symlink() or not new.is_file() or not old.samefile(new):
            raise
    _sync_directory(new.parent)
    verify_original(new, metadata)


def remove_previous_archive_link(
    root: Path, source: str, target: str, metadata: StagedFile, *, target_root: Path | None = None,
) -> None:
    """Только после COMMIT; не удаляет последний экземпляр или чужой файл."""
    new = verify_archive_original(target_root or root, target, metadata)
    old = archive_path_if_parent_exists(root, source)
    if old is None or old == new:
        return
    try:
        old_info = old.lstat()
    except FileNotFoundError:
        # Повтор после удаления ссылки, но до COMMIT отметки очистки.
        _sync_directory(old.parent)
        return
    if not stat.S_ISREG(old_info.st_mode) or not old.samefile(new):
        raise OSError("Прежний путь не соответствует оригиналу.")
    old.unlink()
    _sync_directory(old.parent)


def trash_root(archive: Path) -> Path:
    """Выделенный оператором служебный каталог на том же SMB, без fallback."""
    path = archive.parent / "trash"
    if _directory(path) != path or path.stat().st_dev != archive.stat().st_dev:
        raise ValueError("Недопустимый каталог удалённых оригиналов.")
    return path
