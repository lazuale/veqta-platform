"""Локальный сервер прототипа. Все записи существуют только в памяти процесса."""
from datetime import datetime
from html import escape
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import RLock
from urllib.parse import parse_qs, urlsplit

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
ALLOWED_SOURCES = {"Входящая почта", "Поручение руководства", "Внутренняя задача"}
STATUS_BADGES = {
    "В работе": "primary",
    "Ожидание": "warning",
    "Завершена": "success",
    "Свободна": "secondary",
}
STATUS_KEYS = {
    "В работе": "in_progress",
    "Ожидание": "waiting",
    "Завершена": "done",
    "Свободна": "free",
}


def safe(value):
    """Экранируем текст и значения HTML-атрибутов."""
    return escape(str(value), quote=True)


def format_date(value):
    """Показываем дату в привычном российском формате."""
    if not value:
        return "—"
    try:
        return datetime.strptime(value, "%Y-%m-%d").strftime("%d.%m.%Y")
    except ValueError:
        return "—"


def render_row(task):
    """Возвращаем строку таблицы со штатными компонентами Bootstrap."""
    status = task["status"]
    icon = "check" if status == "Завершена" else "clock" if status in {"В работе", "Ожидание"} else "plus"
    task_id = task["id"]
    title = safe(task["title"])
    source = safe(task["source"])
    assignee = safe(task["assignee"])
    due = safe(task["due"])
    status_text = safe(status)
    return (
        f'<tr data-task-row data-task-id="{task_id}">'
        f'<th scope="row"><a class="link-body-emphasis fw-semibold text-decoration-none" href="#task-{task_id}">{title}</a>'
        f'<span class="d-block small text-secondary">№ {task_id} · {source}</span></th>'
        f'<td>{assignee}</td>'
        f'<td>{due}</td>'
        f'<td><span class="badge text-bg-{STATUS_BADGES[status]}">'
        f'<span class="d-inline-flex me-1" data-lucide="{icon}" aria-hidden="true"></span>{status_text}</span></td>'
        f'<td><div class="d-flex gap-1 text-nowrap">'
        f'<button type="button" class="btn btn-sm btn-outline-secondary" data-bs-toggle="offcanvas" '
        f'data-bs-target="#taskDetails" data-task-id="{task_id}" data-task-title="{title}" '
        f'data-task-source="{source}" data-task-assignee="{assignee}" data-task-due="{due}" '
        f'data-task-status="{status_text}" aria-label="Открыть задачу {title}">Открыть</button>'
        f'<button type="button" class="btn btn-sm btn-outline-primary" data-bs-toggle="modal" '
        f'data-bs-target="#taskActionModal" data-task-id="{task_id}" data-task-title="{title}" '
        f'aria-label="Действия по задаче {title}">Действие</button>'
        f'</div></td></tr>'
    )

def render_summary(state):
    """Считаем показатели по текущему снимку задач."""
    tasks = state.list_tasks()
    counts = {
        "total": len(tasks),
        "in_progress": sum(task["status"] == "В работе" for task in tasks),
        "waiting": sum(task["status"] == "Ожидание" for task in tasks),
        "done": sum(task["status"] == "Завершена" for task in tasks),
    }
    total = counts["total"]
    in_progress = counts["in_progress"]
    waiting = counts["waiting"]
    done = counts["done"]
    return (
        f'<section id="summary" class="row g-3 mb-4" aria-label="Сводка задач" '
        f'data-total-count="{total}" hx-get="/summary/" hx-trigger="load, task-created from:body" hx-swap="outerHTML">'
        f'<div class="col-6 col-xl-3"><div class="card h-100"><div class="card-body">'
        f'<div class="small text-secondary">Всего задач</div><strong class="fs-2 fw-semibold" data-summary-value>{total}</strong>'
        f'</div></div></div>'
        f'<div class="col-6 col-xl-3"><div class="card h-100"><div class="card-body">'
        f'<div class="small text-secondary">В работе</div><strong class="fs-2 fw-semibold" data-summary-value>{in_progress}</strong>'
        f'</div></div></div>'
        f'<div class="col-6 col-xl-3"><div class="card h-100"><div class="card-body">'
        f'<div class="small text-secondary">Ожидание</div><strong class="fs-2 fw-semibold" data-summary-value>{waiting}</strong>'
        f'</div></div></div>'
        f'<div class="col-6 col-xl-3"><div class="card h-100"><div class="card-body">'
        f'<div class="small text-secondary">Завершено</div><strong class="fs-2 fw-semibold" data-summary-value>{done}</strong>'
        f'</div></div></div>'
        '</section>'
    )


