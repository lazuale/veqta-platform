"""Source integrity and descriptive, non-threshold engineering profile."""

import ast
import gzip
import hashlib
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
manifest = json.loads((ROOT / "docs/S00-source.json").read_text())
blueprint = gzip.decompress(
    (ROOT / "docs/VEQTA-N08-V01-V05-Final-Blueprint.json.gz").read_bytes()
)
assert hashlib.sha256(blueprint).hexdigest() == manifest["blueprint_sha256"]
effective = json.loads(blueprint)["effective_N08"]
assert len(effective["residuals"]) == 86
assert len(effective["operations"]) == 30
assert len(effective["physical"]) == 20
assert len(effective["module_edges"]) == 54

tracked = (
    subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT).decode().split("\0")
)
tracked = [path for path in tracked if path]
assert not any(
    path.split("/")[0] in {"common", "directories", "work", "documents", "portal"}
    for path in tracked
)
assert {
    p
    for p in tracked
    if p.startswith("activity/")
    and not p.startswith(("activity/templates/", "activity/static/"))
} == {
    "activity/__init__.py",
    "activity/forms.py",
    "activity/views.py",
    "activity/urls.py",
    "activity/apps.py",
    "activity/access.py",
    "activity/work.py",
    "activity/obligations.py",
    "activity/catalog.py",
    "activity/assignments.py",
    "activity/queries.py",
    "activity/search.py",
    "activity/documents.py",
    "activity/storage.py",
    "activity/dates.py",
    "activity/history.py",
    "activity/attempts.py",
    "activity/migrations/0003_alter_work_options.py",
    "activity/models.py",
    "activity/migrations/__init__.py",
    "activity/migrations/0001_initial.py",
    "activity/migrations/0002_reminder_ownership.py",
}
assert {p for p in tracked if p.startswith("accounts/")} == set(manifest["accounts"])
for p, expected in manifest["accounts"].items():
    raw = (ROOT / p).read_bytes()
    assert (
        hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
        == expected
    )

for p, expected in manifest["locked_files"].items():
    assert hashlib.sha256((ROOT / p).read_bytes()).hexdigest() == expected

# Only edges approved by A08-R; no new writer modules or route/management ingress.
actual_edges = set()
for p in tracked:
    if (
        p.startswith("activity/")
        and p.count("/") == 1
        and p.endswith(".py")
        and p != "activity/urls.py"
    ):
        for node in ast.walk(ast.parse((ROOT / p).read_text())):
            if isinstance(node, ast.ImportFrom) and node.level == 1:
                modules = (
                    [node.module]
                    if node.module
                    else [alias.name for alias in node.names]
                )
                actual_edges.update(
                    (p.removesuffix(".py"), "activity/" + mod) for mod in modules
                )
assert actual_edges <= {tuple(edge) for edge in effective["module_edges"]}, actual_edges
# URLconf is transport wiring, not a subject-owner graph node.
urls = ast.parse((ROOT / "activity/urls.py").read_text())
assert {
    a.name
    for n in ast.walk(urls)
    if isinstance(n, ast.ImportFrom) and n.level == 1
    for a in n.names
} == {"views"}
for mod in ("views", "forms"):
    tree = ast.parse((ROOT / f"activity/{mod}.py").read_text())
    forbidden = {
        "save",
        "update",
        "delete",
        "create",
        "get_or_create",
        "update_or_create",
        "bulk_create",
        "bulk_update",
        "raw",
        "execute",
        "select_for_update",
    }
    assert not {
        n.attr
        for n in ast.walk(tree)
        if isinstance(n, ast.Attribute) and n.attr in forbidden - {"update"}
    }, mod
profile = []
for p in tracked:
    if not p.endswith(".py"):
        continue
    source = (ROOT / p).read_text()
    parsed = ast.parse(source, filename=p)
    functions = [
        {
            "name": node.name,
            "lines": node.end_lineno - node.lineno + 1,
            "branch_nodes": sum(
                isinstance(
                    child, (ast.If, ast.For, ast.While, ast.Try, ast.Match, ast.BoolOp)
                )
                for child in ast.walk(node)
            ),
        }
        for node in ast.walk(parsed)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    imports = [
        n.module if isinstance(n, ast.ImportFrom) else ",".join(a.name for a in n.names)
        for n in ast.walk(parsed)
        if isinstance(n, (ast.Import, ast.ImportFrom))
    ]
    profile.append(
        {
            "path": p,
            "loc": len(source.splitlines()),
            "nonblank_non_comment": sum(
                bool(line.strip()) and not line.lstrip().startswith("#")
                for line in source.splitlines()
            ),
            "functions": functions,
            "imports": imports,
        }
    )
print(
    json.dumps(
        {
            "tracked": len(tracked),
            "python": profile,
            "activity_edges": sorted(actual_edges),
        },
        indent=2,
    )
)
