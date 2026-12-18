"""HTTP shape only; owner functions decide all domain semantics."""

from django import forms
from django.core.exceptions import ValidationError

MAX_ID = 2**63 - 1
KINDS = ("waybill", "memo", "vin", "plate", "garage", "inventory", "serial")
CATALOGS = ("direction", "operation_kind", "document_kind", "organization", "site")
SUBJECTS = ("work", "document", "request", "reminder")


def choice(values, *, required=True, label=None):
    return forms.ChoiceField(
        choices=([("", "—")] if not required else []) + [(v, v) for v in values],
        required=required,
        label=label,
    )


def pk(*, required=True, label=None):
    return forms.IntegerField(
        min_value=1, max_value=MAX_ID, required=required, label=label
    )


def text(*, required=True, label=None, long=False):
    return forms.CharField(
        required=required,
        label=label,
        max_length=65536 if long else 1000,
        strip=False,
        widget=forms.Textarea(attrs={"rows": 3}) if long else forms.TextInput,
    )


def day(*, required=True, label=None):
    return forms.DateField(
        required=required,
        label=label,
        input_formats=["%Y-%m-%d"],
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
    )


def instant(*, required=True, label=None):
    return forms.DateTimeField(
        required=required,
        label=label,
        widget=forms.DateTimeInput(
            attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"
        ),
    )


class IdList(forms.CharField):
    def __init__(self, **kw):
        super().__init__(max_length=2100, **kw)
        self.help_text = "ID через запятую; не более 100."

    def clean(self, value):
        value = super().clean(value)
        if not value:
            return []
        try:
            ids = [int(x) for x in value.split(",")]
            if (
                len(ids) > 100
                or len(ids) != len(set(ids))
                or any(not 0 < x <= MAX_ID for x in ids)
            ):
                raise ValueError
        except ValueError as exc:
            raise ValidationError("Некорректный список ID.") from exc
        return ids


class Identifiers(forms.CharField):
    """One explicit kind and raw value per line; no normalization of raw."""

    def __init__(self, *, search=False, **kw):
        self.search = search
        super().__init__(
            strip=False,
            max_length=768 * 1024 if search else 65536,
            widget=forms.Textarea(attrs={"rows": 4}),
            **kw,
        )
        self.help_text = "Строка: тип:значение (null:значение — без типа; " + (
            "any:значение или строка без двоеточия — любой тип)."
            if search
            else "типы waybill, memo, vin, plate, garage, inventory, serial)."
        )

    def clean(self, value):
        value = super().clean(value)
        if not value:
            return []
        out = []
        for line in value.splitlines():
            if ":" not in line and self.search:
                item = {"raw_value": line}
            else:
                kind, sep, raw = line.partition(":")
                if not sep or kind not in (
                    *KINDS,
                    "null",
                    *(("any",) if self.search else ()),
                ):
                    raise ValidationError("Неизвестный тип идентификатора.")
                item = (
                    {"raw_value": raw}
                    if kind == "any"
                    else {"kind": None if kind == "null" else kind, "raw_value": raw}
                )
            if not item["raw_value"].strip() or "\x00" in item["raw_value"]:
                raise ValidationError("Пустой идентификатор.")
            out.append(item)
        if len(out) > (2000 if self.search else 100):
            raise ValidationError("Превышен размер пакета.")
        return out


class Replacements(forms.CharField):
    def __init__(self, **kw):
        super().__init__(
            max_length=4000, widget=forms.Textarea(attrs={"rows": 3}), **kw
        )
        self.help_text = "По строке fact:ID либо work:ID:basis/material/result."

    def clean(self, value):
        value = super().clean(value)
        out = []
        try:
            for line in value.splitlines():
                parts = line.split(":")
                if len(parts) == 2 and parts[0] == "fact":
                    out.append({"fact_id": int(parts[1])})
                elif (
                    len(parts) == 3
                    and parts[0] == "work"
                    and parts[2] in ("basis", "material", "result")
                ):
                    out.append({"work_id": int(parts[1]), "purpose": parts[2]})
                else:
                    raise ValueError
            if len(out) > 100 or any(
                not 0 < next(v for v in x.values() if isinstance(v, int)) <= MAX_ID
                for x in out
            ):
                raise ValueError
        except (ValueError, StopIteration) as exc:
            raise ValidationError("Некорректные цели замены.") from exc
        return out


class ExplicitForm(forms.Form):
    """Reject undeclared keys; preserve original bound data on invalid input."""

    def clean(self):
        data = super().clean()
        if self.is_bound and set(self.data) - set(self.fields) - {
            "csrfmiddlewaretoken"
        }:
            raise ValidationError("Недопустимое поле.", code="forbidden_field")
        if (
            self.is_bound
            and hasattr(self.data, "getlist")
            and any(
                len(self.data.getlist(k)) > 1
                for k in self.fields
                if not isinstance(self.fields[k], forms.MultipleChoiceField)
            )
        ):
            raise ValidationError("Повтор поля.")
        return data

    def style(self):
        for f in self.fields.values():
            if not f.widget.is_hidden:
                f.widget.attrs["class"] = (
                    "form-select"
                    if isinstance(f.widget, forms.Select)
                    else "form-control"
                )
        return self