class PrototypeState:
    """Изолированное состояние для браузерной проверки."""

    def __init__(self):
        self.lock = RLock()
        self.tasks = [
            {"id": 1284, "title": "Сверка путевых листов", "source": "Диспетчерский отдел",
             "assignee": "Кочетков Д. А.", "due": "10.12.2026", "status": "В работе"},
            {"id": 1283, "title": "Проверка табелей питания", "source": "ОП Новая Тверь",
             "assignee": "Романова Е. А.", "due": "11.12.2026", "status": "Ожидание"},
            {"id": 1282, "title": "Отчёт по расходу ГСМ", "source": "Поручение руководства",
             "assignee": "Пургин В. В.", "due": "12.12.2026", "status": "В работе"},
            {"id": 1281, "title": "Сверка табельных номеров", "source": "Кадровая служба",
             "assignee": "Бочкун Б. И.", "due": "08.12.2026", "status": "Завершена"},
        ]
        self.next_id = 1285

    def list_tasks(self, query="", status=""):
        """Фильтруем копию снимка, не удерживая блокировку при выводе HTML."""
        with self.lock:
            tasks = list(self.tasks)
        normalized = query.strip().casefold().replace("ё", "е")
        result = []
        for task in tasks:
            text = " ".join((task["title"], task["source"], task["assignee"])).casefold().replace("ё", "е")
            if normalized and normalized not in text:
                continue
            if status and status != STATUS_KEYS[task["status"]]:
                continue
            result.append(task)
        return result

    def create_task(self, title, source, due):
        """Проверяем входные данные и добавляем новую задачу атомарно."""
        title = title.strip()
        if not title or len(title) > 200:
            raise ValueError("Укажите название задачи длиной не более 200 символов.")
        if source not in ALLOWED_SOURCES:
            raise ValueError("Выбран неизвестный источник задачи.")
        if due:
            try:
                datetime.strptime(due, "%Y-%m-%d")
            except ValueError as error:
                raise ValueError("Некорректная дата исполнения.") from error
        with self.lock:
            task = {
                "id": self.next_id,
                "title": title,
                "source": source,
                "assignee": "Не назначена",
                "due": format_date(due),
                "status": "Свободна",
            }
            self.next_id += 1
            self.tasks.append(task)
        return task


def make_server(host="127.0.0.1", port=8761):
    """Создаём отдельный HTTP-сервер с собственным набором демонстрационных данных."""
    state = PrototypeState()

    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(REPOSITORY_ROOT), **kwargs)

        def log_message(self, format_string, *args):
            return

        def send_html(self, body, status=200, headers=None):
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            parsed = urlsplit(self.path)
            if parsed.path == "/tasks/":
                values = parse_qs(parsed.query)
                tasks = state.list_tasks(
                    query=values.get("q", [""])[0],
                    status=values.get("status", [""])[0],
                )
                body = "".join(render_row(task) for task in tasks)
                if not body:
                    body = '<tr><td colspan="5" class="text-center text-secondary py-4">По заданным условиям задач нет.</td></tr>'
                return self.send_html(body)
            if parsed.path == "/summary/":
                return self.send_html(render_summary(state))
            return super().do_GET()

        def do_POST(self):
            if urlsplit(self.path).path != "/tasks/":
                return self.send_error(404)
            length = self.headers.get("Content-Length", "")
            if not length.isascii() or not length.isdigit() or int(length) > 8192:
                return self.send_html('<span>Недопустимый размер запроса.</span>', 413)
            try:
                values = parse_qs(self.rfile.read(int(length)).decode("utf-8"), keep_blank_values=True)
                task = state.create_task(
                    values.get("title", [""])[0],
                    values.get("source", [""])[0],
                    values.get("due", [""])[0],
                )
            except (UnicodeDecodeError, ValueError) as error:
                message = safe(error.args[0] if error.args else "Некорректные данные.")
                return self.send_html(
                    f'<span class="field-error">{message}</span>',
                    422,
                    {"HX-Retarget": "#formError", "HX-Reswap": "innerHTML"},
                )
            return self.send_html(render_row(task), headers={"HX-Trigger": "task-created"})

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    server.prototype_state = state
    return server


if __name__ == "__main__":
    server = make_server()
    host, port = server.server_address
    print(f"Прототип доступен: http://{host}:{port}/prototype/htmx-lucide/")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
