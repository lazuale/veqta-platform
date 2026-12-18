"""Independent runtime and local filesystem S05 oracles."""

import hashlib
import io
import json
import os
import tempfile
import threading
import time
from datetime import date
from pathlib import Path
from unittest.mock import patch

import django
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import OperationalError, close_old_connections, connection
from django.http import Http404

django.setup()

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission

from activity import assignments, attempts, documents, history, storage, work
from activity import obligations as ob
from activity.models import (
    CommandAttempt,
    Direction,
    Document,
    DocumentKind,
    HistoryDocument,
    HistoryFact,
    HistoryReference,
    OperationKind,
    Request,
    Work,
    WorkDocument,
)

checks, races, failures = [], [], []
DAY = date(2026, 1, 1)
DUE = date(2026, 2, 1)
DATA = b"synthetic-original\0" * 100
SHA = hashlib.sha256(DATA).hexdigest()


def ok(label, value):
    assert value, label
    checks.append(label)


def reject(label, exc, fn, code=None):
    try:
        fn()
    except exc as error:
        if code:
            assert error.code == code, (label, error)
        checks.append(label)
        failures.append(
            {
                "case": label,
                "error": type(error).__name__,
                "code": getattr(error, "code", None),
            }
        )
    else:
        raise AssertionError(label)


def employee(name, *extra):
    actor = get_user_model().objects.create_user(
        username="s05-" + name, password="synthetic"
    )
    actor.user_permissions.add(
        *Permission.objects.filter(
            content_type__app_label="activity",
            content_type__model="work",
            codename__in=("view_work", "participate_activity", *extra),
        )
    )
    return actor


alice = employee("alice")
bob = employee("bob")
manager = employee("manager", "manage_activity", "correct_archive", "manage_catalog")
outsider = get_user_model().objects.create_superuser(
    username="s05-outsider", password="synthetic"
)
direction = Direction.objects.create(
    label="S05 direction", code="S05_D", is_active=True
)
kind = DocumentKind.objects.create(label="S05 kind", code="S05_K", is_active=True)
operation = OperationKind.objects.create(
    label="S05 operation", code="S05_O", is_active=True
)
CTX = {
    "direction": direction.pk,
    "document_kind": kind.pk,
    "period": {"start": "2026-01-01", "end": "2026-01-31"},
    "number": "001",
    "identifiers": [{"kind": None, "raw_value": "raw"}],
}


def token(actor, op, **scope):
    return attempts.issue_attempt(actor.pk, op, scope or {"kind": "creation"})


def pk(result):
    return result["subject"]["id"]


def open_work(actor=alice):
    return pk(
        work.register_work(
            actor,
            {
                "direction": direction.pk,
                "operation": operation.pk,
                "context_note": "work",
            },
            attempt=token(actor, "OP-01"),
        )
    )


def upload(data=DATA, name="Sample.PDF", stream=True):
    return documents.Upload(
        name,
        len(data),
        hashlib.sha256(data).hexdigest(),
        io.BytesIO(data) if stream else None,
    )


def params(w, op="OP-09", actor=alice):
    return {
        "attempt": token(actor, op, work_id=w),
        "expected": documents.expected_registration(actor, w, op),
    }


def reg(w, p, *, actor=alice, content=None, ctx=CTX, purpose="basis"):
    return documents.register_original(
        actor, w, content or upload(), ctx, purpose, resource=resource, **p
    )


def resume(w, p, *, actor=alice, content=None, ctx=CTX):
    return documents.reconcile_registration(
        actor,
        "OP-09",
        w,
        content or upload(stream=False),
        ctx,
        "basis",
        resource=resource,
        **p,
    )


def row(w, p):
    return CommandAttempt.objects.get(
        pk=attempts.decode_attempt(p["attempt"], alice.pk, "OP-09", {"work_id": w})
    )


def bytes_at(doc):
    return (root / doc.relative_path).read_bytes()


def current_counts():
    return tuple(
        m.objects.count()
        for m in (
            Document,
            WorkDocument,
            HistoryFact,
            HistoryDocument,
            HistoryReference,
        )
    )


def link(w, d, purpose="basis", meaning="assignment", *, actor=alice, attempt=None):
    return assignments.use_original(
        actor,
        w,
        d,
        purpose,
        meaning,
        attempt=attempt or token(actor, "OP-10", work_id=w, document_id=d),
    )


