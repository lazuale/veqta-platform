"""Подготавливаем состав для редактора заявки."""

from django.core.serializers.json import DjangoJSONEncoder


class CompositionJSONEncoder(DjangoJSONEncoder):
    """Записываем имена в UTF-8 и опускаем пробелы между элементами."""

    def __init__(self, **options):
        super().__init__(**(options | {"ensure_ascii": False, "separators": (",", ":")}))


def composition_state(members):
    """Передаём одинаковые снимки СИЗ один раз, сохраняя различия между выдачами."""
    snapshots = {}
    rows = []
    for member in members:
        choices = []
        for assignment in member["assignments"]:
            snapshot = (
                assignment["item_id"],
                assignment["name"],
                assignment["category"],
                assignment["validity_days"],
            )
            choices.append(snapshots.setdefault(snapshot, len(snapshots)))
        rows.append(member | {"assignments": choices})
    return {"members": rows, "snapshots": list(snapshots)}
