"""Independent D01 oracles: real DB, local bytes, exact snapshot and receipt."""

import errno
import hashlib
import io
import json
import os
import socket
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

import django
from django.core.exceptions import ValidationError
from django.db import OperationalError, close_old_connections, connection, transaction

django.setup()

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission

from activity import attempts, catalog, documents, history, storage, work
from activity.models import (
    CommandAttempt,
    Direction,
    Document,
    DocumentKind,
    HistoryDocument,
    HistoryFact,
    HistoryReference,
    OperationKind,
    Work,
    WorkDocument,
)

checks = []
races = []
actor = get_user_model().objects.create_user(
    username="s08c-actor", password="synthetic"
)
actor.user_permissions.add(
    *Permission.objects.filter(
        content_type__app_label="activity",
        content_type__model="work",
        codename__in=(
            "view_work",
            "participate_activity",
            "manage_activity",
            "manage_catalog",
        ),
    )
)
direction = Direction.objects.create(
    label="S08C direction", code="S08C_D", is_active=True
)
kind = DocumentKind.objects.create(label="S08C kind", code="S08C_K", is_active=True)
operation = OperationKind.objects.create(
    label="S08C operation", code="S08C_O", is_active=True
)
ctx = {"direction": direction.pk, "document_kind": kind.pk}
data = b"historical-original S08C\0" * 2000


def ok(label, condition):
    assert condition, label
    checks.append(label)


def reject(label, fn, code):
    try:
        fn()
    except ValidationError as exc:
        ok(label, exc.code == code)
    else:
        raise AssertionError(label)


def token(op, scope):
    return attempts.issue_attempt(actor.pk, op, scope)


def params(w, op):
    return {
        "attempt": token(op, {"work_id": w}),
        "expected": documents.expected_registration(actor, w, op),
    }


def row(w, op, p):
    return CommandAttempt.objects.get(
        pk=attempts.decode_attempt(p["attempt"], actor.pk, op, {"work_id": w})
    )


def pk(r):
    return r["subject"]["id"]


def new_work():
    return pk(
        work.register_work(
            actor,
            {
                "direction": direction.pk,
                "operation": operation.pk,
                "context_note": "S08C historical test",
            },
            attempt=token("OP-01", {"kind": "creation"}),
        )
    )


def upload(stream=True):
    return documents.Upload(
        "S08C.txt",
        len(data),
        hashlib.sha256(data).hexdigest(),
        io.BytesIO(data) if stream else None,
    )


def invoke(w, op, p, purpose, previous=None, resume=False):
    if resume:
        return documents.reconcile_registration(
            actor,
            op,
            w,
            upload(False),
            ctx,
            purpose,
            previous_document_id=previous,
            attempt=p["attempt"],
            expected=p["expected"],
            resource=resource,
        )
    if op == "OP-09":
        return documents.register_original(
            actor, w, upload(), ctx, purpose, resource=resource, **p
        )
    return documents.register_edition(
        actor,
        w,
        upload(),
        ctx,
        purpose,
        previous_document_id=previous,
        resource=resource,
        **p,
    )


def snapshot(w):
    return (
        Work.objects.filter(pk=w).values().get(),
        list(
            HistoryFact.objects.filter(
                work_id=w, kind__in=("FACT-04", "FACT-05", "FACT-06")
            )
            .order_by("id")
            .values()
        ),
        list(
            HistoryDocument.objects.filter(fact__work_id=w, fact__kind="FACT-04")
            .order_by("id")
            .values()
        ),
    )


def counts():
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


def close(w, state, original):
    op = "OP-06" if state == "completed" else "OP-07"
    p = {
        "attempt": token(op, {"work_id": w}),
        "expected": work.expected_work(
            actor, w, op, original_ids=[original] if op == "OP-06" else []
        ),
    }
    if op == "OP-06":
        work.complete_work(actor, w, "2026-01-01", "prior result", [original], **p)
    else:
        work.cancel_work(actor, w, "no_longer_needed", "cancelled", **p)


