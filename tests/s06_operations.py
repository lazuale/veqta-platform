"""Independent S06 oracles, actual PostgreSQL runtime, including malformed legacy payloads."""

import gzip
import hashlib
import io
import json
import re
import tempfile
import threading
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import patch

import django
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError, close_old_connections, connection
from django.http import Http404

django.setup()
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission

from activity import (
    access,
    assignments,
    attempts,
    documents,
    queries,
    search,
    storage,
    work,
)
from activity.models import (
    CommandAttempt,
    Direction,
    Document,
    DocumentIdentifier,
    DocumentKind,
    DocumentOrganization,
    DocumentSite,
    HistoryDocument,
    HistoryFact,
    HistoryReference,
    OperationKind,
    Organization,
    Reminder,
    Request,
    Site,
    Work,
    WorkDocument,
    WorkIdentifier,
    WorkOrganization,
    WorkSite,
)

checks = []
NOW = datetime(2026, 1, 2, 21, 30, tzinfo=UTC)  # Moscow Jan 3.
DAY = date(2026, 1, 3)
ROOT = Path(__file__).resolve().parents[1]
with gzip.open(ROOT / "docs/VEQTA-N08-V01-V05-Final-Blueprint.json.gz") as stream:
    CANON = json.load(stream)["effective_N08"]["search"]


def ok(name, condition):
    assert condition, name
    checks.append(name)


def reject(name, exc, fn, code=None):
    try:
        fn()
    except exc as e:
        if code:
            assert e.code == code, (name, e)
        checks.append(name)
    else:
        raise AssertionError(name)


def employee(name, *extra):
    actor = get_user_model().objects.create_user(
        username="s06-" + name, password="synthetic"
    )
    actor.user_permissions.add(
        *Permission.objects.filter(
            content_type__app_label="activity",
            content_type__model="work",
            codename__in=("view_work", "participate_activity", *extra),
        )
    )
    return actor


actor = employee("reader", "read_control", "manage_activity")
viewer = employee("viewer")
outsider = get_user_model().objects.create_superuser(
    username="s06-outsider", password="synthetic"
)
direction = Direction.objects.create(
    label="S06 direction", code="S06_D", is_active=True
)
operation = OperationKind.objects.create(
    label="S06 operation", code="S06_O", is_active=True
)
kind = DocumentKind.objects.create(label="S06 kind", code="S06_K", is_active=True)
org = Organization.objects.create(label="S06 org", is_active=True)


def token(op, **scope):
    return attempts.issue_attempt(actor.pk, op, scope or {"kind": "creation"})


def new_work(**kw):
    return Work.objects.create(
        direction=direction,
        operation_kind=operation,
        state="open",
        priority="normal",
        **kw,
    )


def live_work(note):
    return work.register_work(
        actor,
        {"direction": direction.pk, "operation": operation.pk, "context_note": note},
        attempt=token("OP-01"),
    )["subject"]["id"]


def doc_fixture(i):
    return Document.objects.create(
        direction=direction,
        document_kind=kind,
        original_name="fixture-" + str(i),
        size_bytes=0,
        sha256="0" * 64,
        relative_path=f"d-{direction.pk}/2026/01/k-{kind.pk}/{i:032x}",
    )


def fact(kind, subject, payload):
    return HistoryFact.objects.create(
        kind=kind,
        actor=actor,
        actor_label="synthetic",
        recorded_at=NOW,
        payload=payload,
        **{subject._meta.db_table: subject},
    )


def read(kind="work", **kwargs):
    return queries.read_activity(actor=actor, kind=kind, as_of=NOW, **kwargs)


def find(kind="work", **kwargs):
    return search.search_activity(actor=actor, kind=kind, as_of=NOW, **kwargs)


def ids(page):
    return [r["id"] for r in page["rows"]]


def control(metric, **kw):
    return queries.read_control(
        actor=actor,
        metric=metric,
        as_of=NOW,
        filters={"direction_id": direction.pk},
        **kw,
    )


w1 = new_work(
    description="S06 alpha literal_%", due_date=date(2026, 1, 2), assignee=actor
)
w2 = new_work(description="S06 beta", due_date=DAY)
w3 = new_work(description="S06 gamma", due_date=date(2026, 1, 4))
w4 = new_work(description="S06 no due")
for w in (w1, w2, w3, w4):
    fact("FACT-01", w, {"initial_context": {"description": w.description or ""}})
