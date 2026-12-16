"""G06.1: real Django HTTP, PostgreSQL and Chromium; explicit opt-in only."""
import os
import re
import time
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

from django.contrib.auth.models import Permission
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.urls import reverse
from django.utils import timezone

from directories.models import Direction
from tasks.models import TaskEvent, TaskStatus
from tasks.queries import workspace_counts
from tasks.services import apply_command, register_task
from tests.test_tasks import registration, worker


class WorkspaceBrowserTests(StaticLiveServerTestCase):
    def test_workspace(self):
        from playwright.sync_api import expect, sync_playwright

        output = Path(os.environ["BROWSER_ARTIFACT_DIR"])
        output.mkdir(parents=True, exist_ok=True)
        actor = worker("analyst_" + "longname" * 12)
        manager = worker("manager")
        reader = worker("reader")
        password = uuid4().hex
        for user in (actor, manager, reader):
            user.set_password(password)
            user.save(update_fields=["password"])
        actor.first_name = "Александр"
        actor.last_name = "Сотрудник " + "ДлиннаяФамилия" * 6
        actor.save(update_fields=["first_name", "last_name"])
        manager.user_permissions.add(Permission.objects.get(
            content_type__app_label="tasks", codename="change_task",
        ))
        reader.user_permissions.remove(Permission.objects.get(
            content_type__app_label="tasks", codename="add_task",
        ))
        for user in (actor, manager):
            user.user_permissions.add(Permission.objects.get(
                content_type__app_label="documents", codename="view_document",
            ))
        direction = Direction.objects.create(code="browser", name="Путевые листы")
        errors = []
        external = []
        failures = []

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            print(f"G06.1 Chromium {browser.version}; {os.getenv('GITHUB_SHA', 'local')}", flush=True)
            page = browser.new_page(viewport={"width": 1366, "height": 768}, locale="ru-RU")
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on("request", lambda request: external.append(request.url)
                    if not request.url.startswith(self.live_server_url + "/") else None)
            page.on("response", lambda response: failures.append(
                f"{response.status} {response.url}") if response.status >= 400 else None)

            def goto(name, args=None):
                page.goto(self.live_server_url + reverse(name, args=args))
                expect(page.locator("html")).to_have_attribute("data-vq-icons", "")

            def login(user):
                page.context.clear_cookies()
                page.goto(self.live_server_url + reverse("login"))
                page.locator('[name="username"]').fill(user.username)
                page.locator('[name="password"]').fill(password)
                page.get_by_role("button", name="Войти").click()
                expect(page.get_by_role("heading", name="Рабочий центр")).to_be_visible()
                expect(page.locator("html")).to_have_attribute("data-vq-icons", "")

            def screenshot(name):
                page.screenshot(path=output / f"{name}.png", full_page=True, animations="disabled")

            def no_overflow():
                sizes = page.evaluate("""() => ({
                    viewport: document.documentElement.clientWidth,
                    document: document.documentElement.scrollWidth,
                    body: document.body.scrollWidth
                })""")
                print(f"reflow {sizes}", flush=True)
                self.assertLessEqual(max(sizes["document"], sizes["body"]), sizes["viewport"])

            try:
                login(reader)
                screenshot("01-empty-reader-1366")
                expect(page.get_by_text("В этой выборке нет открытых задач.")).to_be_visible()
                expect(page.get_by_role("link", name="Зарегистрировать")).to_have_count(0)
                expect(page.get_by_role("link", name="Сводка", exact=True)).to_have_count(0)
                no_overflow()

                now = timezone.now()
                waiting = register_task(**registration(
                    actor, direction, status=TaskStatus.WAITING,
                    title="Сверка путевых листов — ожидание ответа участка",
                    wait_reason="Ожидается исправленный оригинал",
                    wait_until=now + timedelta(seconds=3), due_at=now - timedelta(hours=1),
                ))
                long_title = "Проверка " + "ДлинноеНаименованиеБезПробелов" * 7
                ongoing = register_task(**registration(
                    actor, direction, status=TaskStatus.IN_PROGRESS,
                    title=long_title, due_at=now + timedelta(days=1),
                ))
                register_task(**registration(manager, direction, title="Свободная задача"))
                register_task(**registration(
                    manager, direction, status=TaskStatus.IN_PROGRESS, title="Задача руководителя",
                ))
                apply_command(
                    task_id=ongoing.pk, actor=manager, kind=TaskEvent.Kind.COMMENT,
                    version=ongoing.version, command_key=uuid4(), text="Уточнение по сверке",
                )
                delay = (waiting.wait_until - timezone.now()).total_seconds()
                if delay > 0:
                    time.sleep(delay + 0.1)
                login(actor)
                expect(page.get_by_text("Срок контроля истёк")).to_be_visible()
                expect(page.get_by_role("link", name="Зарегистрировать")).to_be_visible()
                expect(page.get_by_role("link", name="Сводка", exact=True)).to_have_count(0)
                expect(page.get_by_role("link", name="Уведомления, непрочитанных 1")).to_be_visible()
                metrics = workspace_counts(actor, timezone.now())

                for width, height in ((1920, 1080), (1366, 768), (768, 1024), (390, 844), (320, 844)):
                    with self.subTest(viewport=f"{width}x{height}"):
                        page.set_viewport_size({"width": width, "height": height})
                        screenshot(f"02-workspace-{width}x{height}")
                        no_overflow()
                        self.assertTrue(page.get_by_role("link", name=long_title, exact=True).filter(
                            visible=True,
                        ).first.is_visible())
                        for scope, count in metrics.items():
                            expect(page.locator(f'.vq-metric[href$="scope={scope}"] strong')).to_have_text(str(count))

                page.set_viewport_size({"width": 1366, "height": 768})
                goto("home")
                page.keyboard.press("Tab")
                expect(page.locator(".vq-skip")).to_be_focused()
                self.assertTrue(page.locator(".vq-skip").is_visible())
                page.keyboard.press("Enter")
                expect(page.locator("#main")).to_be_focused()
                page.get_by_role("link", name="Общий поток").click()
                expect(page.get_by_role("link", name="Общий поток")).to_have_attribute("aria-current", "page")
                expect(page.get_by_role("link", name="Задача руководителя", exact=True).first).to_be_visible()
                page.locator('.vq-metric[href$="scope=overdue"]').click()
                expect(page.locator("nav[aria-label='Основная навигация'] a[aria-current='page']")).to_have_text("Задачи")
                expect(page.locator("nav[aria-label='Страницы задач']")).to_contain_text(f"из {metrics['overdue']}")
                page.locator("#id_q").fill("Сверка")
                with page.expect_response(lambda response: response.request.headers.get("hx-request") == "true") as swap:
                    page.locator("#task-filter-submit").click()
                self.assertEqual(swap.value.status, 200)
                expect(page.locator("#task-registry form #id_q")).to_have_value("Сверка")
                expect(page).to_have_url(re.compile(r"q="))
                expect(page.locator("#task-registry .vq-record-link").first).to_be_visible()
                page.locator("#task-registry .vq-record-link").first.click()
                expect(page).to_have_url(re.compile(r"/tasks/\d+/"))
                goto("home")
                page.get_by_role("link", name="Документы", exact=True).click()
                expect(page.locator("nav[aria-label='Основная навигация'] a[aria-current='page']")).to_have_text("Документы")
                goto("home")
                page.get_by_role("link", name="Уведомления, непрочитанных 1").click()
                expect(page.get_by_text("Не прочитано", exact=False)).to_be_visible()
                goto("home")
                menu = page.get_by_role("button", name=re.compile("Меню пользователя"))
                menu.click()
                expect(page.get_by_role("link", name="Профиль")).to_be_visible()
                page.keyboard.press("Escape")
                expect(menu).to_be_focused()

                page.set_viewport_size({"width": 390, "height": 844})
                nav = page.locator("#platform-navigation")
                opener = page.get_by_role("button", name="Открыть навигацию")
                opener.click()
                expect(nav).to_have_class(re.compile(r"\bshow\b"))
                page.wait_for_function("document.querySelector('#main').inert")
                screenshot("03-mobile-offcanvas")
                self.assertTrue(page.locator(".vq-header").evaluate("(el) => el.inert"))
                for _ in range(8):
                    page.keyboard.press("Tab")
                    self.assertTrue(nav.evaluate("(el) => el.contains(document.activeElement)"))
                page.keyboard.press("Escape")
                expect(nav).not_to_have_class(re.compile(r"\bshow\b"))
                expect(opener).to_be_focused()
                self.assertFalse(page.locator("#main").evaluate("(el) => el.inert"))
                page.locator("#main").evaluate("(el) => el.inert = true")
                opener.click()
                expect(nav).to_have_class(re.compile(r"\bshow\b"))
                page.wait_for_function("document.querySelector('.vq-header').inert")
                nav.get_by_role("button", name="Закрыть навигацию").click()
                expect(nav).not_to_have_class(re.compile(r"\bshow\b"))
                self.assertTrue(page.locator("#main").evaluate("(el) => el.inert"))
                page.locator("#main").evaluate("(el) => el.inert = false")
                opener.click()
                page.wait_for_function("document.querySelector('#main').inert")
                page.set_viewport_size({"width": 1366, "height": 768})
                page.wait_for_function("!document.querySelector('#main').inert")
                self.assertFalse(page.locator(".vq-header").evaluate("(el) => el.inert"))
                expect(page.locator(".offcanvas-backdrop")).to_have_count(0)

                login(manager)
                screenshot("04-manager-1366")
                page.get_by_role("link", name="Сводка", exact=True).click()
                expect(page.locator("nav[aria-label='Основная навигация'] a[aria-current='page']")).to_have_text("Сводка")
                self.assertFalse(errors, errors)
                self.assertFalse(external, external)
                self.assertFalse(failures, failures)
                print("G06.1 browser scenarios: PASS", flush=True)
            except Exception:
                screenshot("99-failure")
                raise
            finally:
                (output / "observations.txt").write_text(
                    f"SHA: {os.getenv('GITHUB_SHA', 'local')}\nChromium: {browser.version}\n"
                    f"Page errors: {errors}\nExternal requests: {external}\nHTTP errors: {failures}\n",
                    encoding="utf-8",
                )
                browser.close()