def context_fields(document=False, patch=False):
    fields = {
        "direction": pk(required=not patch, label="Направление"),
        "document_kind" if document else "operation": pk(
            required=not patch, label="Вид документа" if document else "Вид работы"
        ),
        "organizations": IdList(required=False, label="Организации"),
        "sites": IdList(required=False, label="Участки"),
        "identifiers": Identifiers(required=False, label="Идентификаторы"),
        "period_start": day(required=False, label="Отчётный период с"),
        "period_end": day(required=False, label="Отчётный период по"),
        "context_note": text(required=False, label="Контекст", long=True),
    }
    if document:
        fields.update(
            number=text(required=False, label="Номер документа"),
            document_date=day(required=False, label="Дата документа"),
        )
    elif patch:
        fields.update(
            description=text(required=False, label="Описание", long=True),
            due_date=day(required=False, label="Срок"),
            priority=choice(
                ("normal", "high", "critical"), required=False, label="Приоритет"
            ),
        )
    if patch:
        fields = {
            "change_fields": forms.MultipleChoiceField(
                choices=[
                    (k, f.label or k)
                    for k, f in fields.items()
                    if k not in ("period_start", "period_end")
                ]
                + [("period", "Отчётный период")],
                label="Изменяемые поля",
            ),
            **fields,
        }
    return fields


def context(data, *, document=False, patch=False):
    keys = (
        "direction",
        "document_kind" if document else "operation",
        "organizations",
        "sites",
        "identifiers",
        "context_note",
        *(
            ("number", "document_date")
            if document
            else ("description", "due_date", "priority")
            if patch
            else ()
        ),
    )
    selected = set(data["change_fields"]) if patch else set(keys) | {"period"}
    result = {k: (data[k] if data[k] != "" else None) for k in keys if k in selected}
    if "period" in selected:
        start, end = data["period_start"], data["period_end"]
        if bool(start) != bool(end):
            raise ValidationError("Укажите обе границы периода.")
        result["period"] = {"start": start, "end": end} if start else None
    if patch and any(
        result.get(key) is None
        for key in selected & {"direction", "operation", "document_kind", "priority"}
    ):
        raise ValidationError("Обязательное поле нельзя очистить.")
    return result


def occurrence_fields():
    return {
        "occurred_kind": choice(
            ("date", "instant"), required=False, label="Тип фактического времени"
        ),
        "occurred_value": text(
            required=False, label="Дата ISO или момент ISO с часовым поясом"
        ),
    }


def occurrence(data):
    if bool(data["occurred_kind"]) != bool(data["occurred_value"]):
        raise ValidationError("Укажите тип и значение времени.")
    return (
        {"kind": data["occurred_kind"], "value": data["occurred_value"]}
        if data["occurred_kind"]
        else None
    )


def reason_fields():
    return {
        "reason_kind": choice(
            ("registration_error", "no_longer_needed"), label="Вид причины"
        ),
        "reason": text(label="Причина", long=True),
    }


def original_ids():
    return IdList(required=False, label="ID подтверждённых оригиналов")


