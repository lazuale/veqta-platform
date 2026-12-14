"""Приёмочные проверки конкурентной записи и интерфейса на временной базе."""

import argparse
import os
import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from threading import Barrier
from time import perf_counter
from uuid import uuid4

from .browser_support import live_server, sign_in


def check_race(actor, people, items):
    """Проверяем гонку двух пользователей за одну пару сотрудник–позиция."""
    from django.contrib.auth import get_user_model
    from django.db import connections

    from workwear import services
    from workwear.models import RequestAssignment, WorkwearEvent
    from workwear.services import save_draft

    from .factories import make_user

    person, item = people[0], items[0]
    req = services.create_request(organization_id=person.organization_id, actor=actor)
    users = [actor.pk, make_user().pk]
    barrier = Barrier(2)
    members = [{"employee_id": person.pk, "item_ids": [item.pk]}]

    def worker(user_id):
        try:
            user = get_user_model().objects.get(pk=user_id)
            barrier.wait(timeout=10)
            save_draft(
                request_id=req.pk,
                actor=user,
                expected_version=1,
                members=members,
            )
            return "saved"
        except services.WorkwearConflict:
            return "conflict"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(worker, users))
    assert sorted(results) == ["conflict", "saved"], results

    req.refresh_from_db()
    pairs = list(
        RequestAssignment.objects.filter(
            request_employee__request_id=req.pk,
        ).values_list("request_employee__employee_id", "item_id")
    )
    assert req.version == 2 and req.members.count() == 1
    assert pairs == [(person.pk, item.pk)], pairs
    assert WorkwearEvent.objects.filter(request_number=req.pk).count() == 2
    print(
        "Конкурентное сохранение двух пользователей: одна и та же пара; "
        "одна запись, один конфликт версии, история без частичных изменений",
        flush=True,
    )


def check_parallel_load(organization_id, employee_ids, item_ids, users=8):
    from django.contrib.auth import get_user_model
    from django.db import connections
    from django.test.utils import CaptureQueriesContext

    from workwear import services
    from workwear.models import RequestAssignment, WorkwearEvent
    from workwear.services import save_draft

    from .factories import make_user

    actors = [make_user() for _ in range(users)]
    requests = [
        (user.pk, services.create_request(organization_id=organization_id, actor=user).pk)
        for user in actors
    ]
    barrier = Barrier(users)
    members = [{"employee_id": person, "item_ids": item_ids} for person in employee_ids]

    def worker(arguments):
        connection = connections["default"]
        connection.settings_dict = {
            **connection.settings_dict,
            "USER": "svc_platform_dev",
            "PASSWORD": os.environ["DB_RUNTIME_PASSWORD"],
        }
        try:
            user_id, request_id = arguments
            user = get_user_model().objects.get(pk=user_id)
            barrier.wait(timeout=15)
            started = perf_counter()
            with CaptureQueriesContext(connection) as queries:
                result = save_draft(
                    request_id=request_id, actor=user, expected_version=1, members=members
                )
            seconds = perf_counter() - started
            count = RequestAssignment.objects.filter(
                request_employee__request_id=request_id
            ).count()
            assert count == len(employee_ids) * len(item_ids) and result.version == 2
            assert WorkwearEvent.objects.filter(request_number=request_id).count() == 2
            return {"seconds": round(seconds, 3), "sql_queries": len(queries), "assignments": count}
        finally:
            connections.close_all()

    started = perf_counter()
    with ThreadPoolExecutor(max_workers=users) as pool:
        results = list(pool.map(worker, requests))
    report = {
        "users": users,
        "employees_per_user": len(employee_ids),
        "items_per_employee": len(item_ids),
        "total_seconds": round(perf_counter() - started, 3),
        "sessions": results,
        "scope": "concurrent application-role service transactions; local PostgreSQL",
    }
    print(
        f"Параллельные прикладные сеансы: {users} × {len(employee_ids)} × {len(item_ids)} — успешно",
        flush=True,
    )
    return report


