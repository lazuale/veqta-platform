import re
import unicodedata

from django.core.exceptions import ValidationError

WINDOWS_RESERVED = re.compile(r"^(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])$", re.IGNORECASE)


def validate_archive_path(value):
    """Относительный NFC-путь; абсолютный UNC-бюджет проверяется при публикации."""
    if unicodedata.normalize("NFC", value) != value:
        raise ValidationError("Путь должен быть нормализован в NFC.")
    for part in value.split("/"):
        if (
            not part
            or part.endswith((" ", "."))
            or re.search(r'[\\:*?"<>|\x00-\x1f]', part)
            or WINDOWS_RESERVED.fullmatch(part.split(".", 1)[0].rstrip(" "))
            or len(part.encode("utf-16-le")) // 2 > 255
        ):
            raise ValidationError("Недопустимый компонент архивного пути.")

def validate_archive_component(value):
    """Единственный компонент пути, совместимый с SMB и Windows."""
    if "/" in value:
        raise ValidationError("Категория архива должна быть одним компонентом пути.")
    validate_archive_path(value)
    if len(value.encode("utf-8")) > 255:
        raise ValidationError("Компонент превышает ограничение файловой системы.")
