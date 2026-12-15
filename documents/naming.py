"""Предметный алгоритм имени оригинала по D03/D04 и Reference 04."""

import calendar
import re
import unicodedata
from datetime import date
from pathlib import PureWindowsPath
from uuid import UUID

from django.core.exceptions import ValidationError

from .models import Document, OrganizationScope
from .validators import validate_archive_component, validate_archive_path

MONTHS = (
    "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
    "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь",
)
REPLACED_PREFIX = "[ЗАМЕНЁН] "


def _units(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


def _component(value: str) -> str:
    validate_archive_component(value)
    return value


def _clean(value: str) -> str:
    value = unicodedata.normalize("NFC", value)
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", value)
    return " ".join(value.split()).rstrip(". ")


def _period(document: Document) -> tuple[date, date, str]:
    start, end = document.period_start, document.period_end
    if start is None and end is None:
        start = end = document.document_date
    if start is None or end is None or end < start:
        raise ValidationError("Укажите дату документа или корректный отчётный период.")
    if start == end:
        label = start.isoformat()
    elif start.day == 1 and end.day == calendar.monthrange(end.year, end.month)[1]:
        first, last = start.isoformat()[:7], end.isoformat()[:7]
        label = first if first == last else f"{first}_{last}"
    else:
        label = f"{start.isoformat()}_{end.isoformat()}"
    return start, end, label


def _extension(original: str) -> str:
    if not original or "/" in original or "\\" in original:
        raise ValidationError("Требуется исходное имя файла, а не путь.")
    extension = PureWindowsPath(original).suffix
    if extension:
        # Не менять расширение даже ради исправления недопустимого имени.
        _component("file" + extension)
    return extension


def _collision_suffix(key: UUID | None) -> str:
    return f" — {key.hex}" if key is not None else ""


def _fit_stem(stem: str, folders: list[str], fixed: str, unc_root: str) -> str:
    root = PureWindowsPath(unc_root)
    if not root.is_absolute() or not root.drive.startswith("\\\\"):
        raise ValidationError("Не задан UNC-корень архива.")
    # MAX_PATH: 260 UTF-16 единиц с завершающим NUL.
    units = min(255, 259 - _units(str(root.joinpath(*folders))) - 1) - _units(fixed)
    bytes_left = 255 - len(fixed.encode("utf-8"))
    fitted = ""
    for char in stem:
        units -= _units(char)
        bytes_left -= len(char.encode("utf-8"))
        if min(units, bytes_left) < 0:
            break
        fitted += char
    fitted = fitted.rstrip(". ")
    if not fitted:
        raise ValidationError("Недостаточно места для имени в архивном пути.")
    return fitted


def _relative_path(folders, filename):
    relative = "/".join([*folders, _component(filename)])
    validate_archive_path(relative)
    if len(relative) > 512:
        raise ValidationError("Архивный путь превышает размер поля метаданных.")
    return relative


def build_archive_path(
    document: Document,
    organization_names: list[str],
    *,
    direction_folder: str,
    monthly: bool,
    unc_root: str,
    collision_key: UUID | None = None,
) -> str:
    """Чистая функция: политика передаётся доверенным сервисом, не из HTTP."""
    start, end, label = _period(document)
    if document.organization_scope == OrganizationScope.COMMON and not organization_names:
        organization = "Общие"
    elif document.organization_scope == OrganizationScope.ORGANIZATIONS and organization_names:
        organization = organization_names[0] if len(organization_names) == 1 else "Межорганизационные"
        if len(organization_names) == 1 and organization.casefold() in {
            "общие", "межорганизационные",
        }:
            raise ValidationError("Название организации совпадает со служебной категорией.")
    else:
        raise ValidationError("Укажите принадлежность документа.")

    folders = [_component(direction_folder), _component(organization), str(end.year)]
    if monthly and (start.year, start.month) == (end.year, end.month):
        folders.append(f"{end.month:02d}. {MONTHS[end.month - 1]}")

    title = _clean(document.title)
    kind = _clean(document.document_type.name)
    if not title or not kind:
        raise ValidationError("Наименование и вид документа должны содержать текст.")
    parts = [label]
    if not title.casefold().startswith(kind.casefold()):
        parts.append(kind)
    prefix = " — ".join(parts) + " — "
    extension = _extension(document.original_filename)
    suffix = _collision_suffix(collision_key)
    # Оставляем место для штатного [ЗАМЕНЁН] даже у действующего оригинала.
    title = _fit_stem(title, folders, REPLACED_PREFIX + prefix + suffix + extension, unc_root)
    history = REPLACED_PREFIX if document.replaced_by_id else ""
    return _relative_path(folders, history + prefix + title + suffix + extension)


def replaced_archive_path(
    relative_path: str, original_filename: str, unc_root: str, *, collision_key: UUID | None = None,
) -> str:
    """Сохраняет каталог, начало фактического имени и исходное расширение."""
    folder, _, filename = relative_path.rpartition("/")
    folders = folder.split("/") if folder else []
    extension = _extension(original_filename)
    suffix = _collision_suffix(collision_key)
    stem = _fit_stem(filename.removesuffix(extension), folders, REPLACED_PREFIX + suffix + extension, unc_root)
    return _relative_path(folders, REPLACED_PREFIX + stem + suffix + extension)