WorkOrganization.objects.create(work=w1, organization=org)
r1 = Request.objects.create(
    work=w1,
    subject="request",
    recipient="target",
    due_date=date(2026, 1, 2),
    state="pending",
)
r2 = Request.objects.create(
    work=w1,
    subject="request",
    recipient="target",
    due_date=date(2026, 1, 2),
    state="pending",
)
r3 = Request.objects.create(
    work=w2, subject="request", recipient="target", due_date=DAY, state="pending"
)
m1 = Reminder.objects.create(
    work=w1, request=r1, action_note="attention", attention_at=NOW, state="active"
)
m2 = Reminder.objects.create(
    work=w1, action_note="handled", attention_at=NOW, state="handled"
)
ok("Moscow overdue day boundary", ids(control("work_overdue")) == [w1.pk])
ok("Moscow due today distinct", ids(control("work_today")) == [w2.pk])
ok(
    "future and no date remain visible",
    ids(control("work_upcoming")) == [w3.pk] and ids(control("work_no_due")) == [w4.pk],
)
ok(
    "unassigned explicit predicate",
    set(ids(control("work_unassigned"))) == {w2.pk, w3.pk, w4.pk},
)
ok(
    "two pending requests one work, exact grain",
    control("request_overdue")["count"] == 2
    and set(ids(control("request_overdue"))) == {r1.pk, r2.pk},
)
ok("one Work grain not multiplied", control("work_overdue")["count"] == 1)
ok(
    "due instant inclusive, handled excluded",
    ids(control("reminder_due")) == [m1.pk]
    and ids(control("reminder_handled")) == [m2.pk],
)
ok("independent org filter", ids(read(filters={"organization_id": org.pk})) == [w1.pk])
ok(
    "explicit null assignee filter",
    set(ids(read(filters={"direction_id": direction.pk, "assignee_id": None})))
    == {w2.pk, w3.pk, w4.pk},
)
ok(
    "date semantics due vs registration",
    ids(
        read(
            filters={"direction_id": direction.pk},
            period_semantics="due_date",
            period=[DAY, DAY],
        )
    )
    == [w2.pk]
    and set(
        ids(
            read(
                filters={"direction_id": direction.pk},
                period_semantics="registration",
                period=[DAY, DAY],
            )
        )
    )
    == {w1.pk, w2.pk, w3.pk, w4.pk},
)
ok(
    "registration excludes unrelated day",
    not ids(
        read(
            filters={"direction_id": direction.pk},
            period_semantics="registration",
            period=["2026-01-02", "2026-01-02"],
        )
    ),
)
first = read(filters={"direction_id": direction.pk}, limit=2)
second = read(
    filters={"direction_id": direction.pk}, limit=2, cursor=first["next_cursor"]
)
ok(
    "stable keyset registry pages",
    ids(first) + ids(second) == [w4.pk, w3.pk, w2.pk, w1.pk] and not second["has_more"],
)
reject(
    "cursor bound filter",
    ValidationError,
    lambda: read(
        filters={"direction_id": direction.pk, "state": "open"},
        limit=2,
        cursor=first["next_cursor"],
    ),
    "invalid_cursor",
)
reject(
    "cursor bound actor",
    ValidationError,
    lambda: queries.read_activity(
        actor=viewer,
        kind="work",
        as_of=NOW,
        filters={"direction_id": direction.pk},
        limit=2,
        cursor=first["next_cursor"],
    ),
    "invalid_cursor",
)
reject(
    "cursor tamper",
    ValidationError,
    lambda: read(
        filters={"direction_id": direction.pk},
        limit=2,
        cursor=first["next_cursor"] + "x",
    ),
    "invalid_cursor",
)
reject(
    "invalid filter never ALL",
    ValidationError,
    lambda: read(filters={"unknown": 1}),
    "invalid_filter",
)
reject(
    "invalid size never ALL", ValidationError, lambda: read(limit=101), "invalid_filter"
)
reject(
    "control delegated explicit",
    PermissionDenied,
    lambda: queries.read_control(actor=viewer, metric="work_open", as_of=NOW),
)
reject(
    "superuser no implicit visibility",
    Http404,
    lambda: queries.read_activity(actor=outsider, kind="work", as_of=NOW),
)
reject(
    "superuser no search bypass",
    Http404,
    lambda: search.search_activity(actor=outsider, kind="work", as_of=NOW, text="S06"),
)
reject("empty search", ValidationError, lambda: find(text=" "), "invalid_term")
reject(
    "explicit unknown type",
    ValidationError,
    lambda: find(typed_terms=[{"kind": "bad", "raw_value": "001"}]),
    "invalid_term",
)
reject(
    "too many terms",
    ValidationError,
    lambda: find(typed_terms=[{"raw_value": "001"}] * 2001),
    "too_large",
)
ok(
    "literal percent underscore",
    ids(find(text="alpha literal_%", mode="direct")) == [w1.pk],
)
ok("case sensitive exact literal", not ids(find(text="ALPHA literal_%", mode="direct")))
WorkIdentifier.objects.bulk_create(
    [
        WorkIdentifier(work=w1, kind="waybill", raw_value="S06-001"),
        WorkIdentifier(work=w2, kind=None, raw_value="S06-001"),
        WorkIdentifier(work=w3, kind="waybill", raw_value="S06-1"),
        WorkIdentifier(work=w1, kind="memo", raw_value="S06-001"),
    ]
)
ok(
    "typed exact raw zeros",
    ids(find(typed_terms=[{"kind": "waybill", "raw_value": "S06-001"}], mode="direct"))
    == [w1.pk],
)
ok(
    "explicit NULL-kind",
    ids(find(typed_terms=[{"kind": None, "raw_value": "S06-001"}], mode="direct"))
    == [w2.pk],
)
ok(
    "untyped ANY, dedup",
    ids(find(typed_terms=[{"raw_value": "S06-001"}], mode="direct")) == [w2.pk, w1.pk],
)
ok(
    "identifier ANY and text AND",
    ids(
        find(
            typed_terms=[{"raw_value": "S06-001"}, {"raw_value": "S06-1"}],
            text="alpha",
            mode="direct",
        )
    )
    == [w1.pk],
)
ok(
    "full raw not trimmed",
    not ids(find(typed_terms=[{"raw_value": "S06-001 "}], mode="direct")),
)
batch = find(
    typed_terms=[{"raw_value": f"missing-{i}"} for i in range(1999)]
    + [{"raw_value": "S06-001"}],
    mode="direct",
)
ok("2000 terms exact independent oracle", ids(batch) == [w2.pk, w1.pk])
sp = find(typed_terms=[{"raw_value": "S06-001"}], mode="direct", limit=1)
ok(
    "search cursor bound and deterministic",
    ids(sp) == [w2.pk]
    and ids(
        find(
            typed_terms=[{"raw_value": "S06-001"}],
            mode="direct",
            limit=1,
            cursor=sp["next_cursor"],
        )
    )
    == [w1.pk],
)
reject(
    "search cursor bound exact terms",
    ValidationError,
    lambda: find(
        typed_terms=[{"raw_value": "S06-1"}],
        mode="direct",
        limit=1,
        cursor=sp["next_cursor"],
    ),
    "invalid_cursor",
)

