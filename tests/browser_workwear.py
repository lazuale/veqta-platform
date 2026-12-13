"""Проверяем Workwear через HTTPS, браузер и PostgreSQL."""

import json
import secrets
from datetime import timedelta
from pathlib import Path
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4

from .browser_support import database_call, delayed_requests, sign_in
from .browser_ui import axe_report, bootstrap_transition, check_ui

VIEWPORTS = [
    (1920, 1080),
    (1440, 900),
    (1366, 768),
    (1024, 768),
    (768, 1024),
    (720, 450),  # Эффективная область 1440×900 при масштабе 200%.
    (390, 844),
    (320, 800),
]


def seed_workwear(actor):
    from django.contrib.auth.models import Permission
    from django.utils import timezone

    from workwear import services
    from workwear.models import Employee, Organization, WorkwearItem
    from workwear.services import save_draft

    from .factories import make_import, make_user

    WorkwearItem.objects.update(is_active=False)
    Organization.objects.update(requests_enabled=False)
    organization = Organization.objects.create(
        name="Приёмка Workwear — обособленное производственно-эксплуатационное подразделение",
        external_id=str(uuid4()),
        requests_enabled=True,
    )
    source = make_import(employee_count=1001)
    people = Employee.objects.bulk_create(
        [
            Employee(
                employee_guid=uuid4(),
                personnel_number=f"RC-{i:04d}",
                full_name=f"Сотрудник Испытаний {i:04d}",
                position_name="Тестовая должность",
                department_name=f"Тестовое подразделение {i % 7}",
                organization=organization,
                last_seen_import=source,
            )
            for i in range(1000)
        ]
    )
    items = WorkwearItem.objects.bulk_create(
        [
            WorkwearItem(
                code=f"RC-{i:03d}",
                name=f"Тестовая позиция {i:02d} — длинное рабочее название",
                category=f"Категория {'АБВ'[i % 3]}",
                validity_days=(90, 365, 730)[i % 3],
                sort_order=100 + i,
            )
            for i in range(62)
        ]
    )
    prior = services.create_request(organization_id=organization.pk, actor=actor)
    with patch("workwear.services.timezone.now", return_value=timezone.now() - timedelta(days=10)):
        save_draft(
            request_id=prior.pk,
            actor=actor,
            expected_version=1,
            members=[{"employee_id": people[0].pk, "item_ids": [items[0].pk]}],
            finish=True,
        )
    req = services.create_request(organization_id=organization.pk, actor=actor)
    save_draft(
        request_id=req.pk,
        actor=actor,
        expected_version=1,
        members=[
            {
                "employee_id": person.pk,
                "item_ids": [items[0].pk]
                if i == 0
                else [items[1].pk, items[2].pk]
                if i == 1
                else []
                if i == 2
                else [items[i % 6].pk],
            }
            for i, person in enumerate(people[:210])
        ],
    )
    benchmarks = {}
    for size in (1, 10, 100, 500, 1000):
        target = services.create_request(organization_id=organization.pk, actor=actor)
        save_draft(
            request_id=target.pk,
            actor=actor,
            expected_version=1,
            members=[
                {"employee_id": person.pk, "item_ids": [item.pk for item in items[:30]]}
                for person in people[:size]
            ],
        )
        benchmarks[size] = target.pk
    # У первой строки эта позиция не назначена; у второй уже есть в истории состава.
    WorkwearItem.objects.filter(pk=items[1].pk).update(is_active=False)
    extra = {}
    for name in ("network", "conflict", "completion", "lookup", "snapshots"):
        target = services.create_request(organization_id=organization.pk, actor=actor)
        if name != "lookup":
            save_draft(
                request_id=target.pk,
                actor=actor,
                expected_version=1,
                members=[
                    {"employee_id": people[0].pk, "item_ids": [items[0].pk]},
                    {"employee_id": people[1].pk, "item_ids": [items[2].pk]},
                    {"employee_id": people[2].pk, "item_ids": []},
                ],
            )
        extra[name] = target.pk
    journal = services.create_request(organization_id=organization.pk, actor=actor)
    version = journal.version
    for index in range(28):
        result = save_draft(
            request_id=journal.pk,
            actor=actor,
            expected_version=version,
            members=[
                {
                    "employee_id": people[0].pk,
                    "item_ids": [items[0].pk] + ([items[2].pk] if index % 2 else []),
                }
            ],
        )
        version = result.version
    completed = save_draft(
        request_id=journal.pk,
        actor=actor,
        expected_version=version,
        members=[{"employee_id": people[0].pk, "item_ids": [items[0].pk, items[2].pk]}],
        finish=True,
    )
    journal_reason = 'Проверка <img src=x onerror="window.rcAuditXss=1">'
    services.reopen_request(
        request_id=journal.pk,
        actor=actor,
        expected_version=completed.version,
        reason=journal_reason,
    )
    extra["journal"] = journal.pk
    # Старая выгрузка получает дату до публикации, история не меняется после вставки.
    old_source = make_import(
        employee_count=1,
        accepted_at=source.accepted_at - timedelta(days=1),
        source_export_date=source.source_export_date,
    )
    Employee.objects.create(
        employee_guid=uuid4(),
        personnel_number="RC-OLD",
        full_name="Устаревший Тестовый Сотрудник",
        organization=organization,
        last_seen_import=old_source,
    )
    other_org = Organization.objects.create(
        name="Другая тестовая организация", external_id=str(uuid4())
    )
    Employee.objects.create(
        employee_guid=uuid4(),
        personnel_number="RC-OTHER",
        full_name="Чужой Тестовый Сотрудник",
        organization=other_org,
        last_seen_import=source,
    )
    Employee.objects.filter(pk__in=[p.pk for p in people[-11:]]).update(
        full_name="Совпадающий Тестовый Сотрудник"
    )
    password = secrets.token_urlsafe(32)
    actor.set_password(password)
    actor.save(update_fields=["password"])
    reader = make_user(administrator=False)
    reader.user_permissions.add(
        *Permission.objects.filter(
            content_type__app_label="workwear",
            codename__in=[
                "view_request",
                "view_employee",
                "view_workwearitem",
                "view_workwearevent",
            ],
        )
    )
    reader_password = secrets.token_urlsafe(32)
    reader.set_password(reader_password)
    reader.save(update_fields=["password"])
    return {
        "request": req.pk,
        "previous_request": prior.pk,
        "people": [p.pk for p in people],
        "organization": organization.pk,
        "extra": extra,
        "journal_reason": journal_reason,
        "items": [
            {"id": i.pk, "name": i.name, "category": i.category, "validity_days": i.validity_days}
            for i in items
        ],
        "benchmarks": benchmarks,
        "username": actor.username,
        "password": password,
        "reader": reader.username,
        "reader_password": reader_password,
    }