def check_http_load(server, organization_id, employee_ids, item_ids):
    import json
    import ssl
    import urllib.error
    import urllib.parse
    import urllib.request
    from http.cookiejar import CookieJar

    from .browser_support import database_call
    from .browser_workwear import persisted
    from .factories import make_user

    def identities():
        result = []
        for _ in range(8):
            actor = make_user()
            password = secrets.token_urlsafe(32)
            actor.set_password(password)
            actor.save(update_fields=["password"])
            result.append((actor.username, password))
        return result

    users = database_call(identities)
    base = server.url
    context = ssl.create_default_context(cafile=str(server.ca_file)) if server.ca_file else None

    class Session:
        def __init__(self):
            self.cookies = CookieJar()
            self.opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}),
                urllib.request.HTTPCookieProcessor(self.cookies),
                urllib.request.HTTPSHandler(context=context),
            )
            self.csrf = None
            self.measurements = []

        def request(self, method, path, *, data=None, form=None):
            headers = {"Referer": base + "/workwear/", "Origin": base}
            if self.csrf:
                headers["X-CSRFToken"] = self.csrf
            body = None
            if data is not None:
                body = json.dumps(data).encode()
                headers["Content-Type"] = "application/json"
            elif form is not None:
                body = urllib.parse.urlencode(form).encode()
                headers["Content-Type"] = "application/x-www-form-urlencoded"
                headers["Referer"] = base + "/login/"
            started = perf_counter()
            request = urllib.request.Request(base + path, body, headers, method=method)
            try:
                response = self.opener.open(request, timeout=45)
            except urllib.error.HTTPError as error:
                response = error
            with response:
                payload = response.read()
                record = {
                    "method": method,
                    "path": path,
                    "status": response.status,
                    "seconds": round(perf_counter() - started, 3),
                    "response_bytes": len(payload),
                    "sql_queries": int(response.headers.get("X-Veqta-Test-SQL", "0")),
                    "database_role": response.headers.get("X-Veqta-Test-DB-User"),
                }
                self.measurements.append(record)
                result = (
                    json.loads(payload)
                    if response.headers.get_content_type() == "application/json"
                    else None
                )
                return response.status, result

        def login(self, username, password):
            assert self.request("GET", "/login/")[0] == 200
            token = next(cookie.value for cookie in self.cookies if cookie.name == "veqta_dev_csrf")
            assert (
                self.request(
                    "POST",
                    "/login/",
                    form={"username": username, "password": password, "csrfmiddlewaretoken": token},
                )[0]
                == 200
            )
            status, session = self.request("GET", "/workwear/api/session/")
            assert status == 200 and session["username"] == username
            self.csrf = session["csrf_token"]
            if server.ca_file:
                assert all(
                    cookie.secure
                    for cookie in self.cookies
                    if cookie.name in {"veqta_dev_csrf", "veqta_dev_session"}
                )

        def create(self):
            status, body = self.request(
                "POST", "/workwear/api/requests/", data={"organization_id": organization_id}
            )
            assert status == 201, (status, body)
            return body["request"]["id"]

    members = [{"employee_id": person, "item_ids": item_ids} for person in employee_ids]
    expected = sorted((person, item) for person in employee_ids for item in item_ids)
    barrier = Barrier(8)

    def worker(identity):
        client = Session()
        client.login(*identity)
        request_id = client.create()
        barrier.wait(timeout=30)
        status, body = client.request(
            "POST",
            f"/workwear/api/ui/requests/{request_id}/sync/",
            data={"expected_version": 1, "members": members, "finish": False},
        )
        saving = client.measurements[-1].copy()
        assert status == 200 and body["version"] == 2 and body["changed"] is True, (status, body)
        assert saving["database_role"] == "svc_platform_dev", saving
        status, stored = client.request("GET", f"/workwear/api/requests/{request_id}/")
        assert status == 200
        pairs = sorted(
            (member["employee_id"], assignment["item_id"])
            for member in stored["request"]["members"]
            for assignment in member["assignments"]
        )
        assert pairs == expected
        status, unchanged = client.request(
            "POST",
            f"/workwear/api/ui/requests/{request_id}/sync/",
            data={"expected_version": 2, "members": members, "finish": False},
        )
        assert status == 200 and unchanged["version"] == 2 and unchanged["changed"] is False
        return client, request_id, saving

    started = perf_counter()
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(worker, users))
    elapsed = perf_counter() - started
    for _, request_id, _ in results:
        stored = database_call(lambda: persisted(request_id))
        assert stored["pairs"] == expected and stored["version"] == 2 and stored["events"] == 2

    # Две независимые HTTP-сессии одновременно назначают одну и ту же пару.
    shared = results[0][0].create()
    employee_id, item_id = employee_ids[0], item_ids[0]
    pair = {"employee_id": employee_id, "item_id": item_id}

    def read_warning(client):
        status, body = client.request(
            "POST",
            f"/workwear/api/ui/requests/{shared}/repeat-scan/",
            data={"pairs": [pair]},
        )
        assert status == 200, (status, body)
        assert len(body["warnings"]) == 1, body["warnings"]
        warning = body["warnings"][0]
        assert warning["employee_id"] == employee_id
        assert warning["item_id"] == item_id
        assert warning["remaining_days"] > 0
        return warning

    warnings_before = [read_warning(results[index][0]) for index in (0, 1)]
    assert warnings_before[0] == warnings_before[1], warnings_before

    race = Barrier(2)

    def race_worker(index):
        client = results[index][0]
        race.wait(timeout=15)
        return client.request(
            "POST",
            f"/workwear/api/ui/requests/{shared}/sync/",
            data={
                "expected_version": 1,
                "finish": False,
                "members": [{"employee_id": employee_id, "item_ids": [item_id]}],
            },
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(race_worker, (0, 1)))
    statuses = [status for status, _ in outcomes]
    assert sorted(statuses) == [200, 409], outcomes
    loser = next(body for status, body in outcomes if status == 409)
    assert loser["error"]["code"] == "stale_version", loser

    stored = database_call(lambda: persisted(shared))
    assert stored["version"] == 2 and stored["members"] == 1
    assert stored["events"] == 2
    assert stored["pairs"] == [(employee_id, item_id)]

    # Обе сессии после гонки читают один результат и повторно получают предупреждение.
    for client in (results[0][0], results[1][0]):
        status, body = client.request("GET", f"/workwear/api/requests/{shared}/")
        assert status == 200, (status, body)
        pairs = sorted(
            (member["employee_id"], assignment["item_id"])
            for member in body["request"]["members"]
            for assignment in member["assignments"]
        )
        assert pairs == [(employee_id, item_id)], pairs
        assert read_warning(client) == warnings_before[0]

    report = {
        "users": 8,
        "employees_per_user": len(employee_ids),
        "items_per_employee": len(item_ids),
        "total_seconds_including_authentication": round(elapsed, 3),
        "sync_responses": [r[2] for r in results],
        "request_count": sum(len(r[0].measurements) for r in results),
        "tls_verified": bool(server.ca_file),
        "database_pairs_per_user": len(expected),
        "idempotent_repeats": 8,
        "shared_request_conflict": {
            "request_id": shared,
            "employee_id": employee_id,
            "item_id": item_id,
            "statuses": statuses,
            "version": stored["version"],
            "members": stored["members"],
            "assignments": len(stored["pairs"]),
            "events": stored["events"],
            "partial_changes": False,
            "warning_before_both": True,
            "warning_after_both": True,
        },
        "scope": "isolated HTTP acceptance; eight authenticated users; not a production capacity estimate",
    }
    print(
        f"HTTP-приёмка: 8 пользователей × {len(employee_ids)} × {len(item_ids)}; "
        "конкурентная запись одной пары, предупреждение и конфликт 200/409 — успешно",
        flush=True,
    )
    return report


