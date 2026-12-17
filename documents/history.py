"""Historical metadata and legacy path facts share one read contract."""

from common.history import history_changes

from .models import DocumentEventKind

DOCUMENT_HISTORY_LABELS = {
    "direction": "Направление",
    "document_type": "Вид документа",
    "subject": "Предмет",
    "number": "Номер",
    "document_date": "Дата документа",
    "period_start": "Начало периода",
    "period_end": "Конец периода",
    "organizations": "Организации",
    "sites": "Участки",
    "identifiers": "Поисковые идентификаторы",
    "relative_path": "Архивное размещение",
}


def document_changes(event):
    fields = (
        ("relative_path",)
        if event.kind == DocumentEventKind.PATH_CHANGED
        else DOCUMENT_HISTORY_LABELS.keys() - {"relative_path"}
    )
    return history_changes(event.details, fields=fields, required=True)
