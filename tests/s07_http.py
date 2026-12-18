"""Actual Django middleware + PostgreSQL; independent expected effects per route."""

import json
import os
import re
import tempfile
from datetime import timedelta
from html import unescape
from pathlib import Path
from unittest.mock import patch

import django
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from django.utils import timezone

django.setup()
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission

from activity import documents
from activity.models import (
    CommandAttempt,
    Direction,
    Document,
    DocumentKind,
    HistoryFact,
    HistoryReference,
    OperationKind,
    Organization,
    Reminder,
    Request,
    Work,
    WorkDocument,
)

User = get_user_model()
checks = []


def ok(label, condition):
    assert condition, label
    checks.append(label)


def employee(name, permissions):
    u = User.objects.create_user(name, password="synthetic-s07-password")
    u.user_permissions.set(
        Permission.objects.filter(
            content_type__app_label="activity",
            content_type__model="work",
            codename__in=permissions,
        )
    )
    return u


perms = (
    "view_work",
    "participate_activity",
    "manage_activity",
    "correct_archive",
    "manage_catalog",
    "read_control",
)
actor = employee("s07-owner", perms)
other = employee("s07-other", ("view_work", "participate_activity"))
viewer = employee("s07-viewer", ("view_work",))
outsider = User.objects.create_superuser(
    "s07-outsider", password="synthetic-s07-password"
)
direction = Direction.objects.create(
    label="S07 Transport", code="S07_D", is_active=True
)
operation = OperationKind.objects.create(
    label="S07 Review", code="S07_O", is_active=True
)
doc_kind = DocumentKind.objects.create(label="S07 Memo", code="S07_K", is_active=True)
today = timezone.localdate().isoformat()
tomorrow = (timezone.localdate() + timedelta(days=1)).isoformat()
moment = (timezone.localtime() + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M")
base = {
    "direction": direction.pk,
    "operation": operation.pk,
    "context_note": "S07 context",
}
doc_ctx = {
    "direction": direction.pk,
    "document_kind": doc_kind.pk,
    "purpose": "basis",
    "context_note": "S07 original",
}


def client(user=None):
    c = Client(enforce_csrf_checks=True)
    if user:
        page = c.get(reverse("activity:login"))
        assert page.status_code == 200
        response = c.post(
            reverse("activity:login"),
            {
                "username": user.username,
                "password": "synthetic-s07-password",
                "csrfmiddlewaretoken": c.cookies[settings.CSRF_COOKIE_NAME].value,
            },
        )
        assert response.status_code == 302, response.content[:300]
    return c


c = client(actor)
b = client(other)
v = client(viewer)
x = client(outsider)
anon = client()


def url(op, pk=0, **params):
    from urllib.parse import urlencode

    return reverse("activity:command", args=[op, pk]) + (
        "?" + urlencode({"prepare": 1, **params}) if params else ""
    )


def tokens(response):
    assert response.status_code == 200, (response.status_code, response.content[:800])
    data = response.content.decode()
    return {
        k: unescape(re.search(r'name="' + k + r'"[^>]*value="([^"]*)"', data).group(1))
        if re.search(r'name="' + k + r'"[^>]*value="([^"]*)"', data)
        else ""
        for k in ("attempt", "expected")
    }


def prepare(op, pk=0, **scope):
    u = url(op, pk, **scope)
    before = (HistoryFact.objects.count(), CommandAttempt.objects.count())
    p = c.get(u)
    t = tokens(p)
    assert (HistoryFact.objects.count(), CommandAttempt.objects.count()) == before, op
    return u, t


def send(u, t, data, *, who=c, csrf=True):
    return who.post(
        u,
        {
            **t,
            **data,
            **(
                {"csrfmiddlewaretoken": who.cookies[settings.CSRF_COOKIE_NAME].value}
                if csrf
                else {}
            ),
        },
    )


def command(op, pk, data, *, scope=None, fact=None):
    u, t = prepare(op, pk, **(scope or {}))
    before = HistoryFact.objects.count()
    last_id = (
        HistoryFact.objects.order_by("-id").values_list("pk", flat=True).first() or 0
    )
    r = send(u, t, data)
    assert r.status_code == 302, (
        op,
        r.status_code,
        re.findall(
            r'<ul class="errorlist[^>]*>.*?</ul>', r.content.decode(), re.DOTALL
        )[:5],
    )
    if fact:
        assert (
            HistoryFact.objects.count() > before
            and HistoryFact.objects.filter(kind=fact, id__gt=last_id).exists()
        )
    # Resolve redirected subject from actual PRG; all routes are read-only.
    assert c.get(r.url).status_code == 200, (op, r.url)
    ok(f"OP{op:02d} confirmed PRG", True)
    return int(r.url.rstrip("/").split("/")[-1]) if "/card/" in r.url else r.url


def register(note):
    return command(
        1,
        0,
        {
            **base,
            "description": note,
            "assignee": actor.pk,
            "priority": "normal",
            "due_date": tomorrow,
        },
        fact="FACT-01",
    )


def counts():
    return (
        Work.objects.count(),
        Document.objects.count(),
        Request.objects.count(),
        Reminder.objects.count(),
        HistoryFact.objects.count(),
        CommandAttempt.objects.count(),
    )


ok("native auth required GET", anon.get(reverse("activity:home")).status_code == 302)
ok("native CSRF precedes auth POST", anon.post(url(1), {}).status_code == 403)
ok(
    "superuser no implicit subject right",
    x.get(reverse("activity:home")).status_code == 404,
)
ok("viewer cannot manage", v.get(url(1)).status_code == 403)
ok("GET selection read only", c.get(url(24)).status_code == 200)
w1 = register("S07 work <script>bad()</script>")
work_row = Work.objects.get(pk=w1)
ok(
    "work created actual meaning",
    work_row.state == "open" and work_row.assignee_id == actor.pk,
)
page = c.get(reverse("activity:card", args=["work", w1]))
ok(
    "template escaping",
    b"&lt;script&gt;" in page.content and b"<script>bad()" not in page.content,
)
u, t = prepare(1)
old = counts()
invalid = send(u, t, {**base, "priority": "bad", "assignee": actor.pk})
ok(
    "400 bound form retains input",
    invalid.status_code == 400
    and b"S07 context" in invalid.content
    and counts() == old,
)
ok(
    "CSRF rejected and no mutation",
    send(u, t, {**base, "priority": "normal"}, csrf=False).status_code == 403
    and counts() == old,
)
ok(
    "405 on unsupported method",
    c.put(u, HTTP_X_CSRFTOKEN=c.cookies[settings.CSRF_COOKIE_NAME].value).status_code
    == 405
    and counts() == old,
)
ok("unknown OP30 not exposed", c.get(url(30)).status_code == 404)
ok(
    "POST to read route rejected",
    c.post(
        reverse("activity:home"),
        {"csrfmiddlewaretoken": c.cookies[settings.CSRF_COOKIE_NAME].value},
    ).status_code
    == 405,
)
done = command(
    2,
    0,
    {**base, "performed_date": today, "result_text": "S07 finished"},
    fact="FACT-04",
)
ok("OP02 completed independent", Work.objects.get(pk=done).state == "completed")
u, t = prepare(3, w1)
old = counts()
r = send(u, t, {"change_fields": "description", "description": "S07 changed"})
ok(
    "OP03 effect and exact receipt",
    r.status_code == 302
    and Work.objects.get(pk=w1).description == "S07 changed"
    and HistoryFact.objects.count() == old[-2] + 1,
)
after = counts()
ok(
    "OP03 identical POST replay",
    send(
        u, t, {"change_fields": "description", "description": "S07 changed"}
    ).status_code
    == 302
    and counts() == after,
)
ok(
    "OP03 changed intent rejected",
    send(u, t, {"change_fields": "description", "description": "different"}).status_code
    == 409
    and counts() == after,
)
u1, t1 = prepare(3, w1)
u2, t2 = prepare(3, w1)
assert (
    send(
        u2, t2, {"change_fields": "description", "description": "S07 fresh"}
    ).status_code
    == 302
)
old = counts()
ok(
    "OP03 stale expected not regenerated",
    send(
        u1, t1, {"change_fields": "description", "description": "S07 stale"}
    ).status_code
    == 409
    and counts() == old,
)
ok(
    "forbidden malformed body before shape",
    send(u1, t1, {"unknown": "anything"}, who=b).status_code == 403 and counts() == old,
)
command(4, w1, {}, scope={"target": other.pk}, fact="FACT-03")
ok("OP04 assignment persisted", Work.objects.get(pk=w1).assignee_id == other.pk)
command(4, w1, {}, scope={"target": actor.pk}, fact="FACT-03")
command(5, w1, {"content": "S07 comment"}, fact="FACT-07")
note = HistoryFact.objects.filter(work_id=w1, kind="FACT-07").latest("id")
command(
    25,
    w1,
    {"correction": "S07 truthful", "reason": "mistake"},
    scope={"fact_id": note.pk},
    fact="FACT-24",
)
ok(
    "assertion not overwritten",
    HistoryFact.objects.get(pk=note.pk).payload == note.payload
    and HistoryReference.objects.filter(
        target_fact=note, role="corrected_assertion"
    ).exists(),
)
w2 = register("S07 second work")
with tempfile.TemporaryDirectory(prefix="s07-store-") as root:
    os.environ["VEQTA_LOCAL_STORAGE_ROOT"] = root
    raw = b"S07 bytes proof"

    def upload():
        return SimpleUploadedFile("s07-original.txt", raw)

    d = command(9, w1, {**doc_ctx, "upload": upload()}, fact="FACT-08")
    doc = Document.objects.get(pk=d)
    ok("OP09 original exact bytes", Path(root, doc.relative_path).read_bytes() == raw)
    download = c.get(reverse("activity:original", args=[d]))
    try:
        ok(
            "authorized original download",
            download.status_code == 200
            and b"".join(download.streaming_content) == raw
            and "s07-original.txt" in download["Content-Disposition"],
        )
    finally:
        download.close()
    ok(
        "unauthorized original",
        x.get(reverse("activity:original", args=[d])).status_code == 404,
    )
    command(
        10,
        w2,
        {"purpose": "material", "use_meaning": "assignment"},
        scope={"document_id": d},
        fact="FACT-10",
    )
    ok(
        "OP10 relation",
        WorkDocument.objects.filter(
            work_id=w2, document_id=d, purpose="material"
        ).exists(),
    )
    source = HistoryFact.objects.filter(work_id=w2, kind="FACT-10").latest("id")
    command(
        12,
        source.pk,
        {"replacement_targets": f"work:{w2}:basis", "reason": "wrong purpose"},
        scope={"work_ids": str(w2)},
        fact="FACT-11",
    )
    ok(
        "OP12 correction projection",
        not WorkDocument.objects.filter(
            work_id=w2, document_id=d, purpose="material"
        ).exists()
        and WorkDocument.objects.filter(
            work_id=w2, document_id=d, purpose="basis"
        ).exists(),
    )
    command(
        11,
        d,
        {"change_fields": "number", "number": "00042", "reason": "metadata correction"},
        fact="FACT-09",
    )
    ok(
        "OP11 original invariant",
        Document.objects.get(pk=d).number == "00042"
        and Path(root, doc.relative_path).read_bytes() == raw,
    )
    d2 = command(
        13,
        w1,
        {
            **doc_ctx,
            "upload": SimpleUploadedFile("edition.txt", b"new edition"),
            "previous_document_id": d,
            "description": "new edition",
        },
        fact="FACT-12",
    )
    ok("OP13 independent original", d2 != d and Document.objects.filter(pk=d).exists())
    u, t = prepare(9, w1)
    with patch.object(
        documents.storage.LocalStorage,
        "publish",
        side_effect=documents.ArchiveUnavailable("synthetic injection"),
    ):
        rr = send(u, t, {**doc_ctx, "upload": upload()})
    ok(
        "503 unknown preserves signed attempt",
        rr.status_code == 503 and t["attempt"].encode() in rr.content,
    )
    retry = reverse("activity:reconcile", args=[9, w1])
    rr = send(retry, t, {**doc_ctx, "upload": upload()})
    ok("OP29 same intent recovery", rr.status_code == 302)
    old = counts()
    ok(
        "OP29 confirmed replay exactly once",
        send(retry, t, {**doc_ctx, "upload": upload()}).status_code == 302
        and counts() == old,
    )
    ok(
        "technical path not rendered",
        doc.relative_path.encode()
        not in c.get(reverse("activity:card", args=["document", d])).content,
    )
    ok(
        "document number search exact",
        b"00042" in c.get(reverse("activity:card", args=["document", d])).content,
    )
    r = command(
        14,
        w1,
        {
            "subject": "S07 question",
            "recipient": "office",
            "sent_date": today,
            "due_date": tomorrow,
            "original_ids": str(d),
        },
        fact="FACT-13",
    )
    command(
        15,
        r,
        {"contact_date": today, "content": "S07 contact", "original_ids": str(d)},
        scope={"work_id": w1},
        fact="FACT-14",
    )
    new_due = (timezone.localdate() + timedelta(days=2)).isoformat()
    command(
        17,
        r,
        {"due_date": new_due, "reason": "agreed"},
        scope={"work_id": w1},
        fact="FACT-16",
    )
    ok("OP17 changed date", Request.objects.get(pk=r).due_date.isoformat() == new_due)
    command(
        16,
        r,
        {
            "response_date": today,
            "response_text": "S07 answer",
            "assessment": "sufficient",
        },
        scope={"work_id": w1, "original_ids": str(d)},
        fact="FACT-15",
    )
    ok("OP16 fulfilled", Request.objects.get(pk=r).state == "fulfilled")
    sufficient = HistoryFact.objects.filter(request_id=r, kind="FACT-15").latest("id")
    command(
        19,
        r,
        {"sufficient_fact_id": sufficient.pk, "reason": "partial actually"},
        scope={"work_id": w1},
        fact="FACT-18",
    )
    ok("OP19 pending restored", Request.objects.get(pk=r).state == "pending")
    command(
        18,
        r,
        {"reason_kind": "no_longer_needed", "reason": "closed request"},
        scope={"work_id": w1},
        fact="FACT-17",
    )
    m = command(
        20, w1, {"attention_at": moment, "action_note": "S07 attention"}, fact="FACT-19"
    )
    later = (timezone.localtime() + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M")
    command(
        21,
        m,
        {"attention_at": later, "reason": "new moment"},
        scope={"work_id": w1},
        fact="FACT-20",
    )
    ok(
        "OP21 changed instant",
        timezone.localtime(Reminder.objects.get(pk=m).attention_at).strftime(
            "%Y-%m-%dT%H:%M"
        )
        == later,
    )
    command(22, m, {"action": "checked"}, scope={"work_id": w1}, fact="FACT-21")
    ok("OP22 handled", Reminder.objects.get(pk=m).state == "handled")
    m2 = command(
        20, w1, {"attention_at": moment, "action_note": "S07 stop"}, fact="FACT-19"
    )
    command(23, m2, {"reason": "not needed"}, scope={"work_id": w1}, fact="FACT-22")
    ok("OP23 stopped", Reminder.objects.get(pk=m2).state == "stopped")
    command(
        6,
        w1,
        {"performed_date": today, "result_text": "S07 done"},
        scope={"original_ids": str(d)},
        fact="FACT-04",
    )
    ok("OP06 completed with original", Work.objects.get(pk=w1).state == "completed")
    command(8, w1, {"reason": "reopened"}, fact="FACT-06")
    command(
        7,
        w1,
        {"reason_kind": "no_longer_needed", "reason": "cancelled"},
        fact="FACT-05",
    )
    ok("OP07 cancelled", Work.objects.get(pk=w1).state == "cancelled")
    os.environ.pop("VEQTA_LOCAL_STORAGE_ROOT")
command(
    24,
    0,
    {"action": "create", "label": "S07 organization"},
    scope={"catalog_kind": "organization"},
    fact="FACT-23",
)
org = Organization.objects.get(label="S07 organization")
command(
    24,
    org.pk,
    {"action": "rename", "label": "S07 renamed"},
    scope={"catalog_kind": "organization"},
    fact="FACT-23",
)
ok("OP24 persisted", Organization.objects.get(pk=org.pk).label == "S07 renamed")
old = counts()
for name, path in [
    ("OP26 registry", reverse("activity:registry", args=["work"])),
    ("OP26 card", reverse("activity:card", args=["work", w1])),
    ("OP26 history", reverse("activity:collection", args=["work", w1, "history"])),
    ("OP26 catalog", reverse("activity:selector", args=["organization"])),
    (
        "OP27 exact search",
        reverse("activity:search", args=["work"]) + "?mode=direct&text=S07",
    ),
    (
        "OP28 control",
        reverse("activity:control", args=["work"])
        + "?metric=work_cancelled&direction_id="
        + str(direction.pk),
    ),
]:
    response = c.get(path)
    ok(name, response.status_code == 200 and counts() == old)
ok(
    "OP28 explicit delegated permission",
    b.get(reverse("activity:control", args=["work"])).status_code == 403,
)
ok(
    "invalid filter 400 no widening",
    c.get(
        reverse("activity:registry", args=["work"]) + "?direction_id=not-int"
    ).status_code
    == 400,
)
ok("foreign child scope 404", c.get(url(17, r, work_id=w2)).status_code == 404)
ok(
    "unknown read filter 400",
    c.get(reverse("activity:registry", args=["work"]) + "?unknown=1").status_code
    == 400,
)
page = c.get(reverse("activity:registry", args=["work"]) + "?limit=1")
next_url = unescape(
    re.search(r'href="([^"]+cursor[^"]+)"', page.content.decode()).group(1)
)
fragment = c.get(
    reverse("activity:registry", args=["work"]) + next_url,
    HTTP_HX_REQUEST="true",
    HTTP_HX_TARGET="section#results",
)
ok(
    "HTMX partial same pagination semantics",
    fragment.status_code == 200
    and b'id="results"' in fragment.content
    and b"<!doctype html>" not in fragment.content,
)
ok(
    "signed cursor bound to actor",
    b.get(reverse("activity:registry", args=["work"]) + next_url).status_code == 400,
)
ok("GETs no domain mutations", counts() == old)
search_url = reverse("activity:search", args=["work"])
data = {
    "mode": "direct",
    "text": "S07",
    "limit": 1,
    "csrfmiddlewaretoken": c.cookies[settings.CSRF_COOKIE_NAME].value,
}
r = c.post(search_url, data)
ok("read-only POST batch search", r.status_code == 200 and counts() == old)
cursor = unescape(
    re.search(r'name="cursor" value="([^"]+)"', r.content.decode()).group(1)
)
as_of = unescape(
    re.search(r'name="as_of" value="([^"]+)"', r.content.decode()).group(1)
)
r2 = c.post(search_url, {**data, "cursor": cursor, "as_of": as_of})
ok(
    "read-only POST search keyset same intent",
    r2.status_code == 200 and r2.content != r.content and counts() == old,
)
ok(
    "POST search CSRF protected",
    c.post(search_url, {"mode": "direct", "text": "S07"}).status_code == 403,
)
browser_closed = register("S08C browser historical Work")
command(
    6,
    browser_closed,
    {"performed_date": today, "result_text": "S08C prior result"},
    scope={"original_ids": ""},
    fact="FACT-04",
)
Path(os.environ["VEQTA_EVIDENCE"], "s07-browser-fixture.json").write_text(
    json.dumps(
        {
            "direction": direction.pk,
            "operation": operation.pk,
            "actor": actor.pk,
            "document_kind": doc_kind.pk,
            "closed_work": browser_closed,
        }
    )
)
print(
    json.dumps(
        {
            "checks": checks,
            "count": len(checks),
            "op_ingress": list(range(1, 30)),
            "external_op30": "HOLD",
        },
        ensure_ascii=False,
        indent=2,
    )
)