# Actual public writer paths and immutable selected result: no synthesized current membership.
with tempfile.TemporaryDirectory() as tmp:
    resource = storage.LocalStorage(Path(tmp))
    a = live_work("S06-hop-source")
    b = live_work("S06-hop-target")
    c = live_work("S06-hop-third")
    content = b"secret-file-content-S06"
    u = documents.Upload(
        "S06 documentary",
        len(content),
        hashlib.sha256(content).hexdigest(),
        io.BytesIO(content),
    )
    original = documents.register_original(
        actor,
        a,
        u,
        {"direction": direction.pk, "document_kind": kind.pk, "number": "S06-doc-001"},
        "result",
        attempt=token("OP-09", work_id=a),
        expected=documents.expected_registration(actor, a),
        resource=resource,
    )
    did = original["subject"]["id"]
    source = original["fact_ids"][0]
    # Source FACT08 is second? locate exact assignment via table rather than receipt order.
    source = HistoryDocument.objects.get(
        document_id=did, slot="assignment_result"
    ).fact_id
    with documents.read_original(actor, did, resource=resource) as stream:
        ok(
            "authorized confirmed descriptor read no DB transaction",
            not connection.in_atomic_block and stream.read() == content,
        )
    reject(
        "file read outsider",
        Http404,
        lambda: documents.read_original(outsider, did, resource=resource).__enter__(),
    )
    ok(
        "file bytes never searched",
        not ids(find("document", text="secret-file-content-S06")),
    )
    ok(
        "exact document number mode",
        ids(
            find(
                "document",
                typed_terms=[{"kind": "number", "raw_value": "S06-doc-001"}],
                mode="direct",
            )
        )
        == [did],
    )
    ok(
        "one direct hop work to original",
        ids(find("document", text="S06-hop-source")) == [did],
    )
    # Record real use of another original under b; related cannot transitively promote c.
    replacement = assignments.use_original(
        actor,
        b,
        did,
        "basis",
        "assignment",
        attempt=token("OP-10", work_id=b, document_id=did),
    )
    ok("no two-hop work promotion", ids(find("work", text="S06-hop-source")) == [a])
    done = work.complete_work(
        actor,
        a,
        DAY,
        "S06-frozen-result",
        [did],
        expected=work.expected_work(actor, a, "OP-06", original_ids=[did]),
        attempt=token("OP-06", work_id=a),
    )
    correct_scope = {
        "source_fact_id": source,
        "document_id": did,
        "work_ids": sorted([a, b]),
    }
    assignments.correct_assignment(
        actor,
        source,
        [a, b],
        [{"fact_id": replacement["fact_ids"][0]}],
        "wrong assignment",
        expected=assignments.expected_assignment(actor, source, [a, b]),
        attempt=token("OP-12", **correct_scope),
    )
    ok(
        "current wrong assignment removed",
        not WorkDocument.objects.filter(work_id=a, document_id=did).exists(),
    )
    found = find("work", typed_terms=[{"kind": "number", "raw_value": "S06-doc-001"}])
    by = {r["id"]: {e["label"] for e in r["explanations"]} for r in found["rows"]}
    ok(
        "historical erroneous and valid related distinct",
        "historical_erroneous" in by[a] and "related" in by[b] and c not in by,
    )
    card = read(subject_id=a, collection="card")
    completion = card["effective_result_fact_id"]
    ok(
        "card effective result from FACT04",
        completion == done["fact_ids"][0] and card["subject"]["state"] == "completed",
    )
    snapshots = read(subject_id=a, collection="fact_documents", fact_id=completion)
    ok(
        "historical completion membership preserved",
        snapshots["rows"][0]["document_id"] == did
        and snapshots["rows"][0]["slot"] == "completion_original",
    )
    ok(
        "current originals independent",
        not read(subject_id=a, collection="originals")["rows"],
    )
    before = CommandAttempt.objects.count()
    find("document", text="S06-frozen-result")
    ok("search and read create no receipts", CommandAttempt.objects.count() == before)
    note = fact("FACT-07", Work.objects.get(pk=b), {"content": "S06-false-assertion"})
    fact24 = fact(
        "FACT-24",
        Work.objects.get(pk=b),
        {"correction": "S06-true-correction", "reason": "correction"},
    )
    HistoryReference.objects.create(
        fact=fact24, target_fact=note, role="corrected_assertion"
    )
    ok(
        "corrected fact explicitly labeled",
        any(
            e["label"] == "historical_erroneous" and e["fact_id"] == note.pk
            for e in find(text="S06-false-assertion", mode="direct")["rows"][0][
                "explanations"
            ]
        ),
    )
    ok(
        "history annotation exact source",
        next(
            x
            for x in read(subject_id=b, collection="history")["rows"]
            if x["id"] == note.pk
        )["is_erroneous"],
    )
    reject(
        "foreign historical fact scoped",
        Http404,
        lambda: read(subject_id=c, collection="fact_documents", fact_id=completion),
    )
    ok(
        "performed date independent registration date",
        ids(
            read(
                filters={"direction_id": direction.pk},
                period_semantics="performed",
                period=[DAY, DAY],
            )
        )
        == [a],
    )