def check_registry(page, base, actor, organization_id, organization_name):
    from django.contrib.auth import get_user_model
    from playwright.sync_api import expect

    from workwear.models import (
        Employee,
        EmployeeImport,
        Request,
        RequestAssignment,
        RequestEmployee,
        WorkwearEvent,
        WorkwearItem,
    )
    from workwear.services import create_request

    from .browser_support import database_call

    page_size = 30

    def seed():
        previous_count = Request.objects.count()
        for _ in range(page_size):
            create_request(organization_id=organization_id, actor=actor)

        historical_actor, created = get_user_model().objects.get_or_create(
            username="historical_import",
            defaults={"is_active": False, "is_staff": False, "is_superuser": False},
        )
        if created:
            historical_actor.set_unusable_password()
            historical_actor.save(update_fields=["password"])
        elif (
            historical_actor.is_active
            or historical_actor.is_staff
            or historical_actor.is_superuser
            or historical_actor.has_usable_password()
        ):
            raise AssertionError(
                "Служебная учётная запись исторического импорта должна быть отключена"
            )

        employee = Employee.objects.filter(organization_id=organization_id).order_by("pk").first()
        if employee is None:
            snapshot = EmployeeImport.objects.order_by("-accepted_at", "-pk").first()
            if snapshot is None:
                raise AssertionError("Нет принятой кадровой выгрузки для исторического теста")
            employee = Employee.objects.create(
                employee_guid=uuid4(),
                personnel_number="HIST-TEST-0001",
                full_name="Исторический сотрудник теста",
                organization_id=organization_id,
                last_seen_import=snapshot,
            )
        item = WorkwearItem.objects.filter(is_active=True).order_by("pk").first()
        historical = Request.objects.create(
            organization_id=organization_id, created_by=historical_actor
        )
        member = RequestEmployee.objects.create(
            request=historical,
            employee=employee,
            organization_id=organization_id,
        )
        RequestAssignment.objects.create(request_employee=member, item=item)
        Request.objects.filter(pk=historical.pk).update(
            status="historical",
            historical_date=date(2026, 1, 1),
            version=2,
        )
        WorkwearEvent.objects.create(
            request_number=historical.pk,
            event_type="historical_imported",
            actor=historical_actor,
            actor_username="historical_import",
            details={
                "source_file": "veqta_workwear_legacy_2026.csv",
                "source_sha256": "0" * 64,
                "batch_sha256": "1" * 64,
                "historical_date": "2026-01-01",
                "members": 1,
                "assignments": 1,
            },
        )
        return previous_count + page_size + 1, historical.pk

    total, historical_id = database_call(seed)
    page.goto(base + "/workwear/")
    rows = page.locator("#registry-results tbody tr")
    counter = page.locator("#registry-results [role='status']")
    organization = page.get_by_label("Организация", exact=True)
    status = page.get_by_label("Состояние", exact=True)
    search = page.get_by_role("searchbox")
    submit = page.locator("#workwear-registry form").get_by_role("button", name="Показать заявки", exact=True)

    def results(matched, shown):
        expect(counter).to_contain_text(f"Найдено: {matched}")
        expect(rows).to_have_count(shown)

    results(total, page_size)
    with page.expect_response(
        lambda response: "/workwear/?" in response.url and "offset=30" in response.url
    ) as listing:
        page.get_by_role("link", name="Следующая").click()
    assert "<html" not in listing.value.text()
    results(total, total - page_size)
    expect(rows.first.locator("svg")).to_have_attribute("aria-hidden", "true")
    page.go_back()
    results(total, page_size)
    page.go_forward()
    results(total, total - page_size)
    page.reload()
    results(total, total - page_size)
    page.get_by_role("link", name="Предыдущая").click()
    results(total, page_size)

    organization.select_option(str(organization_id))
    submit.click()
    results(page_size + 1, page_size)
    status.select_option("closed")
    submit.click()
    results(0, 0)
    status.select_option("historical")
    submit.click()
    results(1, 1)
    historical = rows.filter(
        has=page.get_by_role("link", name=f"Открыть заявку {historical_id}", exact=True)
    )
    expect(historical).to_contain_text("01.01.2026")
    historical.get_by_role("link").click()
    expect(page.get_by_text("Только просмотр")).to_be_visible()
    expect(page.get_by_text("Дата заявки 01.01.2026", exact=False)).to_contain_text("Импортировано")
    for action in (
        "Сохранить",
        "Завершить заявку",
        "Вернуть в работу",
        "Удалить черновик",
        "Добавить сотрудников",
    ):
        expect(page.get_by_role("button", name=action, exact=True)).to_have_count(0)
    page.get_by_role("button", name="История операций").click()
    expect(page.locator("#event-results")).to_contain_text("Историческая заявка загружена")
    expect(page.locator("#event-results")).to_contain_text("Дата заявки: 01.01.2026")
    page.get_by_role("button", name="Закрыть историю").click()
    page.get_by_role("link", name="К реестру").click()
    expect(status).to_have_value("historical")
    expect(organization).to_have_value(str(organization_id))
    page.get_by_role("link", name="Сбросить фильтры").click()
    results(total, page_size)

    search.fill(organization_name)
    submit.click()
    results(page_size + 1, page_size)
    search.fill("Учебный запрос без совпадений")
    submit.click()
    results(0, 0)
    expect(page.get_by_role("heading", name="Заявки не найдены", exact=True)).to_be_visible()
    expect(page.get_by_text("Измените условия поиска или сбросьте фильтры.", exact=True)).to_be_visible()
    page.get_by_role("link", name="Сбросить фильтры").click()

    page.get_by_label("С даты").fill("2026-01-01")
    page.get_by_label("По дату").fill("2026-01-01")
    submit.click()
    results(1, 1)
    page.get_by_label("С даты").fill("2026-01-02")
    with page.expect_response(
        lambda response: response.status == 400 and "/workwear/?" in response.url
    ) as invalid:
        submit.click()
    expect(
        page.get_by_role("alert", name="").filter(has_text="Начало периода позже окончания")
    ).to_be_visible()
    page.get_by_label("С даты").fill("")
    page.get_by_label("По дату").fill("")
    submit.click()
    results(total, page_size)
    print(
        "Реестр: серверная выдача, история URL, даты, поиск, права исторической заявки и ошибка периода — успешно",
        flush=True,
    )
    return invalid.value.status, invalid.value.url