def prove(w, op, previous, p, r, prior, meaning):
    d = Document.objects.get(pk=pk(r))
    facts = list(HistoryFact.objects.filter(pk__in=r["fact_ids"]).order_by("id"))
    expected = ["FACT-10", "FACT-08"] + (["FACT-12"] if previous else [])
    ok(f"{op} exact ordered facts", [f.kind for f in facts] == expected)
    ok(
        f"{op} exact historical meaning",
        facts[0].payload
        == {"meaning_and_occurred": {"meaning": meaning, "occurred": None}},
    )
    ok(
        f"{op} current key and independent identity",
        d.pk != previous
        and WorkDocument.objects.filter(
            work_id=w, document=d, purpose="material"
        ).count()
        == 1,
    )
    ok(
        f"{op} first reference",
        HistoryReference.objects.filter(
            fact=facts[1], role="initial_assignment", target_fact=facts[0]
        ).exists(),
    )
    if previous:
        ok(
            "edition preserves predecessor",
            HistoryDocument.objects.filter(
                fact=facts[2], document_id=previous, slot="previous_edition"
            ).exists(),
        )
    ok(
        f"{op} confirmed receipt and exact bytes",
        row(w, op, p).result == r
        and row(w, op, p).status == "confirmed"
        and (root / d.relative_path).read_bytes() == data,
    )
    ok(f"{op} prior work and result immutable", snapshot(w) == prior)
    before = counts()
    ok(
        f"{op} replay exact, no duplicate",
        invoke(w, op, p, "material", previous, resume=True) == r and counts() == before,
    )


def test_closed(state):
    w = new_work()
    original = pk(invoke(w, "OP-09", params(w, "OP-09"), "basis"))
    old = Document.objects.get(pk=original)
    before_bytes = (root / old.relative_path).read_bytes()
    close(w, state, original)
    prior = snapshot(w)
    for op in ("OP-09", "OP-13"):
        previous = original if op == "OP-13" else None
        for forbidden in ("basis", "result"):
            p = params(w, op)
            before = counts()
            reject(
                f"{state} {op} rejects {forbidden}",
                lambda op=op, p=p, forbidden=forbidden, previous=previous: invoke(
                    w, op, p, forbidden, previous
                ),
                "state_conflict",
            )
            ok(
                "no durable reservation or DB write",
                counts() == before
                and not CommandAttempt.objects.filter(
                    pk=attempts.decode_attempt(
                        p["attempt"], actor.pk, op, {"work_id": w}
                    )
                ).exists(),
            )
        p = params(w, op)
        r = invoke(w, op, p, "material", previous)
        prove(w, op, previous, p, r, prior, "actual_receipt_or_use")
        ok(
            "old original bytes unchanged",
            (root / old.relative_path).read_bytes() == before_bytes,
        )
    # Reopen and reclose yields same state but different lifecycle anchor.
    p = params(w, "OP-09")
    work.reopen_work(
        actor,
        w,
        "reopen",
        expected_closure=work.expected_work(actor, w, "OP-08"),
        attempt=token("OP-08", {"work_id": w}),
    )
    close(w, state, original)
    reject(
        "closed lifecycle ABA stale",
        lambda: invoke(w, "OP-09", p, "material"),
        "stale",
    )
    # Fail after FACT-10/08, at FACT-12: no partial historical evidence.
    prior = snapshot(w)
    p = params(w, "OP-13")
    before = counts()
    append = history.append

    def fail_edition(*args, **kwargs):
        if args[0] == "FACT-12":
            raise OperationalError("injected edition failure")
        return append(*args, **kwargs)

    with patch.object(history, "append", fail_edition):
        try:
            invoke(w, "OP-13", p, "material", original)
        except OperationalError:
            ok(
                "edition rollback all DB facts",
                counts() == before
                and row(w, "OP-13", p).status == "pending"
                and snapshot(w) == prior,
            )
        else:
            raise AssertionError("fault not reached")
    r = invoke(w, "OP-13", p, "material", original, resume=True)
    prove(w, "OP-13", original, p, r, prior, "actual_receipt_or_use")
    # Real COMMIT; simulate loss of acknowledgement outside PostgreSQL.
    p = params(w, "OP-09")
    commit = connection.commit
    hit = []

    def lost_ack():
        commit()
        hit.append(True)
        if len(hit) == 3:
            raise OperationalError("simulated lost COMMIT acknowledgement")

    with patch.object(connection, "commit", lost_ack):
        try:
            invoke(w, "OP-09", p, "material")
        except OperationalError:
            ok("confirmed DB commit with lost ack injected", bool(hit))
        else:
            raise AssertionError("lost ack not reached")
    r = row(w, "OP-09", p).result
    prove(w, "OP-09", None, p, r, prior, "actual_receipt_or_use")


def test_retired_replay():
    w = new_work()
    p = params(w, "OP-09")
    r = invoke(w, "OP-09", p, "material")
    cp = {"catalog_kind": "direction", "catalog_id": direction.pk}
    catalog.change_catalog_value(
        actor,
        "direction",
        direction.pk,
        "deactivate",
        expected=catalog.expected_catalog(actor, "direction", direction.pk),
        attempt=token("OP-24", cp),
    )
    before = counts()
    ok(
        "F33 confirmed historical reply unaffected by retired catalog",
        invoke(w, "OP-09", p, "material", resume=True) == r and counts() == before,
    )
    reject(
        "retired selection cannot create new original",
        lambda: invoke(w, "OP-09", params(w, "OP-09"), "material"),
        "invalid_context",
    )