# Independent frozen path inventory, not production extraction code.
def expand(path):
    match = re.search(r"\{([^{}]+)\}", path)
    if not match:
        return [path]
    return [
        v
        for x in match[1].split(",")
        for v in expand(path[: match.start()] + x + path[match.end() :])
    ]


def fixture(path, value):
    if not path:
        return value
    head, *tail = path
    out = fixture(tail, value)
    return {head[:-2]: [None, 42, {}, out]} if head.endswith("[]") else {head: out}


def subject(fkind, i):
    n = int(fkind[-2:])
    if n in (1, 2, 3, 4, 5, 6, 7, 10, 11, 24):
        return new_work()
    if n in (8, 9, 12):
        return doc_fixture(i)
    if n in (13, 14, 15, 16, 17, 18):
        return Request.objects.create(
            work=w1,
            subject="fixture",
            recipient="fixture",
            due_date=DAY,
            state="pending",
        )
    if n in (19, 20, 21, 22):
        return Reminder.objects.create(work=w1, attention_at=NOW, state="active")
    return Organization.objects.create(label="fixture", is_active=True)


expected = {}
path_count = 0
for fkind, abbreviations in CANON["history"].items():
    for path in [p for a in abbreviations for p in expand(a)]:
        path_count += 1
        good = subject(fkind, path_count * 2 + 10000)
        bad = subject(fkind, path_count * 2 + 10001)
        marker = "S06-path-valid"
        f = fact(fkind, good, fixture(path.split("."), marker))
        fact(fkind, bad, fixture(path.split("."), [marker]))
        expected.setdefault(good._meta.db_table, {})[good.pk] = (f.pk, path)
