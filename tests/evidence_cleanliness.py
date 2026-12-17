"""Candidate inventory for human review, never a proof of unused code."""

import ast
import json
import os
import re
import subprocess
from collections import Counter
from pathlib import Path

root = Path(os.environ["VEQTA_EVIDENCE"])
files = [
    Path(p)
    for p in subprocess.check_output(["git", "ls-files"], text=True).splitlines()
    if p.endswith((".py", ".html", ".css", ".js"))
    and not p.startswith(("docs/", "tests/"))
    and "/vendor/" not in p
]
sources = {str(p): p.read_text() for p in files}
corpus = "\n".join(sources.values())
names = Counter(re.findall(r"\b[A-Za-z_][A-Za-z_0-9]*\b", corpus))
definitions = []
for name, source in sources.items():
    if not name.endswith(".py"):
        continue
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and names[node.name] == 1:
            definitions.append({"path": name, "line": node.lineno, "name": node.name})
css = sources["portal/static/portal/theme.css"]
non_css = "\n".join(s for name, s in sources.items() if not name.endswith(".css"))
selectors = sorted(
    {name for name in re.findall(r"\.([a-zA-Z_][\w-]*)", css) if name not in non_css}
)
templates = [name.split("/templates/")[1] for name in sources if "/templates/" in name]
output = {
    "scope": list(sources),
    "single_occurrence_definitions": definitions,
    "css_classes_without_literal_match": selectors,
    "templates_without_literal_reference": [name for name in templates if name not in corpus],
    "limitations": "Dynamic Django hooks, template methods, Bootstrap-generated states and actual reachability require review; candidates are not dead-code findings.",
}
(root / "cleanliness-candidates.json").write_text(json.dumps(output, ensure_ascii=False, indent=2))
print(
    "C09_CLEANLINESS",
    json.dumps({k: v for k, v in output.items() if k != "scope"}, ensure_ascii=False),
)

# Temporary diagnostic branch only: export the exact candidate delta.
subprocess.run(
    [
        "git",
        "archive",
        "--format=zip",
        "--output=" + str(root / "tobe-delta.zip"),
        "6f077d3695cb66dbba32a669bcda4cacfe5ec2b3",
        "README.md",
        "common/context.py",
        "common/history.py",
        "docs/clean-foundation.md",
        "docs/engineering-standard.md",
        "documents/corrections.py",
        "documents/history.py",
        "documents/services.py",
        "documents/templates/documents/detail.html",
        "documents/views.py",
        "portal/search.py",
        "tests/test_documented_completion.py",
        "tests/test_history.py",
        "tests/test_independent_originals.py",
        "tests/test_reminders.py",
        "tests/test_requests.py",
        "tests/test_search.py",
        "work/forms.py",
        "work/history.py",
        "work/reminder_services.py",
        "work/reminder_views.py",
        "work/request_services.py",
        "work/request_views.py",
        "work/services.py",
        "work/templates/work/detail.html",
        "work/views.py",
    ],
    check=True,
)
