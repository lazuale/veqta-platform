#!/usr/bin/env python3
"""Проверяем сторонние файлы и выбранные контуры Lucide по манифесту."""

import json
import re
import sys
from hashlib import sha256
from pathlib import Path

from check_source import ROOT, VENDOR_MANIFEST

VENDOR = Path("portal/static/portal/vendor")
ICON_ENTRY = re.compile(r"""  (?:([a-z-]+)|'([a-z-]+)'): '((?:<path d="[^"]+"/>)+)',""")


def file_errors(root, files):
    expected = {Path(path): asset for path, asset in files.items()}
    actual = {path.relative_to(root) for path in (root / VENDOR).rglob("*") if path.is_file()}
    for path in sorted(actual - expected.keys()):
        yield f"{path} отсутствует в манифесте"
    for path in sorted(expected.keys() - actual):
        yield f"{path} из манифеста отсутствует в каталоге {VENDOR}"
    for path in sorted(actual & expected.keys()):
        digest = sha256((root / path).read_bytes()).hexdigest()
        if digest != expected[path]["sha256"]:
            yield f"{path} изменён. Ожидался SHA-256 {expected[path]['sha256']}, получен {digest}"


def icon_errors(root, lucide):
    path = Path(lucide["path"])
    text = (root / path).read_text(encoding="utf-8")
    match = re.search(r"^const ICONS = \{\n(.*?)\n\};", text, re.MULTILINE | re.DOTALL)
    if not match:
        yield f"{path} не содержит реестр контуров Lucide"
        return
    glyphs = {}
    for line in match[1].splitlines():
        entry = ICON_ENTRY.fullmatch(line)
        if entry is None:
            yield f"{path} содержит контур в неизвестном формате"
            continue
        name = entry[1] or entry[2]
        if name in glyphs:
            yield f"{path} содержит повтор имени {name}"
        glyphs[name] = sha256(entry[3].encode("utf-8")).hexdigest()
    expected = lucide["icons"]
    for name in sorted(glyphs.keys() ^ expected.keys()):
        yield f"{path} и манифест расходятся по значку {name}"
    for name in sorted(glyphs.keys() & expected.keys()):
        if glyphs[name] != expected[name]["sha256"]:
            yield f"{path} содержит изменённый контур {name}"


def main():
    try:
        manifest = json.loads((ROOT / VENDOR_MANIFEST).read_text(encoding="utf-8"))
        problems = [*file_errors(ROOT, manifest["files"]), *icon_errors(ROOT, manifest["lucide"])]
    except (OSError, ValueError, KeyError, TypeError) as error:
        sys.exit(f"Проверка манифеста {VENDOR_MANIFEST} не выполнена. {error}")
    for problem in problems:
        print(problem, file=sys.stderr)
    if not problems:
        print(
            f"Проверено сторонних файлов: {len(manifest['files'])}; контуров: {len(manifest['lucide']['icons'])}"
        )
    return bool(problems)


if __name__ == "__main__":
    sys.exit(main())