for path in [p for a in CANON["history_document"] for p in expand(a)]:
    path_count += 1
    d = doc_fixture(path_count * 2 + 10000)
    bad = doc_fixture(path_count * 2 + 10001)
    f = fact("FACT-07", w1, {"content": "snapshot source"})
    HistoryDocument.objects.create(
        fact=f,
        document=d,
        slot="comment_original",
        snapshot=fixture(path.removeprefix("snapshot.").split("."), "S06-path-valid"),
    )
    HistoryDocument.objects.create(
        fact=f,
        document=bad,
        slot="comment_original",
        snapshot=fixture(path.removeprefix("snapshot.").split("."), ["S06-path-valid"]),
    )
    expected.setdefault("document", {})[d.pk] = (f.pk, path)
for k, exp in expected.items():
    result = find(k, text="S06-path-valid", mode="direct", limit=100)
    ok("all frozen paths exact kind " + k, set(ids(result)) == set(exp))
    for item in result["rows"]:
        fid, path = exp[item["id"]]
        ok(
            "exact explanation " + k + " " + path,
            any(
                x["fact_id"] == fid and x["path"] == path for x in item["explanations"]
            ),
        )

# Identifier malformed siblings and exact path classes, independently assembled.
wx = new_work()
fact(
    "FACT-01",
    wx,
    {
        "initial_context": {
            "identifiers": [
                {"kind": "waybill", "raw_value": "S06-hist-001"},
                {"kind": None, "raw_value": "S06-null"},
                {"raw_value": "S06-missing"},
                {"kind": "waybill", "raw_value": 17},
                {"kind": "bad", "raw_value": "S06-invalid"},
                42,
            ]
        }
    },
)
ok(
    "historical typed strict object",
    ids(
        find(
            typed_terms=[{"kind": "waybill", "raw_value": "S06-hist-001"}],
            mode="direct",
        )
    )
    == [wx.pk],
)
ok(
    "historical explicit NULL",
    ids(find(typed_terms=[{"kind": None, "raw_value": "S06-null"}], mode="direct"))
    == [wx.pk],
)
for v in ("S06-missing", "17", "S06-invalid"):
    ok(
        "malformed identifier ignored " + v,
        not ids(find(typed_terms=[{"raw_value": v}], mode="direct")),
    )

