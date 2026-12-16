from django.db import migrations

CLASSIFIERS = {
    "Direction": (
        ("waybills", "Путевые листы"),
        ("fuel", "ГСМ"),
        ("transport", "Транспорт"),
        ("vehicle_operation", "Эксплуатация техники"),
        ("incidents", "Происшествия"),
        ("equipment", "Оборудование"),
        ("workwear", "Спецодежда"),
        ("personnel", "Персонал"),
        ("meals", "Питание"),
        ("production", "Производственные показатели"),
        ("administration", "Организационная деятельность"),
        ("reference", "Справочные материалы"),
    ),
    "Operation": (
        ("receipt", "Получение"),
        ("provision", "Предоставление"),
        ("check", "Проверка"),
        ("reconciliation", "Сверка"),
        ("correction", "Исправление"),
        ("agreement", "Согласование"),
        ("preparation", "Подготовка"),
        ("accounting", "Учёт"),
        ("movement", "Перемещение"),
        ("inventory", "Инвентаризация"),
        ("investigation", "Разбор"),
        ("execution", "Исполнение"),
        ("other", "Прочее"),
    ),
    "DocumentType": (
        ("service_note", "Служебная записка"),
        ("act", "Акт"),
        ("register", "Реестр"),
        ("report", "Отчёт"),
        ("timesheet", "Табель"),
        ("waybill", "Путевой лист"),
        ("order", "Приказ"),
        ("application", "Заявление"),
        ("letter", "Письмо"),
        ("protocol", "Протокол"),
        ("photo", "Фотоматериалы"),
        ("invoice", "Счёт"),
        ("upd", "УПД"),
        ("other", "Прочий документ"),
    ),
}


def seed_classifiers(apps, schema_editor):
    for model_name, entries in CLASSIFIERS.items():
        model = apps.get_model("directories", model_name)
        for code, name in entries:
            model.objects.using(schema_editor.connection.alias).get_or_create(
                code=code, defaults={"name": name}
            )


class Migration(migrations.Migration):
    dependencies = [("directories", "0001_initial")]
    operations = [migrations.RunPython(seed_classifiers, migrations.RunPython.noop)]