def command_form(op, *, data=None, files=None, initial=None):
    fields = {}
    reason = lambda: text(label="Причина", long=True)
    purpose = lambda: choice(("basis", "material", "result"), label="Назначение")
    if op in (1, 2, 3):
        fields = context_fields(patch=op == 3)
        if op == 1:
            fields.update(
                description=text(required=False, label="Описание", long=True),
                due_date=day(required=False, label="Срок"),
                priority=choice(("normal", "high", "critical"), label="Приоритет"),
                basis_text=text(required=False, label="Основание", long=True),
                assignee=pk(
                    required=False, label="Ответственный (пусто — без назначения)"
                ),
            )
        elif op == 2:
            fields.update(
                performed_date=day(label="Дата выполнения"),
                result_text=text(label="Результат", long=True),
            )
        else:
            fields["reason"] = text(required=False, label="Причина", long=True)
    elif op == 4:
        pass
    elif op == 5:
        fields = {
            "content": text(label="Комментарий", long=True),
            "original_ids": original_ids(),
            **occurrence_fields(),
        }
    elif op == 6:
        fields = {
            "performed_date": day(label="Дата выполнения"),
            "result_text": text(required=False, label="Результат", long=True),
        }
    elif op in (7, 18):
        fields = reason_fields()
    elif op in (8, 23):
        fields = {"reason": reason()}
    elif op in (9, 13):
        fields = {
            **context_fields(document=True),
            "purpose": purpose(),
            "upload": forms.FileField(label="Оригинал"),
        }
        if op == 13:
            fields.update(
                previous_document_id=pk(required=False, label="Предыдущий документ"),
                description=text(required=False, label="Описание редакции", long=True),
            )
    elif op == 10:
        fields = {
            "purpose": purpose(),
            "use_meaning": choice(
                ("assignment", "actual_receipt_or_use"), label="Смысл"
            ),
            **occurrence_fields(),
        }
    elif op == 11:
        fields = {**context_fields(document=True, patch=True), "reason": reason()}
    elif op == 12:
        fields = {
            "replacement_targets": Replacements(label="Замены"),
            "reason": reason(),
        }
    elif op == 14:
        fields = {
            "subject": text(label="Тема"),
            "recipient": text(label="Адресат"),
            "sent_date": day(label="Дата отправки"),
            "due_date": day(label="Срок"),
            "original_ids": original_ids(),
        }
    elif op == 15:
        fields = {
            "contact_date": day(label="Дата контакта"),
            "content": text(label="Содержание", long=True),
            "original_ids": original_ids(),
        }
    elif op == 16:
        fields = {
            "response_date": day(label="Дата ответа"),
            "response_text": text(required=False, label="Ответ", long=True),
            "assessment": choice(("partial", "sufficient", "late"), label="Оценка"),
        }
    elif op == 17:
        fields = {"due_date": day(label="Новый срок"), "reason": reason()}
    elif op == 19:
        fields = {"sufficient_fact_id": pk(label="ID факта ответа"), "reason": reason()}
    elif op == 20:
        fields = {
            "request_id": pk(required=False, label="ID запроса"),
            "attention_at": instant(label="Напомнить в (МСК)"),
            "action_note": text(required=False, label="Что сделать", long=True),
        }
    elif op == 21:
        fields = {
            "attention_at": instant(label="Новый момент (МСК)"),
            "reason": reason(),
        }
    elif op == 22:
        fields = {"action": text(label="Действие", long=True), **occurrence_fields()}
    elif op == 24:
        fields = {
            "action": choice(("create", "rename", "deactivate"), label="Действие"),
            "label": text(required=False, label="Наименование"),
            "code": text(required=False, label="Код (для классификатора)"),
        }
    elif op == 25:
        fields = {
            "correction": text(label="Исправление", long=True),
            "reason": reason(),
        }
    else:
        raise ValueError("unmapped command")
    form = ExplicitForm(data, files, initial=initial)
    form.fields = {
        "attempt": forms.CharField(max_length=8192, widget=forms.HiddenInput),
        "expected": forms.CharField(
            required=False, max_length=65536, widget=forms.HiddenInput
        ),
        **fields,
    }
    return form.style()


def scope_form(op, data=None):
    form = ExplicitForm(data)
    if op in (4,):
        form.fields["target"] = pk(
            required=False, label="Ответственный (пусто — снять назначение)"
        )
    if op in (6, 16):
        form.fields["original_ids"] = original_ids()
    if op == 10:
        form.fields["document_id"] = pk(label="ID документа")
    if op == 12:
        form.fields["work_ids"] = IdList(label="ID всех затронутых работ")
    if op in (15, 16, 17, 18, 19, 21, 22, 23):
        form.fields["work_id"] = pk(label="ID родительской работы")
    if op == 24:
        form.fields["catalog_kind"] = choice(CATALOGS, label="Справочник")
    if op == 25:
        form.fields["fact_id"] = pk(label="ID исправляемого факта")
    return form.style()


def filter_form(kind, data=None, *, search=False, control=False, metrics=()):
    form = ExplicitForm(data)
    f = {
        "direction_id": pk(required=False, label="Направление"),
        "organization_id": pk(required=False, label="Организация"),
        "site_id": pk(required=False, label="Участок"),
    }
    if kind != "document":
        f.update(
            assignee_id=pk(required=False, label="Ответственный"),
            operation_kind_id=pk(required=False, label="Вид работы"),
        )
    if kind == "document":
        f["document_kind_id"] = pk(required=False, label="Вид документа")
    if kind in ("request", "reminder"):
        f["work_id"] = pk(required=False, label="Работа")
    if not search:
        states = {
            "work": ("open", "completed", "cancelled"),
            "request": ("pending", "fulfilled", "cancelled"),
            "reminder": ("active", "handled", "stopped"),
        }
        if kind in states:
            f["state"] = choice(states[kind], required=False, label="Состояние")
        f.update(
            period_semantics=choice(
                (
                    "registration",
                    "reporting",
                    "performed",
                    "document_date",
                    "due_date",
                    "attention_date",
                ),
                required=False,
                label="Смысл даты",
            ),
            start=day(required=False, label="С"),
            end=day(required=False, label="По"),
        )
    else:
        f.update(
            typed_terms=Identifiers(
                search=True, required=False, label="Точные идентификаторы"
            ),
            text=text(required=False, label="Точный фрагмент"),
            mode=choice(("related", "direct"), label="Область поиска"),
            state=choice(
                (
                    "open",
                    "completed",
                    "cancelled",
                    "pending",
                    "fulfilled",
                    "active",
                    "handled",
                    "stopped",
                ),
                required=False,
                label="Состояние",
            ),
        )
    if control:
        f["metric"] = choice(metrics, label="Показатель")
    f.update(
        limit=forms.IntegerField(
            required=False, min_value=1, max_value=100, label="Размер страницы"
        ),
        cursor=forms.CharField(
            required=False, max_length=8192, widget=forms.HiddenInput
        ),
        as_of=forms.DateTimeField(required=False, widget=forms.HiddenInput),
    )
    form.fields = f
    return form.style()