# Independent exact identity and number paths, with no text/numeric coercion.
exact_expected = {}
exact_terms = []
for path_category, paths in (
    ("identifier", CANON["exact_identifier_paths"]),
    ("number", CANON["exact_number_paths"]),
):
    for path in [p for a in paths for p in expand(a)]:
        path_count += 1
        raw = f"S06-exact-{path_count:04d}"
        value = (
            {"kind": "waybill", "raw_value": raw}
            if path_category == "identifier"
            else raw
        )
        exact_terms.append(
            {
                "kind": "waybill" if path_category == "identifier" else "number",
                "raw_value": raw,
            }
        )
        if path.startswith("work_identifier."):
            obj = new_work()
            WorkIdentifier.objects.create(work=obj, kind="waybill", raw_value=raw)
        elif path.startswith("document_identifier."):
            obj = doc_fixture(40000 + path_count)
            DocumentIdentifier.objects.create(
                document=obj, kind="waybill", raw_value=raw
            )
        elif path == "document.number":
            obj = doc_fixture(40000 + path_count)
            obj.number = raw
            # Runtime metadata ACL allows number only; synthetic fixture update separate.
            obj.save(update_fields=["number"])
        elif path.startswith("history_document.snapshot."):
            obj = doc_fixture(40000 + path_count)
            f = fact("FACT-07", w1, {"content": "exact snapshot"})
            relative = path.removeprefix("history_document.snapshot.")
            if path_category == "identifier":
                relative = relative.removesuffix(".raw_value")
            HistoryDocument.objects.create(
                fact=f,
                document=obj,
                slot="comment_original",
                snapshot=fixture(relative.split("."), value),
            )
        else:
            fkind, relative = path.split(".", 1)
            obj = subject(fkind, 40000 + path_count)
            if path_category == "identifier":
                relative = relative.removesuffix(".raw_value")
            fact(fkind, obj, fixture(relative.split("."), value))
        exact_expected.setdefault(obj._meta.db_table, set()).add(obj.pk)
for k, exp in exact_expected.items():
    ok(
        "all exact identifier and number paths " + k,
        set(ids(find(k, typed_terms=exact_terms, mode="direct", limit=100))) == exp,
    )

# More than 10 independently matching paths/FACTs retains explicit more flag.
wm = new_work()
for _ in range(13):
    fact("FACT-07", wm, {"content": "S06-many-explanations"})
more = find(text="S06-many-explanations", mode="direct")["rows"][0]
ok(
    "bounded explanations and explicit more",
    len(more["explanations"]) == 10 and more["explanations_more"],
)
inactive = Organization.objects.create(label="inactive selected", is_active=False)
selector = read("organization", collection="selector", selected_ids=[inactive.pk])
ok(
    "inactive selected retained not selectable",
    inactive.pk in [r["id"] for r in selector["selected"]]
    and inactive.pk not in ids(selector),
)
h1 = read(subject_id=wm.pk, collection="history", limit=5)
h2 = read(subject_id=wm.pk, collection="history", limit=5, cursor=h1["next_cursor"])
ok(
    "history equal timestamps tie breaker",
    ids(h1) == sorted(ids(h1), reverse=True) and max(ids(h2)) < min(ids(h1)),
)
# Current text paths, deliberately independent literal construction.
site = Site.objects.create(label="S06-current-site", is_active=True)
current_dir = Direction.objects.create(
    label="S06-current-direction", code="S06_CUR_D", is_active=True
)
current_op = OperationKind.objects.create(
    label="S06-current-operation", code="S06_CUR_O", is_active=True
)
current_kind = DocumentKind.objects.create(
    label="S06-current-kind", code="S06_CUR_K", is_active=True
)
current_org = Organization.objects.create(label="S06-current-org", is_active=True)
cw = Work.objects.create(
    direction=current_dir,
    operation_kind=current_op,
    state="open",
    priority="normal",
    description="S06-current-description",
    context_note="S06-current-work-note",
    period_start=DAY,
    period_end=DAY,
)
cd = Document.objects.create(
    direction=current_dir,
    document_kind=current_kind,
    context_note="S06-current-doc-note",
    original_name="S06-current-filename",
    number="S06-current-number",
    document_date=DAY,
    sha256="a" * 64,
    size_bytes=0,
    relative_path=f"d-{current_dir.pk}/2026/01/k-{current_kind.pk}/{'b' * 32}",
    period_start=DAY,
    period_end=DAY,
)
WorkOrganization.objects.create(work=cw, organization=current_org)
DocumentOrganization.objects.create(document=cd, organization=current_org)
WorkSite.objects.create(work=cw, site=site)
DocumentSite.objects.create(document=cd, site=site)
cr = Request.objects.create(
    work=cw,
    subject="S06-current-subject",
    recipient="S06-current-recipient",
    due_date=DAY,
    state="pending",
)
cm = Reminder.objects.create(
    work=cw, action_note="S06-current-action", attention_at=NOW, state="active"
)
for typ, obj, markers in (
    ("work", cw, ("description", "work-note", "direction", "operation", "org", "site")),
    (
        "document",
        cd,
        ("filename", "doc-note", "number", "direction", "kind", "org", "site"),
    ),
    ("request", cr, ("subject", "recipient")),
    ("reminder", cm, ("action",)),
):
    for marker in markers:
        result = find(typ, text="S06-current-" + marker, mode="direct")
        ok(
            "current " + typ + " " + marker,
            ids(result) == [obj.pk]
            and result["rows"][0]["explanations"][0]["label"] == "direct_current",
        )
