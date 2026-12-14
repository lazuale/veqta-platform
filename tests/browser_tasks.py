"""Проверяем конкурентное принятие и первый рабочий маршрут Tasks."""

from concurrent.futures import ThreadPoolExecutor
from secrets import token_urlsafe
from threading import Barrier
from uuid import uuid4

from django.db import connections
from django.test import Client
from django.urls import reverse

from directories.models import Direction
from tasks.models import TaskEvent, TaskStatus
from tasks.services import register_task

from .browser_support import database_call, sign_in
from .browser_ui import axe_report
from .test_tasks import task_employee


def check_task_claim_race():
    staff = [task_employee("view_task"), task_employee("view_task")]
    task = register_task(
        actor=staff[0],
        registration_key=uuid4(),
        status=TaskStatus.NEW,
        organizations=[],
        title="Сверить остатки ГСМ",
        description="Поручение на сверку за смену.",
        direction=Direction.objects.create(name="Сверка ГСМ"),
        result="",
    )
    barrier = Barrier(2)
    url = reverse("tasks:command", args=[task.pk, TaskEvent.Kind.TAKEN])

    def claim(actor):
        try:
            client = Client()
            client.force_login(actor)
            barrier.wait(timeout=10)
            response = client.post(url, {"version": task.version, "command_key": uuid4()})
            return response.status_code, actor.pk
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = sorted(pool.map(claim, staff))
    assert [status for status, _ in results] == [302, 409], results
    task.refresh_from_db()
    assert task.assignee_id == results[0][1] and task.status == TaskStatus.IN_PROGRESS
    assert task.events.get(kind=TaskEvent.Kind.TAKEN).actor_id == task.assignee_id
    print("Tasks: параллельное принятие — один ответственный, одно событие, один конфликт версии")


def _browser_fixtures():
    employee = task_employee("view_task", "add_task")
    employee.username = "analyst_tasks"
    password = token_urlsafe(24)
    employee.set_password(password)
    employee.save(update_fields=["username", "password"])
    direction, _ = Direction.objects.get_or_create(name="Путевые листы")
    return employee, password, direction


def check_task_ui(browser, server, artifacts, axe_script):
    from playwright.sync_api import expect

    employee, password, direction = database_call(_browser_fixtures)
    target = artifacts / "tasks"
    target.mkdir(parents=True, exist_ok=True)
    context = browser.new_context(ignore_https_errors=True, locale="ru-RU", reduced_motion="reduce")
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    task_title = "Проверить путевые листы по поручению участка"
    result = "Показания сверены, расхождения переданы на участок."

    try:
        sign_in(page, server.url, employee.username, password)
        page.locator("#platform-navigation").get_by_role("link", name="Задачи").click()
        expect(page.get_by_role("heading", name="Задачи")).to_be_visible()
        page.get_by_role("link", name="Зарегистрировать").click()
        page.get_by_label("Наименование").fill(task_title)
        page.get_by_label("Содержание и основание").fill("Поручение поступило по телефону.")
        page.get_by_label("Направление").select_option(str(direction.pk))
        page.screenshot(path=target / "registration.png")
        page.get_by_role("button", name="Оставить без ответственного").click()

        take = page.get_by_role("button", name="Принять в работу")
        take.focus()
        expect(take).to_be_focused()
        take.press("Enter")
        expect(page.get_by_text("Задача принята в работу", exact=True)).to_be_visible()
        page.get_by_label("Фактический результат").fill(result)
        page.get_by_role("button", name="Завершить").click()
        expect(page.get_by_text("Задача завершена", exact=True)).to_be_visible()
        expect(page.get_by_text(result)).to_be_visible()
        task_url = page.url

        page.get_by_role("link", name="К задачам").click()
        page.get_by_label("Поиск по названию").fill("путевые листы")
        with page.expect_response(
            lambda response: response.request.headers.get("hx-request")
        ) as request:
            page.get_by_role("button", name="Применить").click()
        assert request.value.ok
        expect(page.get_by_role("link", name=task_title)).to_be_visible()
        filtered_url = page.url
        assert "?q=" in filtered_url
        page.get_by_role("link", name=task_title).click()
        expect(page.get_by_text(result)).to_be_visible()
        page.get_by_role("link", name="К задачам").click()
        expect(page).to_have_url(filtered_url)

        for width in (1440, 768, 390, 320):
            page.set_viewport_size({"width": width, "height": 940})
            for name, url in (("registry", filtered_url), ("detail", task_url)):
                page.goto(url)
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (
                    name,
                    width,
                )
                if width in (1440, 390):
                    page.screenshot(path=target / f"{name}-{width}.png", full_page=True)
                    if axe_script:
                        audit = axe_report(page, axe_script)
                        assert not audit["violations"], audit
        assert not errors, errors
    finally:
        context.close()

    print(
        f"Tasks {browser.version}: регистрация, принятие, результат, HTMX и ширины 320–1440 — успешно"
    )