def persisted(request_id):
    from workwear.models import Request, RequestAssignment, WorkwearEvent

    request = Request.objects.get(pk=request_id)
    return {
        "version": request.version,
        "status": request.status,
        "members": request.members.count(),
        "events": WorkwearEvent.objects.filter(request_number=request_id).count(),
        "pairs": sorted(
            RequestAssignment.objects.filter(request_employee__request_id=request_id).values_list(
                "request_employee__employee_id", "item_id"
            )
        ),
    }


def check_workwear(
    actor,
    executable,
    artifacts,
    engine="chromium",
    axe_script=None,
    *,
    server,
    server_options=None,
    http_load=False,
    ui_baseline=None,
):
    from django.utils import timezone
    from playwright.sync_api import expect, sync_playwright

    from workwear import services
    from workwear.models import Request, WorkwearItem
    from workwear.services import save_draft

    from .acceptance import check_http_load, check_parallel_load
    from .factories import make_historical_request

    data = seed_workwear(actor)
    artifacts = Path(artifacts).resolve()
    artifacts.mkdir(parents=True, exist_ok=True)
    item_ids = [item["id"] for item in data["items"]]
    active_ids = list(WorkwearItem.objects.filter(is_active=True).values_list("pk", flat=True)[:30])
    # Нагрузочная проверка относится к сервису и PostgreSQL, а не к браузеру.
    if engine == "chromium":
        concurrency = check_parallel_load(data["organization"], data["people"][:100], active_ids)
        (artifacts / "concurrent-service-results.json").write_text(
            json.dumps(concurrency, ensure_ascii=False, indent=2)
        )
    results, failures, expected_http, errors = [], [], [], []
    with sync_playwright() as playwright:
        base = server.url
        race = None
        if http_load:
            load = check_http_load(server, data["organization"], data["people"][:100], active_ids)
            race = load["shared_request_conflict"]
            (artifacts / "http-load-results.json").write_text(
                json.dumps(load, ensure_ascii=False, indent=2)
            )
        options = {"executable_path": executable} if executable else {}
        browser = getattr(playwright, engine).launch(**options)
        context = browser.new_context(
            viewport={"width": 1440, "height": 900},
            reduced_motion="reduce",
            ignore_https_errors=True,
        )
        page = context.new_page()
        page.set_default_timeout(12000)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on(
            "response",
            lambda response: (
                failures.append((response.status, response.url)) if response.status >= 400 else None
            ),
        )
        dialog_types = []
        reject_navigation = False

        def handle_dialog(dialog):
            dialog_types.append(dialog.type)
            if reject_navigation:
                dialog.dismiss()
            else:
                dialog.accept()

        page.on("dialog", handle_dialog)
        sign_in(page, base, data["username"], data["password"])

        def open_request(request_id):
            response = page.goto(f"{base}/workwear/requests/{request_id}/")
            expect(page.get_by_role("heading", name="Состав заявки")).to_be_visible()
            return response

        def row(index):
            return page.locator(f'tr[data-member-id="{data["people"][index]}"]')

        audits = {}

        def audit_state(name):
            if not axe_script:
                return
            result = axe_report(page, axe_script)
            audits[name] = result
            assert not result["violations"], (name, [item["id"] for item in result["violations"]])

        def compare_database(request_id, expected):
            stored = database_call(lambda: persisted(request_id))
            snapshot = page.request.get(f"{base}/workwear/api/requests/{request_id}/").json()[
                "request"
            ]
            pairs = sorted(
                (m["employee_id"], a["item_id"])
                for m in snapshot["members"]
                for a in m["assignments"]
            )
            assert pairs == stored["pairs"] == sorted(expected)
            return stored

        def save(request_id, expected):
            with page.expect_response(
                lambda response: response.url.endswith(f"/requests/{request_id}/sync/")
            ) as pending:
                page.locator("#save-draft").click()
            assert pending.value.status == 200
            expect(page.locator("#draft-status")).to_have_text("Состав сохранён")
            expect(page.locator("#save-draft")).to_be_disabled()
            return compare_database(request_id, expected)

        def open_assignment(index=None):
            modal = page.locator("#assignment-modal")
            if index is None:
                page.locator("#open-assignment").click()
            else:
                row(index).locator("[data-member-detail]").click()
                page.locator("#employee-edit-assignments").click()
            expect(modal).to_be_visible()
            return modal

        def preview(modal, item, *, remove=False):
            modal.locator("#assignment-operation").select_option("remove" if remove else "add")
            modal.locator(f'[name="items"][value="{item}"]').check()
            modal.locator("#preview-assignment").click()
            expect(modal.locator("#apply-assignment")).to_be_enabled()

        def apply(modal):
            modal.locator("#apply-assignment").click()
            expect(modal).to_be_hidden()

        def picker():
            page.get_by_role("button", name="Добавить сотрудников").click()
            modal = page.locator("#employee-picker")
            expect(modal).to_be_visible()
            return modal

        def bulk(modal, text, count):
            modal.get_by_role("tab", name="По списку").click()
            modal.locator("#bulk-lines").fill(text)
            modal.get_by_role("button", name="Проверить список").click()
            expect(modal.locator("#bulk-results")).to_contain_text(f"Проверено строк: {count}")

        def close_editor():
            modal = page.locator("#employee-detail")
            bootstrap_transition(
                modal,
                "hidden.bs.offcanvas",
                lambda: page.get_by_role("button", name="Закрыть карточку").click(),
            )

        def lookup():
            request_id = data["extra"]["lookup"]
            open_request(request_id)
            expect(page.locator("#member-empty")).to_be_visible()
            expect(page.get_by_role("region", name="Сотрудники в заявке")).to_have_count(0)
            original = database_call(lambda: persisted(request_id))
            modal = picker()
            text = "\n".join(
                (
                    "RC-0000",
                    "RC-0000",
                    "Совпадающий Тестовый Сотрудник",
                    "RC-OLD",
                    "RC-OTHER",
                    "RC-9999",
                )
            )
            bulk(modal, text, 6)
            for label in (
                "Повтор в списке",
                "Найдено несколько сотрудников",
                "Нет в актуальной выгрузке",
                "Другая организация",
                "Сотрудник не найден",
                "Показано 10 из 11",
            ):
                expect(modal.locator("#bulk-results")).to_contain_text(label)
            audit_state("bulk-results")
            choices = modal.get_by_role("radio")
            expect(choices).to_have_count(10)
            selected_id = int(choices.last.get_attribute("data-candidate"))
            choices.last.check()
            expect(modal.locator("#picker-selection")).to_have_text("Выбрано: 2")
            assert database_call(lambda: persisted(request_id)) == original
            modal.locator("#apply-people").click()
            expect(modal).to_be_hidden()
            expect(page.locator("#member-total")).to_have_text("Сотрудников: 2")
            expect(page.get_by_role("region", name="Сотрудники в заявке")).to_be_visible()

            modal = picker()
            modal.get_by_role("tab", name="Поиск", exact=True).click()
            modal.get_by_role("searchbox").fill("RC-0")
            modal.get_by_role("button", name="Найти").click()
            expect(modal.locator("#directory-results tbody tr")).to_have_count(40)
            first = modal.locator(f'[data-candidate="{data["people"][2]}"]')
            first.check()
            modal.get_by_role("link", name="Следующая").click()
            second = modal.locator(f'[data-candidate="{data["people"][41]}"]')
            second.check()
            modal.get_by_role("tab", name="По списку").click()
            modal.get_by_role("tab", name="Поиск", exact=True).click()
            expect(modal.locator("#picker-selection")).to_have_text("Выбрано: 2")
            modal.locator("#apply-people").click()
            expect(modal).to_be_hidden()
            expect(page.locator("#member-total")).to_have_text("Сотрудников: 4")
            assert database_call(lambda: persisted(request_id)) == original

            assignment = open_assignment()
            preview(assignment, item_ids[0])
            expect(assignment.locator("#assignment-summary")).to_contain_text(
                "Предупреждений о повторах: 1"
            )
            apply(assignment)
            assigned_people = (
                data["people"][0],
                data["people"][2],
                data["people"][41],
                selected_id,
            )
            stored = save(request_id, {(employee, item_ids[0]) for employee in assigned_people})
            assert stored["members"] == 4 and stored["events"] == original["events"] + 1
            expect(row(0).locator("[data-member-repeat]")).to_be_visible()

            modal = picker()
            modal.get_by_role("tab", name="По списку").click()
            modal.locator("#bulk-lines").fill("RC-0004")
            with delayed_requests(page, "**/employees/lookup/"):
                modal.get_by_role("button", name="Проверить список").click()
                modal.get_by_role("button", name="Отмена").click()
            expect(modal).to_be_hidden()
            expect(page.locator("#member-total")).to_have_text("Сотрудников: 4")
            assert database_call(lambda: persisted(request_id)) == stored

            page.locator("#clear-selection").click()
            page.locator("#member-filter").select_option("")
            row(0).get_by_role("checkbox").check()
            page.locator("#open-removal").click()
            expect(page.locator("#remove-modal")).to_be_visible()
            audit_state("remove-employees")
            page.locator("#remove-people").click()
            expect(page.locator("#member-total")).to_have_text("Сотрудников: 3")
            modal = picker()
            bulk(modal, "RC-0000", 1)
            expect(modal.locator("#apply-people")).to_be_enabled()
            modal.locator("#apply-people").click()
            expect(modal).to_be_hidden()
            apply_after_remove = open_assignment()
            preview(apply_after_remove, item_ids[0])
            apply(apply_after_remove)
            assert database_call(lambda: persisted(request_id)) == stored
            page.reload()

        def repeat_checks_follow_page():
            request_id = data["request"]
            pattern = f"**/ui/requests/{request_id}/repeat-scan/"
            next_employee = data["people"][40]

            def checks_next_page(response):
                return response.url.endswith(f"/ui/requests/{request_id}/repeat-scan/") and any(
                    pair["employee_id"] == next_employee
                    for pair in response.request.post_data_json["pairs"]
                )

            with page.expect_response(checks_next_page) as scanned:
                with delayed_requests(page, pattern) as pending:
                    open_request(request_id)
                    expect(page.locator("#repeat-status")).to_have_text("Проверка повторов…")
                    assert len(pending) == 1
                    page.locator("#member-next").click()
                    expect(row(40)).to_be_visible()
            assert scanned.value.ok
            expect(page.locator("#repeat-status")).to_contain_text("Проверено назначений:")

            def close_previous_issue():
                item_id = next(
                    item
                    for employee, item in persisted(request_id)["pairs"]
                    if employee == next_employee
                )
                previous = services.create_request(
                    organization_id=data["organization"], actor=actor
                )
                save_draft(
                    request_id=previous.pk,
                    actor=actor,
                    expected_version=previous.version,
                    members=[{"employee_id": next_employee, "item_ids": [item_id]}],
                    finish=True,
                )

            database_call(close_previous_issue)
            open_request(request_id)
            expect(page.locator("#repeat-status")).to_contain_text("Проверено назначений:")
            with page.expect_response(checks_next_page) as scanned:
                with delayed_requests(page, pattern):
                    page.locator("#member-filter").select_option("repeat")
                    page.locator("#member-query").fill("RC-0040")
                    expect(page.locator("#member-empty")).to_contain_text(
                        "Проверка ещё не охватила весь состав"
                    )
                    expect(page.locator("#select-filtered")).to_be_disabled()
            assert scanned.value.ok
            expect(row(40)).to_be_visible()
            expect(page.locator("#select-filtered")).to_be_enabled()
            expect(row(40).locator("[data-member-repeat]")).to_be_visible()

            page.route(pattern, lambda route: route.abort("connectionfailed"), times=1)
            page.locator("#check-repeats").click()
            expect(page.locator("#repeat-status")).to_contain_text("Проверка не выполнена")
            expect(page.locator("#select-filtered")).to_be_disabled()
            page.locator("#check-repeats").click()
            expect(row(40).locator("[data-member-repeat]")).to_be_visible()

        def close_and_reopen():
            request_id = data["extra"]["completion"]
            open_request(request_id)
            assignment = open_assignment(0)
            preview(assignment, item_ids[3])
            apply(assignment)
            before = database_call(lambda: persisted(request_id))
            assert before["members"] == 3
            page.get_by_role("button", name="Завершить заявку").click()
            modal = page.locator("#finish-modal")
            expect(modal.locator("#finish-summary")).to_contain_text("будет исключено: 1")
            audit_state("finish-confirmation")
            modal.get_by_role("checkbox").check()
            modal.get_by_role("button", name="Завершить", exact=True).click()
            expect(page.get_by_text("Только просмотр")).to_be_visible()
            assert (
                compare_database(request_id, {*before["pairs"], (data["people"][0], item_ids[3])})[
                    "members"
                ]
                == 2
            )
            expect(page.locator("#select-page")).to_have_count(0)
            modal = page.locator("#reopen-modal")
            bootstrap_transition(
                modal, "shown.bs.modal", page.get_by_role("button", name="Вернуть в работу").click
            )
            expect(modal.locator("#reopen-reason")).to_be_focused()
            audit_state("reopen-confirmation")
            reason = "Исправление преждевременного завершения"
            modal.locator("#reopen-reason").fill(reason)
            expect(modal.locator("#reopen-reason")).to_have_value(reason)
            modal.get_by_role("checkbox").check()
            with page.expect_response(
                lambda response: response.url.endswith(f"/requests/{request_id}/reopen/")
            ) as reopened:
                modal.get_by_role("button", name="Вернуть в работу").click()
            assert reopened.value.ok and reopened.value.request.post_data_json["reason"] == reason
            expect(page.locator("#save-draft")).to_be_disabled()
            expect(page.locator("#member-total")).to_have_text("Сотрудников: 2")
            expect(page.locator("tr[data-member-id]")).to_have_count(2)
            page.get_by_role("button", name="История операций").click()
            expect(page.locator("#event-results")).to_contain_text(
                "Исправление преждевременного завершения"
            )
            audit_state("operation-log-after-swap")
            assert database_call(lambda: persisted(request_id))["status"] == "draft"
            page.get_by_role("button", name="Закрыть историю").click()

        def navigation_and_failures():
            nonlocal reject_navigation
            request_id = data["extra"]["network"]
            endpoint = f"{base}/workwear/api/ui/requests/{request_id}/sync/"
            initial = database_call(lambda: persisted(request_id))
            open_request(request_id)
            assignment = open_assignment(0)
            audit_state("assignment-dialog")
            preview(assignment, item_ids[3])
            audit_state("assignment-preview")
            apply(assignment)
            new_pairs = {*initial["pairs"], (data["people"][0], item_ids[3])}
            expected_http.append((500, endpoint))
            page.route(
                endpoint,
                lambda route: route.fulfill(status=500, content_type="application/json", body="{}"),
                times=1,
            )
            page.locator("#save-draft").click()
            expect(
                page.get_by_role("alert").filter(has_text="Сервер не подтвердил операцию")
            ).to_be_visible()
            audit_state("network-error")
            assert database_call(lambda: persisted(request_id)) == initial
            save(request_id, new_pairs)

            assignment = open_assignment(0)
            preview(assignment, item_ids[3], remove=True)
            apply(assignment)
            page.route(endpoint, lambda route: route.abort("connectionfailed"), times=1)
            page.locator("#save-draft").click()
            expect(
                page.get_by_role("alert").filter(has_text="Сервер не подтвердил операцию")
            ).to_be_visible()
            assert database_call(lambda: persisted(request_id))["pairs"] == sorted(new_pairs)
            save(request_id, set(initial["pairs"]))

            assignment = open_assignment(0)
            preview(assignment, item_ids[3])
            apply(assignment)
            reads = f"{base}/workwear/api/requests/{request_id}/?view=composition"
            page.route(reads, lambda route: route.abort("connectionfailed"), times=1)
            posted = []

            def record_write(request):
                if request.url == endpoint and request.method == "POST":
                    posted.append(request.url)

            page.on("request", record_write)
            page.locator("#save-draft").click()
            expect(
                page.get_by_role("alert").filter(has_text="Сохранение подтверждено")
            ).to_be_visible()
            assert database_call(lambda: persisted(request_id))["pairs"] == sorted(new_pairs)
            page.reload()
            expect(page.locator("#save-draft")).to_be_disabled()
            assert posted == [endpoint]

            assignment = open_assignment(0)
            preview(assignment, item_ids[3], remove=True)
            apply(assignment)
            reject_navigation = True
            page.locator("#registry-back").click()
            expect(page.locator("#draft-status")).to_have_text("Есть несохранённые изменения")
            assert dialog_types[-1] == "beforeunload"
            reject_navigation = False
            page.reload()
            assert database_call(lambda: persisted(request_id))["pairs"] == sorted(new_pairs)

            assignment = open_assignment(0)
            preview(assignment, item_ids[3], remove=True)
            apply(assignment)

            def save_another_version(route):
                def complete():
                    just_saved = persisted(request_id)
                    return save_draft(
                        request_id=request_id,
                        actor=actor,
                        expected_version=just_saved["version"],
                        members=[
                            {"employee_id": data["people"][0], "item_ids": [item_ids[0]]},
                            {"employee_id": data["people"][1], "item_ids": [item_ids[2]]},
                        ],
                        finish=True,
                    )

                database_call(complete)
                route.continue_()

            page.route(reads, save_another_version, times=1)
            page.locator("#save-draft").click()
            expect(
                page.get_by_role("alert").filter(has_text="Появилась более новая версия заявки")
            ).to_be_visible()
            expect(page.locator("#save-draft")).to_be_disabled()
            assert database_call(lambda: persisted(request_id))["status"] == "closed"
            assert posted == [endpoint, endpoint]

        def stale_version():
            request_id = data["extra"]["conflict"]
            open_request(request_id)
            before = database_call(lambda: persisted(request_id))
            assignment = open_assignment(0)
            preview(assignment, item_ids[3])
            apply(assignment)
            remote = [
                {"employee_id": data["people"][0], "item_ids": [item_ids[0], item_ids[4]]},
                {"employee_id": data["people"][1], "item_ids": [item_ids[2]]},
            ]
            database_call(
                lambda: save_draft(
                    request_id=request_id,
                    actor=actor,
                    expected_version=before["version"],
                    members=remote,
                )
            )
            committed = database_call(lambda: persisted(request_id))
            endpoint = f"{base}/workwear/api/ui/requests/{request_id}/sync/"
            expected_http.append((409, endpoint))
            page.locator("#save-draft").click()
            expect(
                page.get_by_role("alert").filter(has_text="Локальные изменения остались")
            ).to_be_visible()
            audit_state("version-conflict")
            expect(page.locator("#save-draft")).to_be_disabled()
            assert database_call(lambda: persisted(request_id)) == committed
            page.reload()
            expect(page.locator("#member-total")).to_have_text("Сотрудников: 2")
            compare_database(request_id, set(committed["pairs"]))

        def journal_and_snapshots():
            request_id = data["extra"]["journal"]
            open_request(request_id)
            page.get_by_role("button", name="История операций").click()
            journal = page.locator("#event-results")
            expect(journal).to_contain_text(data["journal_reason"])
            expect(journal.locator("img")).to_have_count(0)
            assert page.evaluate("window.rcAuditXss === undefined")
            page.locator("#events-next").click()
            expect(journal).to_contain_text("Заявка создана")
            page.locator("#events-previous").click()
            expect(journal).to_contain_text("Заявка возвращена в работу")
            page.get_by_role("button", name="Закрыть историю").click()

            request_id = data["extra"]["snapshots"]
            open_request(request_id)
            old_name = data["items"][0]["name"]
            item_href = f"{base}/admin/workwear/workwearitem/{item_ids[0]}/change/"
            admin = context.new_page()
            admin.goto(item_href)
            admin.locator('[name="name"]').fill("Новое имя позиции")
            admin.locator('[name="category"]').fill("Новая категория")
            admin.locator('[name="validity_days"]').fill("90")
            admin.locator('[name="_save"]').click()
            expect(admin.locator("#changelist")).to_be_visible()
            open_request(request_id)
            assignment = open_assignment(1)
            preview(assignment, item_ids[0])
            apply(assignment)
            before = database_call(lambda: persisted(request_id))
            save(request_id, {*before["pairs"], (data["people"][1], item_ids[0])})
            admin.goto(item_href)
            admin.locator('[name="is_active"]').uncheck()
            admin.locator('[name="_save"]').click()
            expect(admin.locator("#changelist")).to_be_visible()
            admin.close()
            page.get_by_role("button", name="Завершить заявку").click()
            modal = page.locator("#finish-modal")
            modal.get_by_role("checkbox").check()
            modal.get_by_role("button", name="Завершить", exact=True).click()
            expect(page.get_by_text("Только просмотр")).to_be_visible()
            expect(row(0)).to_contain_text(old_name)
            row(1).locator("[data-member-detail]").click()
            expect(page.locator("#employee-assignments")).to_contain_text("Новое имя позиции")
            expect(page.locator("#employee-assignments")).to_contain_text(
                "Новая категория · 90 дн."
            )
            close_editor()

        def historical_and_http():
            from workwear.models import Employee

            previous = database_call(
                lambda: make_historical_request(
                    employee=Employee.objects.get(pk=data["people"][0]),
                    item=WorkwearItem.objects.get(pk=item_ids[5]),
                    actor=actor,
                    issue_date=timezone.localdate() - timedelta(days=12),
                )
            )
            open_request(data["request"])
            assignment = open_assignment(0)
            preview(assignment, item_ids[5])
            expect(assignment.locator("#assignment-preview")).to_contain_text(
                f"Заявка № {previous.pk}"
            )
            assignment.get_by_role("button", name="Отмена").click()
            if race:
                open_request(race["request_id"])
                expect(page.locator("[data-member-repeat]:visible")).to_have_count(1)
                stored = compare_database(
                    race["request_id"], {(race["employee_id"], race["item_id"])}
                )
                assert stored["version"] == 2 and stored["members"] == 1 and stored["events"] == 2

        def delete_draft():
            open_request(data["extra"]["lookup"])
            page.get_by_role("button", name="Удалить черновик").click()
            modal = page.locator("#delete-modal")
            expect(modal).to_be_visible()
            audit_state("delete-confirmation")
            modal.get_by_role("checkbox").check()
            modal.get_by_role("button", name="Удалить черновик").click()
            expect(page.get_by_role("heading", name="Заявки на спецодежду")).to_be_visible()
            assert not database_call(
                lambda: Request.objects.filter(pk=data["extra"]["lookup"]).exists()
            )
            response = page.request.get(
                f"{base}/workwear/requests/{data['extra']['lookup']}/events/"
            )
            assert response.ok and "Черновик удалён" in response.text()

        def benchmarks():
            measures = []
            for size, request_id in data["benchmarks"].items():
                start = perf_counter()
                response = open_request(request_id)
                expect(page.locator("tr[data-member-id]")).to_have_count(min(size, 40))
                opened = perf_counter() - start
                html_bytes = len(response.body())
                if size > 40:
                    page.locator("#member-next").click()
                    expect(row(40)).to_be_visible()
                    page.locator("#member-previous").click()
                source = database_call(lambda: persisted(request_id))
                assert len(source["pairs"]) == size * 30
                page.locator("#select-filtered").click()
                expect(page.locator("#selection-total")).to_have_text(f"Выбрано: {size}")
                assignment = open_assignment()
                preview(assignment, item_ids[4], remove=True)
                apply(assignment)
                expected = {
                    (employee, item) for employee, item in source["pairs"] if item != item_ids[4]
                }
                start = perf_counter()
                saved = save(request_id, expected)
                assert saved["members"] == size and saved["version"] == source["version"] + 1
                measures.append(
                    {
                        "employees": size,
                        "assignments": len(saved["pairs"]),
                        "open_seconds": round(opened, 3),
                        "save_seconds": round(perf_counter() - start, 3),
                        "html_bytes": html_bytes,
                        "open_sql": int(response.headers["x-veqta-test-sql"]),
                    }
                )
                print("Профиль Workwear", measures[-1], flush=True)
            (artifacts / "workwear-performance.json").write_text(
                json.dumps(measures, ensure_ascii=False, indent=2)
            )
            assert (
                max(m["open_sql"] for m in measures) - min(m["open_sql"] for m in measures) <= 2
            ), measures

        scenarios = [
            (
                "portal-and-workwear",
                lambda: check_ui(
                    browser,
                    server,
                    data,
                    VIEWPORTS,
                    artifacts,
                    axe_script,
                    ui_baseline,
                    server_options,
                ),
            ),
            ("historical-repeat-and-http", historical_and_http),
            ("employee-lookup-and-selection", lookup),
            ("repeat-check-after-pagination", repeat_checks_follow_page),
            ("complete-reopen-and-history", close_and_reopen),
            ("network-and-unsaved-draft", navigation_and_failures),
            ("version-conflict", stale_version),
            ("journal-and-snapshots", journal_and_snapshots),
            ("draft-deletion", delete_draft),
            ("large-requests", benchmarks),
        ]
        for name, scenario in scenarios:
            started = perf_counter()
            try:
                scenario()
                results.append(
                    {
                        "scenario": name,
                        "status": "passed",
                        "seconds": round(perf_counter() - started, 3),
                    }
                )
                print(f"Workwear · {name} — успешно", flush=True)
            except Exception as error:
                results.append({"scenario": name, "status": "failed", "error": str(error)})
                print(f"Workwear · {name} — ошибка {error}", flush=True)
                page.screenshot(path=artifacts / f"{name}-failure.png", animations="disabled")
                break
        summary = {
            "browser": engine,
            "version": browser.version,
            "results": results,
            "javascript_errors": errors,
            "http_errors": failures,
            "expected_http_errors": expected_http,
        }
        (artifacts / "workwear-results.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2)
        )
        (artifacts / "state-accessibility.json").write_text(
            json.dumps(audits, ensure_ascii=False, indent=2)
        )
        assert not errors, errors
        assert sorted(failures) == sorted(expected_http), summary
        assert len(results) == len(scenarios) and all(r["status"] == "passed" for r in results), (
            summary
        )
        browser.close()
