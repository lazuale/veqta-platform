#!/usr/bin/env python3
"""Проверяем состав и границы исходного кода VEQTA."""

import argparse
import ast
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXCLUDED = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    "node_modules",
    "staticfiles",
    "media",
    "private",
    "data",
    "backups",
    "test-results",
    ".pytest_cache",
}
ALLOWED_SUFFIXES = {
    ".sh",
    ".py",
    ".js",
    ".css",
    ".html",
    ".md",
    ".sql",
    ".txt",
    ".lock",
    ".service",
    ".timer",
    ".conf",
    ".example",
    ".yml",
    ".svg",
}
SVG_STATIC_ROOTS = (Path("portal/static"), Path("workwear/static"))
SVG_ELEMENTS = {"svg", "g", "path", "circle", "rect", "line", "polyline", "polygon", "ellipse"}
SVG_ATTRIBUTES = {
    "width",
    "height",
    "viewBox",
    "fill",
    "stroke",
    "stroke-width",
    "stroke-linecap",
    "stroke-linejoin",
    "d",
    "cx",
    "cy",
    "r",
    "x",
    "y",
    "x1",
    "y1",
    "x2",
    "y2",
    "points",
    "aria-hidden",
    "aria-label",
    "role",
}
ALLOWED_NAMES = {".gitignore", ".gitattributes", ".python-version", "pyproject.toml"}
VENDOR_MANIFEST = Path("docs/vendor-assets.json")
APPLICATIONS = {"portal", "accounts", "directories", "tasks", "documents", "workwear"}
TASK_DOCUMENT_IMPORTS = {
    Path("tasks/services.py"): {"documents.models"},
    Path("tasks/document_operations.py"): {"documents.models", "documents.registration"},
    Path("tasks/document_views.py"): {"documents.forms", "documents.models", "documents.queries", "documents.views"},
}


def inspect_imports(path, text):
    """Tasks обращается к контрактам Documents, остальные границы односторонние."""
    app = path.parts[0]
    try:
        tree = ast.parse(text, filename=str(path))
    except SyntaxError as error:
        return [f"Синтаксическая ошибка Python в строке {error.lineno}"]
    problems = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and not node.level:
            modules = [node.module]
        else:
            continue
        for module in modules:
            target = module.split(".", 1)[0]
            if module in TASK_DOCUMENT_IMPORTS.get(path, ()) and isinstance(node, ast.ImportFrom):
                if any(alias.name.startswith("_") or alias.name == "*" for alias in node.names):
                    problems.append(f"Строка {node.lineno}. Импорт закрытого имени из {module}")
                continue
            if target in APPLICATIONS and target != app and target != "directories":
                problems.append(f"Строка {node.lineno}. Прямой импорт {module} из приложения {app}")
    return problems


def inspect_svg(path, text):
    """Разрешаем только простой SVG без скриптов и внешних ссылок."""
    problems = []
    if not any(path.is_relative_to(root) for root in SVG_STATIC_ROOTS):
        problems.append("SVG разрешён только в каталогах статических ресурсов")
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)", text, re.IGNORECASE):
        return problems + ["SVG не должен содержать DTD или объявления сущностей"]
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return problems + ["Некорректная структура SVG"]
    namespace = "{http://www.w3.org/2000/svg}"
    if root.tag != namespace + "svg":
        problems.append("Корневой элемент должен быть SVG")
    for element in root.iter():
        if not isinstance(element.tag, str) or not element.tag.startswith(namespace):
            problems.append("SVG содержит элемент вне пространства имён SVG")
            continue
        name = element.tag[len(namespace) :]
        if name not in SVG_ELEMENTS:
            problems.append("SVG содержит недопустимый элемент")
        for attribute, value in element.attrib.items():
            attr_name = attribute.rsplit("}", 1)[-1]
            if attr_name not in SVG_ATTRIBUTES:
                problems.append("SVG содержит недопустимый атрибут")
            if re.search(r"(?:javascript:|https?:|data:|url\s*\()", value, re.IGNORECASE):
                problems.append("SVG не должен содержать ссылки или исполняемые значения")
        if element.text and element.text.strip():
            problems.append("SVG не должен содержать текстовые узлы")
    return list(dict.fromkeys(problems))


def inspect_path(path):
    problems = []
    if (
        path.suffix not in ALLOWED_SUFFIXES
        and path.name not in ALLOWED_NAMES
        and path != VENDOR_MANIFEST
    ):
        problems.append("Недопустимый тип публикуемого файла")
    if any(part in EXCLUDED for part in path.parts) or path.name.startswith(".env"):
        problems.append("В публикацию включён локальный файл")
    return problems


def inspect(path, data):
    """Проверяем содержимое публикуемого текстового файла."""
    problems = inspect_path(path)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return problems + ["Ожидался текст UTF-8"]
    if path.suffix == ".svg":
        problems.extend(inspect_svg(path, text))
    if path.suffix == ".py" and path.parts[0] in APPLICATIONS:
        problems.extend(inspect_imports(path, text))
    if re.search(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----", text):
        problems.append("Обнаружен приватный ключ")
    if re.search(r"\b(?:ghp|gho|ghs)_[A-Za-z0-9]{30,}\b", text):
        problems.append("Обнаружен токен доступа")
    for address in re.findall(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", text):
        parts = [int(part) for part in address.split(".")]
        if parts[0] == 10 or parts[:2] == [192, 168] or parts[0] == 172 and 16 <= parts[1] <= 31:
            problems.append("Обнаружен адрес закрытой сети")
    return problems


def inspect_index(root, *, staged=False):
    """Проверяем именно индекс Git, включая случайно добавленные локальные файлы."""
    selected = None
    if staged:
        changes = subprocess.check_output(
            ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMRT", "-z", "--"],
            cwd=root,
        )
        selected = set(changes.split(b"\0")) - {b""}
    entries = subprocess.check_output(["git", "ls-files", "--stage", "-z"], cwd=root)
    for record in entries.split(b"\0"):
        if not record:
            continue
        metadata, name = record.split(b"\t", 1)
        mode, oid, stage = metadata.split()
        path = Path(os.fsdecode(name))
        if stage != b"0":
            yield path, ["Неразрешённый конфликт в индексе Git"]
            continue
        if selected is not None and name not in selected:
            continue
        if mode not in (b"100644", b"100755"):
            yield path, ["Допускаются только обычные файлы Git"]
            continue
        problems = inspect_path(path)
        if problems:
            # Запрещённый путь уже достаточен для отказа; файл не читаем.
            yield path, problems
            continue
        data = subprocess.check_output(["git", "cat-file", "blob", oid.decode("ascii")], cwd=root)
        yield path, inspect(path, data)


def main():
    """Проверяем весь индекс Git или только подготовленные изменения."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--staged", action="store_true")
    args = parser.parse_args()
    checked = failed = 0
    for path, problems in inspect_index(ROOT, staged=args.staged):
        checked += 1
        if problems:
            failed += 1
            print(f"{path}: {'; '.join(problems)}")
    print(f"Проверено файлов: {checked}; ошибок состава: {failed}")
    return bool(failed)


if __name__ == "__main__":
    sys.exit(main())
