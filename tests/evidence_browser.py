"""Small, real Chromium smoke and interaction matrix for C09.3, using synthetic data."""

import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.request import urlopen
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connections
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from directories.models import Direction, DocumentType, Operation
from documents import services as archive
from documents.models import Document
from work import request_services, services
from work.models import EventKind, Work, WorkDocument

root = Path(os.environ["VEQTA_EVIDENCE"])
shots = root / "browser"
shots.mkdir(exist_ok=True)
password = uuid4().hex + uuid4().hex
actor = get_user_model().objects.create_user(username="browser-evidence", password=password)
actor.user_permissions.add(
    Permission.objects.get(content_type__app_label="work", codename="manage_work")
)
direction = Direction.objects.filter(is_active=True).first()
operation = Operation.objects.filter(is_active=True).exclude(code="other").first()
dtype = DocumentType.objects.filter(is_active=True).first()
day = timezone.localdate()
data = {
    "direction_id": direction.pk,
    "operation_id": operation.pk,
    "subject": "Browser evidence",
    "description": "",
    "period_start": None,
    "period_end": None,
    "organizations": [],
    "sites": [],
    "identifiers": ["BROWSER0001"],
    "assignee_id": actor.pk,
    "priority": 1,
    "due_on": None,
}
work = services.register(actor, uuid4(), data)
services.act(
    actor, work.pk, uuid4(), work.revision, EventKind.COMMENT, text="Browser historical evidence"
)
doc = archive.register(
    actor,
    work.pk,
    uuid4(),
    {
        "direction_id": direction.pk,
        "document_type_id": dtype.pk,
        "organizations": [],
        "sites": [],
        "period_start": None,
        "period_end": None,
        "document_date": None,
        "subject": "Browser file",
        "number": "BROWSER-DOC",
        "role": "result",
        "identifiers": ["BROWSER0001"],
        "confirm_duplicate": False,
    },
    SimpleUploadedFile("browser-evidence.pdf", b"synthetic browser original"),
)
docs = Document.objects.bulk_create(
    [
        Document(
            direction=direction,
            document_type=dtype,
            subject=f"Browser candidate {i:03d}",
            original_filename=f"candidate-{i:03d}.pdf",
            relative_path=f"synthetic-browser/{i:03d}.pdf",
            size_bytes=1,
            sha256="c" * 64,
            registered_by=actor,
        )
        for i in range(60)
    ]
)
WorkDocument.objects.bulk_create([WorkDocument(work=work, document=d, role="result") for d in docs])
contact_work = services.register(
    actor, uuid4(), {**data, "subject": "Browser contact fixture", "identifiers": []}
)
WorkDocument.objects.bulk_create(
    [WorkDocument(work=contact_work, document=d, role="result") for d in docs]
)
request = request_services.register(
    actor,
    contact_work.pk,
    uuid4(),
    subject="Browser request",
    recipient="Synthetic",
    occurred_on=day,
    due_on=day,
)
server = subprocess.Popen(
    [sys.executable, "manage.py", "runserver", "127.0.0.1:8765", "--noreload", "--insecure"],
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
base = "http://127.0.0.1:8765"
matrix = []
revision = os.getenv("GITHUB_SHA")


def db(function):
    def run():
        try:
            return function()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as executor:
        return executor.submit(run).result()


try:
    for _ in range(100):
        try:
            with urlopen(base + "/login/", timeout=1) as response:
                if response.status == 200:
                    break
        except OSError:
            time.sleep(0.1)
    else:
        raise RuntimeError("Django browser server did not start")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 900}, accept_downloads=True)
        page.set_default_timeout(10000)
        page.goto(base + "/login/")
        page.locator("#id_username").fill(actor.username)
        page.locator("#id_password").fill(password)
        page.locator("form button[type=submit]").click()
        page.wait_for_url(base + "/")
        print("C09_BROWSER version", browser.version, flush=True)

        def record(name, expected, fn):
            error = ""
            try:
                fn()
            except (AssertionError, PlaywrightError, OSError, ValueError) as exc:
                error = type(exc).__name__ + ": " + str(exc).split("\n")[0][:200]
            viewport = page.viewport_size
            path = f"{name}-{viewport['width']}x{viewport['height']}.png"
            page.screenshot(path=str(shots / path), full_page=False)
            row = {
                "scenario": name,
                "viewport": viewport,
                "revision": revision,
                "browser": browser.version,
                "expected": expected,
                "actual": error or "PASS",
                "screenshot": path,
            }
            matrix.append(row)
            (root / "browser-matrix.json").write_text(
                json.dumps(matrix, ensure_ascii=False, indent=2)
            )
            print("C09_BROWSER", json.dumps(row, ensure_ascii=False), flush=True)

        def goto(path):
            result = page.goto(base + path)
            assert result.status == 200, (path, result.status)
            assert page.locator("main h1").count() == 1

        def layout(path):
            goto(path)
            assert page.locator("nav[aria-label='Основная навигация']").is_visible()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth+1"), (
                "horizontal overflow"
            )
            assert page.evaluate(
                "Array.from(document.styleSheets).some(s=>s.href&&s.href.includes('theme.css'))"
            )

        for width, height in ((1024, 768), (1366, 768), (1440, 900), (1920, 1080), (320, 900)):
            page.set_viewport_size({"width": width, "height": height})
            for name, path in (
                ("workspace", "/"),
                ("work-card", reverse("work:detail", args=[work.pk])),
                ("work-form", reverse("work:register")),
                ("archive", reverse("documents:index")),
                ("search-history", reverse("search", query={"q": "Browser historical evidence"})),
                ("control", reverse("control")),
            ):
                record(
                    name,
                    "HTTP 200, desktop navigation, no page overflow",
                    lambda path=path: layout(path),
                )
        page.set_viewport_size({"width": 1440, "height": 900})

        def keyboard():
            goto("/")
            page.keyboard.press("Tab")
            assert page.evaluate("document.activeElement.getAttribute('href')") == "#main-content"
            page.keyboard.press("Enter")
            assert page.evaluate("document.activeElement.id") == "main-content"
            page.keyboard.press("Tab")
            page.keyboard.press("Shift+Tab")
            assert page.evaluate("document.activeElement !== document.body")

        record("keyboard", "skip link, Tab and Shift+Tab", keyboard)

        def complete_picker():
            goto(reverse("work:action", args=[work.pk, "complete"]))
            form = page.locator("main form")
            form.locator("[name=text]").fill("Browser result")
            form.locator("[name=completed_on]").fill(day.isoformat())
            key = form.locator("[name=command_key]").input_value()
            before = db(lambda: work.events.count())
            first = form.locator("input[name=documents]").first
            first_value = first.input_value()
            first.focus()
            page.keyboard.press("Space")
            assert first.is_checked()
            form.get_by_role("button", name="Далее").click()
            assert form.locator(f"input[name=documents][value='{first_value}']").is_checked()
            second = form.locator("input[id*='_candidate_']").first
            second_value = second.input_value()
            second.check()
            form.locator("[name=originals_q]").fill("Browser candidate")
            form.get_by_role("button", name="Найти").click()
            assert form.locator(f"input[name=documents][value='{second_value}']").is_checked()
            form.locator(f"input[name=documents][value='{first_value}']").uncheck()
            form.get_by_role("button", name="Найти").click()
            assert form.locator("[name=text]").input_value() == "Browser result"
            assert form.locator("[name=completed_on]").input_value() == day.isoformat()
            assert form.locator("[name=command_key]").input_value() == key
            assert db(lambda: work.events.count()) == before
            # Server-side error, not merely browser's required-field check.
            form.locator("[name=completed_on]").fill((day.replace(year=day.year + 1)).isoformat())
            form.get_by_role("button", name="Подтвердить").click()
            assert form.locator(f"input[name=documents][value='{second_value}']").is_checked()
            assert form.locator("[name=text]").input_value() == "Browser result"
            form.locator("[name=completed_on]").fill(day.isoformat())
            form.get_by_role("button", name="Подтвердить").click()

            def check_completion():
                work.refresh_from_db()
                assert work.status == "completed"
                event = work.events.get(kind="completed")
                return list(event.document_links.values_list("document_id", flat=True))

            assert db(check_completion) == [int(second_value)]

        record(
            "completion-picker",
            "select on two pages, search, remove, preserve text/date/key, error, submit",
            complete_picker,
        )

        def download():
            goto(reverse("documents:detail", args=[doc.pk]))
            with page.expect_download() as info:
                page.get_by_role("link", name="Скачать оригинал").click()
            assert info.value.path().read_bytes() == b"synthetic browser original"

        record("download", "registered original downloads with original bytes", download)

        def register_work():
            goto(reverse("work:register"))
            form = page.locator("main form")
            form.locator("[name=direction]").select_option(str(direction.pk))
            form.locator("[name=operation]").select_option(str(operation.pk))
            form.locator("[name=subject]").fill("Browser submitted work")
            form.get_by_role("button", name="Зарегистрировать").click()
            assert (
                db(
                    lambda: Work.objects.filter(
                        subject="Browser submitted work", created_by=actor
                    ).count()
                )
                == 1
            )

            context = browser.new_context(
                viewport={"width": 1440, "height": 900},
                storage_state=page.context.storage_state(),
                java_script_enabled=False,
            )
            try:
                native_page = context.new_page()
                native_page.set_default_timeout(10000)
                for subject, with_file in (
                    ("Browser native work without originals", False),
                    ("Browser native work with original", True),
                ):
                    response = native_page.goto(base + reverse("work:register"))
                    assert response.status == 200
                    native_form = native_page.locator("main form")
                    native_form.locator("[name=direction]").select_option(str(direction.pk))
                    native_form.locator("[name=operation]").select_option(str(operation.pk))
                    native_form.locator("[name=subject]").fill(subject)
                    assert native_form.locator("[name=originals-TOTAL_FORMS]").input_value() == "1"
                    assert (
                        native_form.locator("[name=originals-INITIAL_FORMS]").input_value() == "0"
                    )
                    if with_file:
                        native_form.locator("[name=originals-0-original]").set_input_files(
                            {
                                "name": "native.pdf",
                                "mimeType": "application/pdf",
                                "buffer": b"native browser original without JavaScript",
                            }
                        )
                        native_form.locator("[name=originals-0-document_type]").select_option(
                            str(dtype.pk)
                        )
                    native_form.get_by_role("button", name="Зарегистрировать").click()

                    def check_native(subject=subject):
                        item = Work.objects.get(subject=subject, created_by=actor)
                        return item.document_links.count()

                    assert db(check_native) == int(with_file)
                native_page.screenshot(path=str(shots / "work-register-no-js.png"))
                native_work_pk = db(
                    lambda: Work.objects.get(subject="Browser native work without originals").pk
                )
                response = native_page.goto(
                    base + reverse("documents:register_originals", args=[native_work_pk])
                )
                assert response.status == 200
                native_form = native_page.locator("main form")
                native_form.locator("[name=originals-0-original]").set_input_files(
                    {
                        "name": "native-existing.pdf",
                        "mimeType": "application/pdf",
                        "buffer": b"native single original for an existing work",
                    }
                )
                native_form.locator("[name=originals-0-document_type]").select_option(str(dtype.pk))
                native_form.get_by_role("button", name="Зарегистрировать оригиналы").click()
                assert (
                    db(
                        lambda: (
                            Work.objects.get(pk=native_work_pk)
                            .document_links.filter(
                                document__original_filename="native-existing.pdf"
                            )
                            .count()
                        )
                    )
                    == 1
                )
                native_page.screenshot(path=str(shots / "existing-work-original-no-js.png"))
            finally:
                context.close()

        record(
            "work-register",
            "actual registration; native zero/one file and existing Work original without JavaScript",
            register_work,
        )

        def contact_picker():
            goto(reverse("work:request_action", args=[contact_work.pk, request.pk, "respond"]))
            form = page.locator("main form")
            form.locator("[name=response_kind]").select_option("partial")
            form.locator("[name=occurred_on]").fill(day.isoformat())
            form.locator("[name=text]").fill("Browser contact text")
            key = form.locator("[name=command_key]").input_value()
            first = form.locator("input[name=documents]").first
            first_value = first.input_value()
            first.check()
            before = db(lambda: request.entries.count())
            form.get_by_role("button", name="Далее").click()
            second = form.locator("input[id*='_candidate_']").first
            second_value = second.input_value()
            second.check()
            form.locator("[name=originals_q]").fill("Browser candidate")
            form.get_by_role("button", name="Найти").click()
            form.locator(f"input[name=documents][value='{first_value}']").uncheck()
            form.get_by_role("button", name="Найти").click()
            assert form.locator("[name=command_key]").input_value() == key
            assert form.locator("[name=text]").input_value() == "Browser contact text"
            assert form.locator("[name=occurred_on]").input_value() == day.isoformat()
            assert db(lambda: request.entries.count()) == before
            form.locator("[name=occurred_on]").fill(day.replace(year=day.year + 1).isoformat())
            form.get_by_role("button", name="Зафиксировать").click()
            assert form.locator(f"input[name=documents][value='{second_value}']").is_checked()
            form.locator("[name=occurred_on]").fill(day.isoformat())
            form.get_by_role("button", name="Зафиксировать").click()
            assert db(
                lambda: request.entries.get(command_key=key).document_links.get().document_id
            ) == int(second_value)

        record(
            "request-contact-picker",
            "two pages, search, remove, retain fields and submit after error",
            contact_picker,
        )

        def multiple_originals():
            goto(reverse("work:register"))
            form = page.locator("main form")
            form.locator("[name=direction]").select_option(str(direction.pk))
            form.locator("[name=operation]").select_option(str(operation.pk))
            form.locator("[name=subject]").fill("Browser independent originals")
            form.locator("#archive-file-picker").set_input_files(
                [
                    {
                        "name": "one.pdf",
                        "mimeType": "application/pdf",
                        "buffer": b"browser first independent original",
                    },
                    {
                        "name": "remove.pdf",
                        "mimeType": "application/pdf",
                        "buffer": b"not registered",
                    },
                    {
                        "name": "two.pdf",
                        "mimeType": "application/pdf",
                        "buffer": b"browser second independent original",
                    },
                ]
            )
            rows = form.locator("[data-original-row]")
            assert rows.count() == 3
            rows.nth(1).locator("[data-remove-file]").click()
            assert rows.count() == 2
            for index in range(2):
                rows.nth(index).locator('select[name$="-document_type"]').select_option(
                    str(dtype.pk)
                )
                rows.nth(index).locator('select[name$="-role"]').select_option("result")
            form.get_by_role("button", name="Зарегистрировать").click()

            def registered():
                item = Work.objects.get(subject="Browser independent originals")
                return (
                    item.pk,
                    item.status,
                    list(item.document_links.values_list("document__original_filename", flat=True)),
                )

            pk, status, names = db(registered)
            assert status == "open" and set(names) == {"one.pdf", "two.pdf"}
            goto(reverse("work:action", args=[pk, "complete"]))
            completion = page.locator("main form")
            completion.locator("[name=completed_on]").fill(day.isoformat())
            for option in completion.locator("input[name=documents]").all():
                option.check()
            completion.get_by_role("button", name="Подтвердить").click()

            def completed():
                item = Work.objects.get(pk=pk)
                return item.status, item.events.get(kind="completed").document_links.count()

            assert db(completed) == ("completed", 2)

        record(
            "independent-originals",
            "multiple browser files, removal and reindexing, open Work, explicit completion",
            multiple_originals,
        )
        browser.close()
finally:
    server.terminate()
    server.wait(timeout=10)
print(
    "C09_BROWSER_TOTAL",
    len(matrix),
    "PASS",
    sum(row["actual"] == "PASS" for row in matrix),
    flush=True,
)
assert all(row["actual"] == "PASS" for row in matrix), "Browser matrix contains failed scenarios"