def check_browser(actor, people, executable, engine, server, *, artifacts, axe_script):
    from playwright.sync_api import expect, sync_playwright

    password = secrets.token_urlsafe(32)
    actor.set_password(password)
    actor.save(update_fields=["password"])
    with sync_playwright() as playwright:
        base = server.url
        options = {"headless": True}
        if executable:
            options["executable_path"] = executable
        browser = getattr(playwright, engine).launch(**options)
        page = browser.new_page(
            viewport={"width": 1440, "height": 1000}, ignore_https_errors=server.ca_file is not None
        )
        page.set_default_timeout(10000)
        errors, failures = [], []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on(
            "response",
            lambda response: (
                failures.append((response.status, response.url)) if response.status >= 400 else None
            ),
        )
        sign_in(page, base, actor.username, password)
        if server.ca_file:
            session_cookie = next(
                cookie
                for cookie in page.context.cookies(base)
                if cookie["name"] == "veqta_dev_session"
            )
            assert (
                session_cookie["secure"]
                and session_cookie["httpOnly"]
                and session_cookie["sameSite"] == "Lax"
            )
            print("Сессионная cookie через HTTPS: Secure, HttpOnly, SameSite=Lax — успешно")
        page.goto(base + "/profile/")
        expect(page.locator("h1")).to_have_text("Профиль")
        expect(page.locator("dl")).to_contain_text(actor.username)
        page.locator('.vq-profile a[href="/password/change/"]').click()
        page.locator('[name="old_password"]').fill(password)
        new_password = secrets.token_urlsafe(32)
        page.locator('[name="new_password1"]').fill(new_password)
        page.locator('[name="new_password2"]').fill(new_password)
        page.get_by_role("button", name="Сохранить новый пароль").click()
        expect(page).to_have_url(base + "/password/change/done/")
        page.goto(base + "/")
        expect(page).to_have_url(base + "/")
        page.locator('a[href="/workwear/"]:visible').first.click()
        expect(page.locator("h1")).to_have_text("Заявки на спецодежду")
        page.goto(base + "/admin/workwear/organization/add/")
        page.locator('[name="name"]').fill("Организация из браузерного теста")
        page.locator('[name="external_id"]').fill(str(uuid4()))
        page.locator('[name="requests_enabled"]').check()
        page.locator('[name="_save"]').click()
        expect(page.locator("#changelist")).to_be_visible()
        page.goto(base + "/admin/workwear/workwearitem/add/")
        page.locator('[name="code"]').fill("BROWSER-90")
        page.locator('[name="name"]').fill("Позиция из браузерного теста")
        page.locator('[name="category"]').fill("Новая категория из Admin")
        page.locator('[name="validity_days"]').fill("90")
        page.locator('[name="sort_order"]').fill("0")
        page.locator('[name="is_active"]').check()
        page.locator('[name="_save"]').click()
        expect(page.locator("#changelist")).to_be_visible()
        metadata = page.request.get(base + "/workwear/api/ui/metadata/").json()
        assert any(
            item["code"] == "BROWSER-90" and item["validity_days"] == 90
            for item in metadata["items"]
        )
        added_org = next(
            org
            for org in metadata["organizations"]
            if org["label"] == "Организация из браузерного теста"
        )
        page.goto(base + "/workwear/")
        page.get_by_role("link", name="Новая заявка").click()
        expect(
            page.get_by_label("Организация").locator(f'option[value="{added_org["value"]}"]')
        ).to_have_text(added_org["label"])
        page.get_by_label("Организация").select_option(str(people[0].organization_id))
        page.get_by_role("button", name="Создать заявку").click()
        expect(page.get_by_role("heading", name="Состав заявки")).to_be_visible()
        draft_url = page.url

        expected_failure = check_registry(page, base, actor, added_org["value"], added_org["label"])
        failures.remove(expected_failure)

        for org in metadata["organizations"]:
            page.goto(base + f"/admin/workwear/organization/{org['value']}/change/")
            page.locator('[name="requests_enabled"]').uncheck()
            page.locator('[name="_save"]').click()
            expect(page.locator("#changelist")).to_be_visible()
        for catalog_item in metadata["items"]:
            if not catalog_item["is_active"]:
                continue
            page.goto(base + f"/admin/workwear/workwearitem/{catalog_item['id']}/change/")
            page.locator('[name="is_active"]').uncheck()
            page.locator('[name="_save"]').click()
            expect(page.locator("#changelist")).to_be_visible()
        page.goto(base + "/workwear/requests/new/")
        expect(page.get_by_role("button", name="Создать заявку")).to_be_disabled()
        expect(page.get_by_text("Нет организаций, для которых разрешены заявки.")).to_be_visible()
        page.goto(draft_url)
        expect(page.get_by_text("Нет активных позиций спецодежды", exact=False)).to_be_visible()

        page.goto(base + "/admin/auth/group/add/")
        page.locator('[name="name"]').fill("Группа браузерного теста")
        options = page.locator("#id_permissions_from option").evaluate_all(
            "nodes => nodes.map(n => ({value:n.value,label:n.textContent}))"
        )
        permission = next(
            item
            for item in options
            if "view" in item["label"].lower() and "заявка на спецодежду" in item["label"].lower()
        )
        page.locator("#id_permissions_from").select_option(permission["value"])
        page.locator("#id_permissions_add").click()
        page.locator('[name="_save"]').click()
        expect(page.locator("#changelist")).to_contain_text("Группа браузерного теста")
        page.goto(base + "/admin/auth/user/add/")
        page.locator('[name="username"]').fill("rc_browser_user")
        user_password = secrets.token_urlsafe(32)
        page.locator('[name="password1"]').fill(user_password)
        page.locator('[name="password2"]').fill(user_password)
        page.locator('[name="_save"]').click()
        expect(page.locator('[name="username"]')).to_have_value("rc_browser_user")
        page.locator("#id_groups_from").select_option(label="Группа браузерного теста")
        page.locator("#id_groups_add").click()
        page.locator('[name="_save"]').click()
        expect(page.locator("#changelist")).to_contain_text("rc_browser_user")
        reader_context = browser.new_context(ignore_https_errors=server.ca_file is not None)
        reader = reader_context.new_page()
        sign_in(reader, base, "rc_browser_user", user_password)
        reader.goto(base + "/workwear/")
        expect(reader.locator("h1")).to_have_text("Заявки на спецодежду")
        expect(reader.get_by_role("link", name="Новая заявка")).to_have_count(0)
        reader.goto(draft_url)
        expect(reader.get_by_text("Только просмотр")).to_be_visible()
        expect(reader.get_by_role("button", name="Сохранить", exact=True)).to_have_count(0)
        assert reader.request.get(base + "/workwear/requests/new/").status == 403
        reader_context.close()
        assert not errors, errors
        assert not failures, failures
        print(
            f"Браузер {browser.version}: вход, Portal, создание заявки, реестр, права и справочники Django Admin — успешно"
        )
        print(
            "Профиль, смена пароля, создание пользователя/группы и назначение штатного разрешения через Admin — успешно"
        )
        print(
            "Пустые состояния: создание без разрешённых организаций заблокировано, отсутствие активных СИЗ объяснено — успешно"
        )
        from .browser_tasks import check_task_ui

        check_task_ui(browser, server, artifacts, axe_script)
        browser.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", action="store_true")
    parser.add_argument("--browser-executable")
    parser.add_argument("--nginx-executable", help="Путь к изолированному Nginx для HTTPS-приёмки")
    parser.add_argument(
        "--http-load",
        action="store_true",
        help="Восемь одновременных HTTP-пользователей; требует --browser",
    )
    parser.add_argument("--engine", choices=["chromium", "firefox", "webkit"], default="chromium")
    parser.add_argument(
        "--axe-script", help="Локальный axe.min.js для расширенной проверки доступности"
    )
    parser.add_argument("--ui-baseline", help="Каталог исходной ревизии для сравнения снимков")
    parser.add_argument(
        "--artifacts", default="test-results/rc", help="Скриншоты и измерения браузера"
    )
    args = parser.parse_args()
    if args.http_load and not args.browser:
        parser.error("--http-load требует --browser")
    server_options = {"nginx_executable": args.nginx_executable}
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tests.settings")
    import django

    django.setup()
    from django.conf import settings
    from django.core.management import call_command
    from django.db import connection

    from config.database import verify_connection

    from .factories import make_employees, make_import, make_items, make_user

    if settings.SETTINGS_MODULE != "tests.settings":
        raise RuntimeError("Приёмка требует настройки одноразовой базы")
    if args.browser and not os.environ.get("DB_RUNTIME_PASSWORD"):
        raise RuntimeError("Браузерный сервер требует DB_RUNTIME_PASSWORD прикладной роли")
    verify_connection(connection, "test_veqta_dev", "svc_platform_dev_migrator")
    if connection.introspection.table_names():
        raise RuntimeError("Для приёмки требуется пустая test_veqta_dev")

    call_command("migrate", interactive=False, verbosity=0)
    actor, snapshot = make_user(), make_import()
    people, items = make_employees(snapshot), make_items()
    # Проверка сервисной гонки не зависит от браузерного движка.
    if not args.browser or args.engine == "chromium":
        from .browser_tasks import check_task_claim_race

        check_race(actor, people, items)
        check_task_claim_race()
    if args.browser:
        from .browser_workwear import check_workwear

        with live_server(
            **(server_options | {"artifacts": Path(args.artifacts) / "servers/application"})
        ) as server:
            check_browser(
                actor, people, args.browser_executable, args.engine, server,
                artifacts=Path(args.artifacts), axe_script=args.axe_script,
            )
            check_workwear(
                actor,
                args.browser_executable,
                Path(args.artifacts),
                args.engine,
                args.axe_script,
                server=server,
                server_options=server_options,
                http_load=args.http_load,
                ui_baseline=args.ui_baseline,
            )


if __name__ == "__main__":
    main()