def test_catalog_race():
    entered, release = threading.Event(), threading.Event()
    pids, results, errors = {}, {}, {}
    append = history.append
    scope = {"catalog_kind": "direction", "catalog_id": None}
    tokens = [token("OP-24", scope), token("OP-24", scope)]

    def held(*args, **kwargs):
        result = append(*args, **kwargs)
        if threading.current_thread().name == "s08c-first" and args[0] == "FACT-23":
            entered.set()
            assert release.wait(10)
        return result

    def worker(i):
        close_old_connections()
        try:
            with connection.cursor() as c:
                c.execute("SELECT pg_backend_pid()")
                pids[i] = c.fetchone()[0]
            results[i] = catalog.change_catalog_value(
                actor,
                "direction",
                None,
                "create",
                "duplicate code",
                code="S08C_UNIQUE",
                attempt=tokens[i],
            )
        except ValidationError as exc:
            errors[i] = exc.code
        finally:
            connection.close()

    with patch.object(history, "append", held):
        a = threading.Thread(target=worker, args=(0,), name="s08c-first")
        b = threading.Thread(target=worker, args=(1,))
        a.start()
        try:
            assert entered.wait(10)
            b.start()
            deadline = time.monotonic() + 8
            observed = []
            while time.monotonic() < deadline:
                if 1 in pids:
                    with connection.cursor() as c:
                        c.execute("SELECT pg_blocking_pids(%s)", [pids[1]])
                        observed = c.fetchone()[0]
                    if pids[0] in observed:
                        break
                time.sleep(0.025)
            ok("PAIR31 unique key actual blocking", pids[0] in observed)
        finally:
            release.set()
            a.join(12)
            if b.ident:
                b.join(12)
    ok(
        "PAIR31 one unique accepted and one conflict",
        set(results) == {0}
        and errors == {1: "invalid_value"}
        and Direction.objects.filter(code="S08C_UNIQUE").count() == 1,
    )
    races.append(
        {
            "case": "PAIR31 unique code",
            "pids": pids,
            "blockers": observed,
            "errors": errors,
            "results": results,
        }
    )


def test_lock_timeout():
    w = new_work()
    p = params(w, "OP-09")
    errors = []
    before = counts()
    # Reserve phase reads W; hold exact receipt path by pausing catalog update.
    ready, release = threading.Event(), threading.Event()

    def holder():
        close_old_connections()
        try:
            with transaction.atomic(), connection.cursor() as c:
                c.execute(
                    "SELECT id FROM direction WHERE id=%s FOR UPDATE",
                    [direction.pk],
                )
                ready.set()
                assert release.wait(10)
        finally:
            connection.close()

    t = threading.Thread(target=holder)
    t.start()
    try:
        assert ready.wait(8)
        with connection.cursor() as c:
            c.execute("SET lock_timeout='150ms'")
        try:
            invoke(w, "OP-09", p, "material")
        except OperationalError as e:
            errors.append(e.__cause__.sqlstate)
        finally:
            with connection.cursor() as c:
                c.execute("RESET lock_timeout")
        ok(
            "F08 actual PostgreSQL lock timeout and rollback",
            errors == ["55P03"]
            and not CommandAttempt.objects.filter(
                pk=attempts.decode_attempt(
                    p["attempt"], actor.pk, "OP-09", {"work_id": w}
                )
            ).exists()
            and counts() == before,
        )
    finally:
        release.set()
        t.join(12)
    r = invoke(w, "OP-09", p, "material")
    ok("F08 exact retry succeeds after known rollback", row(w, "OP-09", p).result == r)


def test_primary_unavailable():
    w = new_work()
    p = params(w, "OP-09")
    r = invoke(w, "OP-09", p, "material")
    before = counts()
    # Occupied but non-listening loopback port: real refused connection,
    # no external service and no fabricated result.
    connection.close()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        with patch.dict(connection.settings_dict, {"PORT": str(port)}):
            try:
                invoke(w, "OP-09", p, "material", resume=True)
            except OperationalError:
                ok("F09 real unreachable primary cannot confirm outcome", True)
            else:
                raise AssertionError("unavailable primary reported result")
            finally:
                connection.close()
    ok(
        "F09 restored primary reconciles exact prior outcome",
        invoke(w, "OP-09", p, "material", resume=True) == r and counts() == before,
    )