def correction(source, ws, targets, *, actor=alice, expected=None, attempt=None):
    scope = {
        "source_fact_id": source,
        "document_id": HistoryDocument.objects.get(fact_id=source).document_id,
        "work_ids": sorted(ws),
    }
    return assignments.correct_assignment(
        actor,
        source,
        ws,
        targets,
        "erroneous assertion",
        expected=expected or assignments.expected_assignment(actor, source, ws),
        attempt=attempt or token(actor, "OP-12", **scope),
    )


def race(label, fn1, fn2, kind):
    entered, release, started = threading.Event(), threading.Event(), threading.Event()
    pids, results, errors = {}, {}, {}
    original = history.append

    def hold(*a, **k):
        result = original(*a, **k)
        if threading.current_thread().name == "s05-first" and a[0] == kind:
            entered.set()
            assert release.wait(12)
        return result

    def run(i, fn):
        close_old_connections()
        try:
            with connection.cursor() as c:
                c.execute("SELECT pg_backend_pid()")
                pids[i] = c.fetchone()[0]
            if i == 2:
                started.set()
            results[i] = fn()
        except (
            ValidationError,
            PermissionDenied,
            Http404,
            RuntimeError,
            AssertionError,
        ) as exc:
            errors[i] = type(exc).__name__ + ":" + str(exc)
        finally:
            connection.close()

    with patch.object(history, "append", hold):
        a = threading.Thread(target=run, args=(1, fn1), name="s05-first")
        b = threading.Thread(target=run, args=(2, fn2), name="s05-second")
        a.start()
        try:
            assert entered.wait(12), errors
            b.start()
            assert started.wait(12)
            deadline = time.monotonic() + 8
            observed = []
            while time.monotonic() < deadline:
                with connection.cursor() as c:
                    c.execute("SELECT pg_blocking_pids(%s)", [pids[2]])
                    observed = c.fetchone()[0]
                if pids[1] in observed:
                    break
                time.sleep(0.025)
            ok(label + " real blocking", pids[1] in observed)
        finally:
            release.set()
            a.join(14)
            if b.ident:
                b.join(14)
        assert not a.is_alive() and not b.is_alive()
    races.append(
        {
            "case": label,
            "pids": pids,
            "blockers": observed,
            "results": results,
            "errors": errors,
        }
    )
    return results, errors