ok(
    "reporting period overlap",
    ids(
        read(
            filters={"direction_id": current_dir.pk},
            period_semantics="reporting",
            period=[DAY, DAY],
        )
    )
    == [cw.pk],
)
ok(
    "document calendar filter",
    ids(
        read(
            "document",
            filters={"direction_id": current_dir.pk},
            period_semantics="document_date",
            period=[DAY, DAY],
        )
    )
    == [cd.pk],
)
ok(
    "reminder attention calendar filter",
    ids(
        read(
            "reminder",
            filters={"direction_id": current_dir.pk},
            period_semantics="attention_date",
            period=[DAY, DAY],
        )
    )
    == [cm.pk],
)
for reason in ("registration_error", "no_longer_needed"):
    cancelled = Request.objects.create(
        work=cw,
        subject="cancelled",
        recipient="target",
        due_date=DAY,
        state="cancelled",
    )
    fact(
        "FACT-17",
        cancelled,
        {"reason_kind_and_text": {"kind": reason, "text": "fixture"}},
    )
    metric = (
        "request_registration_error"
        if reason == "registration_error"
        else "request_cancelled"
    )
    result = queries.read_control(
        actor=actor, metric=metric, as_of=NOW, filters={"direction_id": current_dir.pk}
    )
    ok(
        "request cancellation classification " + reason,
        result["count"] == 1 and ids(result) == [cancelled.pk],
    )

# Real concurrent count/detail snapshot: writer commits between the count and detail.
# Restrict metric to new unique direction, so the oracle is independent of other fixtures.
sd = Direction.objects.create(label="snapshot", code="S06_SNAPSHOT", is_active=True)
old = Work.objects.create(
    direction=sd, operation_kind=operation, state="open", priority="normal"
)
original_page = queries._page
committed = []


def insert():
    close_old_connections()
    try:
        committed.append(
            Work.objects.create(
                direction=sd, operation_kind=operation, state="open", priority="normal"
            ).pk
        )
    finally:
        connection.close()


def between(*args, **kwargs):
    thread = threading.Thread(target=insert)
    thread.start()
    thread.join(8)
    assert not thread.is_alive() and committed
    return original_page(*args, **kwargs)


with patch.object(queries, "_page", between):
    page = queries.read_control(
        actor=actor, metric="work_open", as_of=NOW, filters={"direction_id": sd.pk}
    )
ok(
    "real commit between count and detail consistent",
    page["count"] == 1 and ids(page) == [old.pk],
)
ok(
    "separate request sees committed row",
    queries.read_control(
        actor=actor, metric="work_open", as_of=NOW, filters={"direction_id": sd.pk}
    )["count"]
    == 2,
)
# Prove DB-level read-only guard, not just absence of writer calls.
with access.read_snapshot(actor, "OP-26"), connection.cursor() as cur:
    cur.execute("SHOW transaction_read_only")
    ok("read transaction read-only", cur.fetchone()[0] == "on")
    cur.execute("SHOW transaction_isolation")
    ok("read transaction repeatable read", cur.fetchone()[0] == "repeatable read")


def _write_inside():
    with access.read_snapshot(actor, "OP-26"):
        new_work()


reject(
    "DB writes rejected within read snapshot", DatabaseError, lambda: _write_inside()
)

print(
    json.dumps(
        {
            "checks": checks,
            "count": len(checks),
            "frozen_path_count": path_count,
            "count_detail_concurrent_commit": True,
            "profile": "independent literal oracles",
        },
        indent=2,
    )
)
