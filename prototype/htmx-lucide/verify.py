"""Браузерная проверка HTMX и Lucide на изолированном тестовом сервере."""
import json
import os
from pathlib import Path
from threading import Thread

from playwright.sync_api import sync_playwright

from server import make_server

ROOT = Path(__file__).resolve().parent
AXE = os.environ.get("VEQTA_TEST_AXE", "")


def require(condition, message, results):
    results.append({"check": message, "result": "PASS" if condition else "FAIL"})
    print(f"{'PASS' if condition else 'FAIL'}: {message}", flush=True)
    if not condition:
        raise AssertionError(message)


def main():
    if not (ROOT.parents[1] / "portal" / "static" / "portal" / "vendor" / "htmx" / "4.0.2" / "htmx.min.js").is_file():
        raise SystemExit("Не найден локальный файл HTMX.")
    server = make_server(port=0)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    base = f"http://{host}:{port}/prototype/htmx-lucide/"
    origin = f"http://{host}:{port}"
    results = []
    errors = []
    requests = []

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page(
                viewport={"width": 1440, "height": 900},
                locale="ru-RU",
                timezone_id="Europe/Moscow",
                reduced_motion="reduce",
            )
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on("request", lambda request: requests.append(request.url))
            page.goto(base, wait_until="load")
            page.wait_for_function("typeof window.htmx === 'object'")
            page.wait_for_function("document.querySelectorAll('#taskRows tr[data-task-row]').length === 4")
            page.wait_for_function("document.querySelectorAll('svg.icon-svg').length >= 5")

            require(page.title() == "VEQTA — HTMX и Lucide", "Страница загружена", results)
            require(page.evaluate("typeof htmx.process === 'function'"), "HTMX загружен из локального файла", results)
            require(page.locator("#taskRows tr[data-task-row]").count() == 4, "Список получен HTML-фрагментом с сервера", results)
            require(page.locator("[data-lucide]").count() == 0, "Все значки обработаны единым SVG-реестром", results)
            icon_metrics = page.locator("svg.icon-svg").evaluate_all(
                "els => els.map(el => ({viewBox:el.getAttribute('viewBox'), stroke:el.getAttribute('stroke-width'), cap:el.getAttribute('stroke-linecap'), join:el.getAttribute('stroke-linejoin')}))"
            )
            require(bool(icon_metrics) and all(
                item == {"viewBox": "0 0 24 24", "stroke": "2", "cap": "round", "join": "round"}
                for item in icon_metrics
            ), "Lucide: единая геометрия и толщина линий", results)

            menu = page.locator(".account-menu")
            menu.locator("summary").press("Enter")
            require(menu.evaluate("el => el.open"), "Меню открывается клавиатурой", results)
            page.keyboard.press("Escape")
            require(not menu.evaluate("el => el.open"), "Меню закрывается клавишей Escape", results)
            require(menu.locator("summary").evaluate("el => el === document.activeElement"),
                    "Фокус возвращается к пункту меню", results)

            search = page.locator("#taskSearch")
            search.fill("путевых")
            page.wait_for_function("document.querySelectorAll('#taskRows tr[data-task-row]').length === 1")
            require("путевых" in page.locator("#taskRows").inner_text().casefold(),
                    "Поиск выполняется сервером и обновляет только строки таблицы", results)

            search.fill("")
            page.locator("#statusFilter").select_option("waiting")
            page.wait_for_function("document.querySelectorAll('#taskRows tr[data-task-row]').length === 1")
            require("Ожидание" in page.locator("#taskRows").inner_text(),
                    "Фильтр состояния выполняется сервером", results)

            page.locator("#statusFilter").select_option("")
            page.wait_for_function("document.querySelectorAll('#taskRows tr[data-task-row]').length === 4")
            open_dialog = page.locator('[data-dialog-open="#taskDialog"]')
            open_dialog.click()
            dialog = page.locator("#taskDialog")
            page.wait_for_function("document.querySelector('#taskDialog').open")
            require(dialog.evaluate("el => el.contains(document.activeElement)"),
                    "Нативный диалог переводит фокус внутрь", results)
            page.keyboard.press("Escape")
            page.wait_for_function("!document.querySelector('#taskDialog').open")
            require(open_dialog.evaluate("el => el === document.activeElement"),
                    "Нативный диалог возвращает фокус после закрытия", results)

            open_dialog.click()
            page.locator("#taskName").fill("Проверка <script>alert(1)</script>")
            page.locator("#taskSource").select_option(label="Внутренняя задача")
            page.locator("#taskDue").fill("2026-12-15")
            page.locator('#taskForm button[type="submit"]').click()
            page.wait_for_function("document.querySelector('#taskRows').innerText.includes('Проверка <script>alert(1)</script>')")
            page.wait_for_function("!document.querySelector('#taskDialog').open")
            page.wait_for_function("document.querySelector('#summary').dataset.totalCount === '5'")
            require(page.locator("#taskRows tr[data-task-row]").count() == 5,
                    "Создание задачи добавляет одну серверную строку", results)
            require(page.locator("#taskRows script").count() == 0,
                    "Текст задачи экранируется, HTML не исполняется", results)
            require(page.locator("#feedback").inner_text() == "Задача создана.",
                    "Пользователь получает подтверждение результата", results)
            require(open_dialog.evaluate("el => el === document.activeElement"),
                    "После отправки формы фокус возвращается к кнопке открытия", results)
            require(page.locator("#taskRows [data-lucide]").count() == 0,
                    "Значки в новых HTML-фрагментах обрабатываются после HTMX swap", results)

            for width, height in ((1920, 1080), (1440, 900), (1366, 768), (1024, 768), (768, 1024), (390, 844), (320, 740)):
                page.set_viewport_size({"width": width, "height": height})
                page.wait_for_timeout(40)
                overflow = page.evaluate("document.documentElement.scrollWidth > document.documentElement.clientWidth")
                require(not overflow, f"Нет горизонтальной прокрутки при ширине {width}px", results)

            require(all(url.startswith(origin) for url in requests),
                    "Все ресурсы загружаются с локального сервера, CDN не используется", results)

            if AXE and Path(AXE).is_file():
                page.set_viewport_size({"width": 1440, "height": 900})
                page.add_script_tag(path=str(Path(AXE).resolve()))
                axe = page.evaluate("""async () => {
                    const result = await axe.run(document, {
                        runOnly: {type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa']}
                    });
                    return {
                        violations: result.violations.map(item => ({
                            id: item.id, impact: item.impact,
                            nodes: item.nodes.map(node => ({target: node.target, summary: node.failureSummary}))
                        })),
                        passes: result.passes.length
                    };
                }""")
                require(not axe["violations"], "axe-core: нарушений WCAG 2.1 AA нет", results)
            else:
                results.append({"check": "axe-core WCAG 2.1 AA", "result": "SKIP"})

            require(not errors, "Нет ошибок JavaScript в браузере", results)
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)

    print(json.dumps({
        "total": len(results),
        "passed": sum(item["result"] == "PASS" for item in results),
        "failed": sum(item["result"] == "FAIL" for item in results),
        "skipped": sum(item["result"] == "SKIP" for item in results),
        "results": results,
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