with tempfile.TemporaryDirectory(prefix="veqta-s05-") as directory:
    root = Path(directory)
    resource = storage.LocalStorage(root)
    w = open_work()
    p = params(w)
    r = reg(w, p)
    d = Document.objects.get(pk=pk(r))
    bound = row(w, p)
    stage = root / "stage" / bound.token.hex / bound.stage_key
    final = root / d.relative_path
    ok(
        "T0 immutable canonical locator",
        d.relative_path
        == f"d-{direction.pk}/2026/01/k-{kind.pk}/{bound.token.hex}.pdf",
    )
    ok(
        "T1 T2 actual inode and byte ownership",
        os.path.samefile(stage, final)
        and bytes_at(d) == DATA
        and bound.stage_identity["object"] == [final.stat().st_dev, final.stat().st_ino]
        and final.stat().st_mode & 0o777 == 0o400,
    )
    ok(
        "atomic registration exact fact types",
        list(
            HistoryFact.objects.filter(pk__in=r["fact_ids"])
            .order_by("id")
            .values_list("kind", flat=True)
        )
        == ["FACT-10", "FACT-08"],
    )
    ok(
        "initial relation and causal reference",
        WorkDocument.objects.filter(work_id=w, document=d, purpose="basis").count() == 1
        and HistoryReference.objects.filter(
            fact_id=r["fact_ids"][1],
            target_fact_id=r["fact_ids"][0],
            role="initial_assignment",
        ).count()
        == 1,
    )
    ok(
        "receipt bound to immutable bytes",
        bound.status == "confirmed"
        and bound.result == r
        and d.sha256 == SHA
        and d.size_bytes == len(DATA),
    )
    snap = HistoryFact.objects.get(pk=r["fact_ids"][1]).payload[
        "initial_archive_context"
    ]
    ok(
        "archive independent snapshot exact values",
        snap["number"] == "001"
        and snap["original_name"] == "Sample.PDF"
        and snap["sha256"] == SHA
        and Work.objects.get(pk=w).context_note == "work",
    )
    before = current_counts()
    ok(
        "OP29 confirmed replay no mutation",
        resume(w, p) == r and current_counts() == before,
    )
    reject(
        "different intent same reserved token",
        attempts.AttemptConflict,
        lambda: reg(w, p, content=upload(b"other")),
    )
    reject(
        "unauthorized file operation",
        (Http404, PermissionDenied),
        lambda: reg(w, p, actor=outsider),
    )
    d2 = Document.objects.get(pk=pk(reg(w, params(w))))
    ok(
        "same digest independent physical original",
        d2.pk != d.pk
        and not os.path.samefile(root / d2.relative_path, final)
        and bytes_at(d2) == DATA,
    )
    # Document metadata, authorization, exact changed fields and immutable filename/path.
    e = documents.expected_document(alice, d.pk)
    t = token(alice, "OP-11", document_id=d.pk)
    reject(
        "nonregistrar cannot correct",
        PermissionDenied,
        lambda: documents.expected_document(bob, d.pk),
    )
    reject(
        "immutable bytes excluded",
        ValidationError,
        lambda: documents.correct_document(
            alice, d.pk, {"original_name": "x"}, "bad", expected=e, attempt=t
        ),
    )
    changed = documents.correct_document(
        alice, d.pk, {"number": "002"}, "actual correction", expected=e, attempt=t
    )
    d.refresh_from_db()
    ok(
        "metadata-only exact change",
        HistoryFact.objects.get(pk=changed["fact_ids"][0]).payload["changes"]
        == {"number": {"before": "001", "after": "002"}}
        and bytes_at(d) == DATA
        and d.relative_path == bound.relative_path,
    )
    ok(
        "metadata stale replay",
        documents.correct_document(
            alice, d.pk, {"number": "002"}, "actual correction", expected=e, attempt=t
        )
        == changed,
    )
    reject(
        "stale metadata new token",
        ValidationError,
        lambda: documents.correct_document(
            alice,
            d.pk,
            {"number": "003"},
            "stale",
            expected=e,
            attempt=token(alice, "OP-11", document_id=d.pk),
        ),
        "stale",
    )
    no = documents.correct_document(
        manager,
        d.pk,
        {"number": "002"},
        "same",
        expected=documents.expected_document(manager, d.pk),
        attempt=token(manager, "OP-11", document_id=d.pk),
    )
    ok(
        "metadata no-op receipt only",
        no["kind"] == "unchanged" and no["fact_ids"] == [],
    )
    w2 = open_work()
    a2 = link(w2, d.pk)
    n = link(w2, d.pk)
    ok(
        "assignment no-op receipt only",
        n["kind"] == "unchanged" and n["fact_ids"] == [],
    )
    actual = link(w2, d.pk, meaning="actual_receipt_or_use")
    ok(
        "independent true use retained",
        actual["fact_ids"] != a2["fact_ids"]
        and WorkDocument.objects.filter(work_id=w2, document=d, purpose="basis").count()
        == 1,
    )
    reject(
        "true use cannot be corrected as mistaken assignment",
        ValidationError,
        lambda: correction(
            actual["fact_ids"][0], [w2], [{"fact_id": a2["fact_ids"][0]}]
        ),
        "invalid_assertion",
    )
    correction(a2["fact_ids"][0], [w2], [{"work_id": w2, "purpose": "material"}])
    ok(
        "OP12 same-key true assertion retained",
        set(
            WorkDocument.objects.filter(work_id=w2, document=d).values_list(
                "purpose", flat=True
            )
        )
        == {"basis", "material"},
    )
    # Separate original reassignment to another Work, exact removed key.
    w3 = open_work()
    a3 = reg(w3, params(w3))
    d3 = pk(a3)
    c3 = correction(a3["fact_ids"][0], [w2, w3], [{"work_id": w2, "purpose": "basis"}])
    ok(
        "OP12 exact projection recomputation",
        not WorkDocument.objects.filter(work_id=w3, document_id=d3).exists()
        and WorkDocument.objects.filter(
            work_id=w2, document_id=d3, purpose="basis"
        ).exists(),
    )
    ok(
        "OP12 preserves corrected source and replacement ref",
        HistoryFact.objects.filter(pk=a3["fact_ids"][0], kind="FACT-10").exists()
        and HistoryReference.objects.filter(
            fact_id=c3["fact_ids"][-1],
            role="corrected_assignment",
            target_fact_id=a3["fact_ids"][0],
        ).exists(),
    )
    reject(
        "same erroneous source cannot be corrected twice",
        ValidationError,
        lambda: correction(
            a3["fact_ids"][0], [w2, w3], [{"fact_id": c3["fact_ids"][0]}]
        ),
        "invalid_assertion",
    )
    # Edition and immutable predecessor.
    edition = documents.register_edition(
        alice,
        w,
        upload(b"new edition"),
        CTX,
        "result",
        d.pk,
        "revision",
        resource=resource,
        **params(w, "OP-13"),
    )
    ed = Document.objects.get(pk=pk(edition))
    ok(
        "OP13 distinct new and predecessor unchanged",
        bytes_at(ed) == b"new edition"
        and bytes_at(d) == DATA
        and ed.pk != d.pk
        and HistoryDocument.objects.filter(
            fact_id=edition["fact_ids"][-1], document=d, slot="previous_edition"
        ).exists(),
    )
    # Original-dependent routes.
    reject(
        "foreign original cannot be used",
        ValidationError,
        lambda: ob.register_request(
            alice,
            w3,
            "q",
            "r",
            DAY,
            DUE,
            [d.pk],
            attempt=token(alice, "OP-14", work_id=w3),
        ),
        "invalid_original",
    )
    rr = ob.register_request(
        alice, w, "q", "r", DAY, DUE, [d.pk], attempt=token(alice, "OP-14", work_id=w)
    )
    rid = pk(rr)
    ct = ob.record_contact(
        alice,
        rid,
        DAY,
        "contact",
        [d.pk],
        attempt=token(alice, "OP-15", work_id=w, request_id=rid),
    )
    ev = ob.expected_request(alice, rid, "OP-16", original_ids=[ed.pk])
    resp = ob.record_response(
        alice,
        rid,
        DAY,
        None,
        [ed.pk],
        assessment="sufficient",
        expected=ev,
        attempt=token(alice, "OP-16", work_id=w, request_id=rid),
    )
    ok(
        "OP14/15/16 snapshots and actual fulfillment",
        Request.objects.get(pk=rid).state == "fulfilled"
        and all(
            HistoryDocument.objects.filter(
                fact_id=x["fact_ids"][0], slot="contact_original"
            ).count()
            == 1
            for x in (rr, ct, resp)
        ),
    )
    exp = work.expected_work(alice, w, "OP-06", original_ids=[ed.pk])
    close_token = token(alice, "OP-06", work_id=w)
    completed = work.complete_work(
        alice, w, DAY, None, [ed.pk], expected=exp, attempt=close_token
    )
    ok(
        "explicit OP01 to OP09/10 to OP06 path",
        Work.objects.get(pk=w).state == "completed"
        and HistoryDocument.objects.filter(
            fact_id=completed["fact_ids"][0], document=ed, slot="completion_original"
        ).exists(),
    )
    ok(
        "OP06 replay even closed",
        work.complete_work(
            alice, w, DAY, None, [ed.pk], expected=exp, attempt=close_token
        )
        == completed,
    )
    reject(
        "OP02 no hidden partial commitment",
        ValidationError,
        lambda: work.register_completed_work(
            alice,
            {"direction": direction.pk, "operation": operation.pk},
            DAY,
            "done",
            [ed.pk],
            attempt=token(alice, "OP-02"),
        ),
        "open_registration_required",
    )
    # Faults at each boundary with real database and local storage.
    for name in ("seal", "publish"):
        wx = open_work()
        px = params(wx)
        b = current_counts()
        with patch.object(
            resource, name, side_effect=storage.StorageUnknown("injected " + name)
        ):
            reject(
                "failure " + name,
                storage.StorageUnknown,
                lambda wx=wx, px=px: reg(wx, px),
            )
        rec = row(wx, px)
        ok(
            name + " durable pending and zero visible effect",
            rec.status == "pending" and current_counts() == b,
        )
        recovered = resume(wx, px, content=upload() if name == "seal" else None)
        ok(
            name + " OP29 recovered exact original",
            row(wx, px).status == "confirmed"
            and bytes_at(Document.objects.get(pk=pk(recovered))) == DATA,
        )
    wx = open_work()
    px = params(wx)
    b = current_counts()
    with patch.object(
        attempts, "confirm", side_effect=RuntimeError("T2 failure after history")
    ):
        reject(
            "T2 failure after actual subject/history writes",
            RuntimeError,
            lambda: reg(wx, px),
        )
    rec = row(wx, px)
    ok(
        "T2 rollback retains only reserved sealed bytes",
        current_counts() == b
        and rec.status == "pending"
        and (root / rec.relative_path).read_bytes() == DATA,
    )
    recovered = resume(wx, px)
    ok(
        "T2 same-token recovery",
        row(wx, px).status == "confirmed"
        and bytes_at(Document.objects.get(pk=pk(recovered))) == DATA,
    )
    # Lost response after committed T2.
    wx = open_work()
    px = params(wx)
    orig = documents._finalize

    def lost(*a, **k):
        orig(*a, **k)
        raise storage.StorageUnknown("lost response")

    with patch.object(documents, "_finalize", lost):
        reject(
            "committed success with lost response",
            storage.StorageUnknown,
            lambda: reg(wx, px),
        )
    before = current_counts()
    ok(
        "lost reply exact durable receipt",
        resume(wx, px) == row(wx, px).result and current_counts() == before,
    )
    # Foreign target with identical content, never adopt or delete.
    wx = open_work()
    px = params(wx)
    with patch.object(
        resource, "publish", side_effect=storage.StorageUnknown("before link")
    ):
        reject(
            "publication paused after T1", storage.StorageUnknown, lambda: reg(wx, px)
        )
    rec = row(wx, px)
    foreign = root / rec.relative_path
    foreign.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    foreign.write_bytes(DATA)
    foreign.chmod(0o400)
    inode = foreign.stat().st_ino
    before = current_counts()
    reject(
        "same SHA foreign object fails ownership",
        storage.StorageUnknown,
        lambda: resume(wx, px),
    )
    ok(
        "foreign object retained unchanged",
        foreign.stat().st_ino == inode
        and foreign.read_bytes() == DATA
        and current_counts() == before
        and row(wx, px).status == "pending",
    )
    # Stale lifecycle after sealed stage; no relink or confirmation.
    wx = open_work()
    px = params(wx)
    with patch.object(
        resource, "publish", side_effect=storage.StorageUnknown("before link")
    ):
        reject(
            "sealed pending before cancellation",
            storage.StorageUnknown,
            lambda: reg(wx, px),
        )
    work.cancel_work(
        alice,
        wx,
        "no_longer_needed",
        "cancel",
        expected=work.expected_work(alice, wx, "OP-07"),
        attempt=token(alice, "OP-07", work_id=wx),
    )
    reject(
        "stale cancellation before publication",
        ValidationError,
        lambda: resume(wx, px),
        "stale",
    )
    ok(
        "stale pending retained without final",
        row(wx, px).status == "pending"
        and not (root / row(wx, px).relative_path).exists(),
    )
    # Same-token real session race at T2.
    wx = open_work()
    px = params(wx)
    res, err = race(
        "same token OP09/09", lambda: reg(wx, px), lambda: reg(wx, px), "FACT-08"
    )
    ok(
        "concurrent same token one document and receipt",
        not err
        and res[1] == res[2]
        and Document.objects.filter(relative_path=row(wx, px).relative_path).count()
        == 1,
    )
    # Correction vs completion (correction first; stale selected key).
    wx = open_work()
    wy = open_work()
    original = reg(wx, params(wx))
    dx = pk(original)
    expected = work.expected_work(alice, wx, "OP-06", original_ids=[dx])
    source = original["fact_ids"][0]
    ce = assignments.expected_assignment(alice, source, [wx, wy])
    res, err = race(
        "OP12 before OP06",
        lambda: correction(
            source, [wx, wy], [{"work_id": wy, "purpose": "basis"}], expected=ce
        ),
        lambda: work.complete_work(
            alice,
            wx,
            DAY,
            None,
            [dx],
            expected=expected,
            attempt=token(alice, "OP-06", work_id=wx),
        ),
        "FACT-11",
    )
    ok(
        "correction first prevents use of foreign original",
        set(res) == {1}
        and "invalid_original" in err[2]
        and Work.objects.get(pk=wx).state == "open",
    )
    # Reverse order: completed snapshot remains immutable despite later correction.
    wx = open_work()
    wy = open_work()
    original = reg(wx, params(wx))
    dx = pk(original)
    expected = work.expected_work(alice, wx, "OP-06", original_ids=[dx])
    source = original["fact_ids"][0]
    ce = assignments.expected_assignment(alice, source, [wx, wy])
    res, err = race(
        "OP06 before OP12",
        lambda: work.complete_work(
            alice,
            wx,
            DAY,
            None,
            [dx],
            expected=expected,
            attempt=token(alice, "OP-06", work_id=wx),
        ),
        lambda: correction(
            source, [wx, wy], [{"work_id": wy, "purpose": "basis"}], expected=ce
        ),
        "FACT-04",
    )
    ok(
        "closure first preserves snapshot and rejects stale correction",
        set(res) == {1}
        and "stale" in err[2]
        and HistoryDocument.objects.filter(
            fact_id=res[1]["fact_ids"][0], document_id=dx
        ).exists(),
    )

    # Real connection termination after T2 receipt UPDATE, before transaction COMMIT.
    wx = open_work()
    px = params(wx)
    before = current_counts()
    original_confirm = attempts.confirm

    def kill_before_commit(*args, **kwargs):
        original_confirm(*args, **kwargs)
        with connection.cursor() as c:
            c.execute("SELECT pg_backend_pid()")
            pid = c.fetchone()[0]
        other = connection.copy()
        try:
            with other.cursor() as c:
                c.execute("SELECT pg_terminate_backend(%s)", [pid])
                assert c.fetchone()[0]
        finally:
            other.close()

    with patch.object(attempts, "confirm", kill_before_commit):
        reject(
            "real PostgreSQL backend killed before commit",
            OperationalError,
            lambda: reg(wx, px),
        )
    connection.close()
    ok(
        "actual lost connection rolled back T2",
        current_counts() == before and row(wx, px).status == "pending",
    )
    ok("actual rollback recovered from owned stage", pk(resume(wx, px)) > 0)
    # T0/T1 commit acknowledged by DB but caller sees no response.
    for phase in ("_reserve", "_bind"):
        wx = open_work()
        px = params(wx)
        before = current_counts()
        original_phase = getattr(documents, phase)

        def lost_phase(*args, _orig=original_phase, **kwargs):
            _orig(*args, **kwargs)
            raise storage.StorageUnknown("lost phase reply")

        with patch.object(documents, phase, lost_phase):
            reject(
                phase + " committed then response lost",
                storage.StorageUnknown,
                lambda wx=wx, px=px: reg(wx, px),
            )
        rec = row(wx, px)
        ok(
            phase + " no publication on unknown commit",
            not (root / rec.relative_path).exists()
            and current_counts() == before
            and (rec.stage_key is None) == (phase == "_reserve"),
        )
        ok(
            phase + " original-token recovery",
            pk(resume(wx, px, content=upload() if phase == "_reserve" else None)) > 0,
        )
    # Link returned an error *after actual link*; positive same-object proof permits T2.
    wx = open_work()
    px = params(wx)
    original_link = os.link

    def lost_link(*args, **kwargs):
        original_link(*args, **kwargs)
        raise OSError("injected post-link EIO")

    with patch.object(storage.os, "link", lost_link):
        got = reg(wx, px)
    ok(
        "link error after actual link recovered by identity",
        bytes_at(Document.objects.get(pk=pk(got))) == DATA,
    )
    # Stage bytes cannot be reconstructed at its bound key.
    wx = open_work()
    px = params(wx)
    with patch.object(resource, "publish", side_effect=storage.StorageUnknown("pause")):
        reject(
            "bound stage before missing test",
            storage.StorageUnknown,
            lambda: reg(wx, px),
        )
    rec = row(wx, px)
    original_stage = root / "stage" / rec.token.hex / rec.stage_key
    original_stage.rename(original_stage.with_name("quarantine-" + rec.stage_key))
    reject(
        "missing bound stage never recreated",
        storage.StorageUnknown,
        lambda: resume(wx, px, content=upload()),
    )
    ok(
        "missing stage retained binding and no final",
        row(wx, px).stage_key == rec.stage_key
        and not (root / rec.relative_path).exists(),
    )
    # No symlink follow, no foreign-target deletion.
    wx = open_work()
    px = params(wx)
    with patch.object(resource, "publish", side_effect=storage.StorageUnknown("pause")):
        reject(
            "bound stage before symlink test",
            storage.StorageUnknown,
            lambda: reg(wx, px),
        )
    rec = row(wx, px)
    target = root / rec.relative_path
    target.symlink_to(final)
    reject(
        "symlink final never accepted", storage.StorageUnknown, lambda: resume(wx, px)
    )
    ok(
        "symlink untouched and original unchanged",
        target.is_symlink()
        and final.read_bytes() == DATA
        and row(wx, px).status == "pending",
    )
    # Stale/denied after physical publication, before T2: no DB success.
    wx = open_work()
    px = params(wx)
    original_publish = resource.publish

    def cancelled_after_link(*a, **k):
        proof = original_publish(*a, **k)
        work.cancel_work(
            alice,
            wx,
            "no_longer_needed",
            "cancel after link",
            expected=work.expected_work(alice, wx, "OP-07"),
            attempt=token(alice, "OP-07", work_id=wx),
        )
        return proof

    with patch.object(resource, "publish", cancelled_after_link):
        reject(
            "cancel between link and T2", ValidationError, lambda: reg(wx, px), "stale"
        )
    rec = row(wx, px)
    ok(
        "stale after link retains unregistered final",
        rec.status == "pending"
        and (root / rec.relative_path).read_bytes() == DATA
        and not Document.objects.filter(relative_path=rec.relative_path).exists(),
    )
    wx = open_work()
    px = params(wx)

    def revoked_after_link(*a, **k):
        proof = original_publish(*a, **k)
        alice.user_permissions.remove(
            Permission.objects.get(
                content_type__app_label="activity",
                content_type__model="work",
                codename="participate_activity",
            )
        )
        return proof

    with patch.object(resource, "publish", revoked_after_link):
        reject(
            "permission revoked after link before T2",
            PermissionDenied,
            lambda: reg(wx, px),
        )
    rec = row(wx, px)
    ok(
        "denied post-link no Document",
        rec.status == "pending"
        and not Document.objects.filter(relative_path=rec.relative_path).exists(),
    )
    alice.user_permissions.add(
        Permission.objects.get(
            content_type__app_label="activity",
            content_type__model="work",
            codename="participate_activity",
        )
    )
    ok("re-authorized same intent may recover", pk(resume(wx, px)) > 0)
    # OP11 vs OP06 both real serialization orders. The snapshot is independent of later corrections.
    for metadata_first in (True, False):
        wx = open_work()
        dx = pk(reg(wx, params(wx)))
        ee = documents.expected_document(alice, dx)
        cc = work.expected_work(alice, wx, "OP-06", original_ids=[dx])
        dt = token(alice, "OP-11", document_id=dx)
        wt = token(alice, "OP-06", work_id=wx)

        def metadata(dx=dx, ee=ee, dt=dt):
            return documents.correct_document(
                alice, dx, {"number": "009"}, "correct", expected=ee, attempt=dt
            )

        def complete(wx=wx, dx=dx, cc=cc, wt=wt):
            return work.complete_work(
                alice, wx, DAY, None, [dx], expected=cc, attempt=wt
            )

        res, err = race(
            "OP11 before OP06" if metadata_first else "OP06 before OP11",
            metadata if metadata_first else complete,
            complete if metadata_first else metadata,
            "FACT-09" if metadata_first else "FACT-04",
        )
        ok(
            "metadata and closure both succeeded " + str(metadata_first),
            not err and len(res) == 2,
        )
        historical = HistoryDocument.objects.get(
            fact_id=res[2 if metadata_first else 1]["fact_ids"][0]
        ).snapshot
        ok(
            "snapshot serial order " + str(metadata_first),
            historical["number"] == ("009" if metadata_first else "001")
            and Document.objects.get(pk=dx).number == "009",
        )
    # Assignment ABA: old exact assertion IDs not revived by same current key.
    wx = open_work()
    wy = open_work()
    original = reg(wx, params(wx))
    dx = pk(original)
    expected = work.expected_work(alice, wx, "OP-06", original_ids=[dx])
    correction(original["fact_ids"][0], [wx, wy], [{"work_id": wy, "purpose": "basis"}])
    link(wx, dx)
    reject(
        "OP06 relation ABA even same current key",
        ValidationError,
        lambda: work.complete_work(
            alice,
            wx,
            DAY,
            None,
            [dx],
            expected=expected,
            attempt=token(alice, "OP-06", work_id=wx),
        ),
        "stale",
    )

    # Two distinct ingress contenders must seal independently before either binds T1.
    wx = open_work()
    px = params(wx)
    barrier = threading.Barrier(2)
    original_seal = resource.seal
    results, errors, pids = {}, {}, {}

    def simultaneous_seal(*args, **kwargs):
        sealed = original_seal(*args, **kwargs)
        barrier.wait(12)
        return sealed

    def contender(index):
        close_old_connections()
        try:
            with connection.cursor() as c:
                c.execute("SELECT pg_backend_pid()")
                pids[index] = c.fetchone()[0]
            results[index] = reg(wx, px)
        except (
            RuntimeError,
            ValidationError,
            OperationalError,
            threading.BrokenBarrierError,
        ) as exc:
            errors[index] = str(exc)
        finally:
            connection.close()

    with patch.object(resource, "seal", simultaneous_seal):
        threads = [threading.Thread(target=contender, args=(i,)) for i in (1, 2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(16)
        assert not any(t.is_alive() for t in threads)
    rec = row(wx, px)
    scratch = list((root / "stage" / rec.token.hex).iterdir())
    ok(
        "two independently sealed contenders one bound stage and one receipt",
        not errors
        and len(set(pids.values())) == 2
        and results[1] == results[2]
        and len(scratch) == 2
        and os.path.samefile(
            root / rec.relative_path, root / "stage" / rec.token.hex / rec.stage_key
        ),
    )
    races.append(
        {
            "case": "two contenders before T1",
            "pids": pids,
            "results": results,
            "errors": errors,
            "scratch_count": len(scratch),
            "barrier": True,
        }
    )
    # Verify all confirmed document bytes and exact current relation projection, independently in SQL.
    with connection.cursor() as c:
        c.execute(
            """SELECT wd.work_id,wd.document_id,wd.purpose FROM work_document wd
            JOIN document d ON d.id=wd.document_id WHERE d.relative_path LIKE %s
            EXCEPT SELECT f.work_id,hd.document_id,substring(hd.slot from 12)
            FROM history_fact f JOIN history_document hd ON hd.fact_id=f.id
            WHERE f.kind='FACT-10' AND NOT EXISTS (SELECT 1 FROM history_reference hr
              WHERE hr.target_fact_id=f.id AND hr.role='corrected_assignment')""",
            [f"d-{direction.pk}/%"],
        )
        ok("SQL projection has no unsupported current key", not c.fetchall())
        c.execute(
            """SELECT f.work_id,hd.document_id,substring(hd.slot from 12)
            FROM history_fact f JOIN history_document hd ON hd.fact_id=f.id JOIN document d ON d.id=hd.document_id
            WHERE d.relative_path LIKE %s AND f.kind='FACT-10' AND NOT EXISTS (SELECT 1 FROM history_reference hr
              WHERE hr.target_fact_id=f.id AND hr.role='corrected_assignment')
            EXCEPT SELECT work_id,document_id,purpose FROM work_document""",
            [f"d-{direction.pk}/%"],
        )
        ok("SQL projection has no missing valid key", not c.fetchall())
    registered = list(
        Document.objects.filter(relative_path__startswith=f"d-{direction.pk}/")
    )
    ok(
        "all visible originals hash and size exact",
        all(
            hashlib.sha256(bytes_at(x)).hexdigest() == x.sha256
            and len(bytes_at(x)) == x.size_bytes
            for x in registered
        ),
    )
    ok(
        "all visible originals have work and initial fact",
        all(
            WorkDocument.objects.filter(document=x).exists()
            and HistoryFact.objects.filter(document=x, kind="FACT-08").count() == 1
            for x in registered
        ),
    )

print(
    json.dumps(
        {
            "checks": checks,
            "count": len(checks),
            "races": races,
            "race_count": len(races),
            "faults": failures,
            "visible_original_count": len(registered),
        },
        indent=2,
    )
)