def test_late_abandoned():
    w = new_work()
    p = params(w, "OP-09")
    before = counts()
    publish = resource.publish

    def after_terminal(*args, **kwargs):
        # Synthetic terminal state only; no OP30 implementation or cleanup.
        pending = row(w, "OP-09", p)
        CommandAttempt.objects.filter(pk=pending.pk).update(status="abandoned")
        return publish(*args, **kwargs)

    with patch.object(resource, "publish", after_terminal):
        try:
            invoke(w, "OP-09", p, "material")
        except attempts.AttemptConflict:
            pass
        else:
            raise AssertionError("terminal receipt confirmed")
    pending = row(w, "OP-09", p)
    ok(
        "F26 stale late link exists but no DB visibility",
        pending.status == "abandoned"
        and (root / pending.relative_path).read_bytes() == data
        and counts() == before,
    )
    try:
        invoke(w, "OP-09", p, "material", resume=True)
    except attempts.AttemptConflict:
        ok(
            "F26 terminal replay cannot confirm or delete",
            pending.status == "abandoned"
            and (root / pending.relative_path).exists()
            and counts() == before,
        )
    else:
        raise AssertionError("terminal replay confirmed")


def test_stage_faults():
    w = new_work()
    p = params(w, "OP-09")
    original = resource.seal
    before = counts()

    # Actual independent child dies during private write, before seal/bind.
    def interrupted(token, stream, size, sha):
        class Dies(io.BytesIO):
            def read(self, n=-1):
                if self.tell():
                    os._exit(73)
                return super().read(16384)

        fdopen = os.fdopen
        pid = os.fork()
        if pid == 0:
            try:
                with patch.object(
                    os,
                    "fdopen",
                    side_effect=lambda fd, mode: fdopen(fd, mode, buffering=0),
                ):
                    original(token, Dies(data), len(data), sha)
            finally:
                os._exit(74)
        _, status = os.waitpid(pid, 0)
        ok(
            "F14 child process exited during private stage",
            os.waitstatus_to_exitcode(status) == 73,
        )
        raise storage.StorageUnknown("stage worker died")

    # Child performs only local storage, never inherited DB I/O. Parent remains owner.
    with patch.object(resource, "seal", interrupted):
        try:
            invoke(w, "OP-09", p, "material")
        except storage.StorageUnknown:
            pass
        else:
            raise AssertionError("death not injected")
    pending = row(w, "OP-09", p)
    scratch = list((root / "stage" / pending.token.hex).iterdir())
    ok(
        "F14/F36 death leaves unbound scratch, no confirmed rows",
        pending.status == "pending"
        and pending.stage_key is None
        and len(scratch) == 1
        and 0 < scratch[0].stat().st_size < len(data)
        and counts() == before,
    )
    r = invoke(w, "OP-09", p, "material")
    ok(
        "F36 recovery retains unowned scratch",
        scratch[0].exists() and row(w, "OP-09", p).result == r,
    )
    # Inject a real fsync call failure on the sealed regular object, not directory.
    import stat

    w = new_work()
    p = params(w, "OP-09")
    before = counts()
    fsync = os.fsync

    def broken(fd):
        if stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EIO, "injected sealed regular file fsync failure")
        return fsync(fd)

    with patch.object(os, "fsync", broken):
        try:
            invoke(w, "OP-09", p, "material")
        except storage.StorageUnknown:
            pass
        else:
            raise AssertionError("fsync failure not injected")
    pending = row(w, "OP-09", p)
    ok(
        "F16 file fsync failure not bound or published",
        pending.stage_key is None
        and pending.status == "pending"
        and counts() == before
        and not (root / pending.relative_path).exists(),
    )
    r = invoke(w, "OP-09", p, "material")
    ok("F16 retry after new proof", row(w, "OP-09", p).result == r)


with tempfile.TemporaryDirectory(prefix="s08c-") as directory:
    root = Path(directory)
    resource = storage.LocalStorage(root)
    for state in ("completed", "cancelled"):
        test_closed(state)
    w = new_work()
    prior = snapshot(w)
    p = params(w, "OP-09")
    prove(w, "OP-09", None, p, invoke(w, "OP-09", p, "material"), prior, "assignment")
    test_catalog_race()
    test_stage_faults()
    test_lock_timeout()
    test_primary_unavailable()
    test_late_abandoned()
    test_retired_replay()

print(
    json.dumps(
        {
            "checks": checks,
            "races": races,
            "count": len(checks),
            "states": ["open", "completed", "cancelled"],
            "commit_fault": "real local commit followed by synthetic acknowledgement loss, not network proxy",
        },
        indent=2,
    )
)
