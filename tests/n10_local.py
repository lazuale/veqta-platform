"""Operational acceptance against the installed dedicated cluster and S03 root."""

import hashlib
import io
import os
import secrets
from uuid import uuid4

import django
from django.conf import settings
from django.db import DatabaseError, connection, transaction
from django.test import Client

django.setup()

from activity import access, attempts, documents, storage, work  # noqa: E402
from activity.models import CommandAttempt, HistoryFact  # noqa: E402
from deployment.n09_local.preflight import check  # noqa: E402
from deployment.n09_local.seed import CATALOG, seed  # noqa: E402


def denied(statement):
    try:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(statement)
    except DatabaseError as exc:
        assert exc.__cause__.sqlstate == "42501", str(exc)
    else:
        raise AssertionError(statement)
    print("DENIED 42501:", statement)


def reject_resource(root):
    try:
        storage.LocalStorage(root)
    except (OSError, storage.StorageUnknown):
        return
    raise AssertionError("Unexpected root admission")


def run():
    check()
    password = secrets.token_urlsafe(32)
    actor = seed(password)
    assert HistoryFact.objects.filter(kind="FACT-23").count() == len(CATALOG)
    assert (
        CommandAttempt.objects.filter(operation="OP-24", status="confirmed").count()
        == len(CATALOG)
    )
    for kind, label, _ in CATALOG:
        assert access.CATALOG_MODELS[kind].objects.get().label == label
    client = Client(enforce_csrf_checks=True, HTTP_HOST="localhost")
    assert client.login(username=actor.username, password=password)
    assert client.get("/activity/").status_code == 200
    assert client.get("/activity/", HTTP_HOST="testserver").status_code == 400
    assert client.post("/activity/logout/").status_code == 403
    assert settings.SESSION_COOKIE_NAME == "veqta_n09_local_session"
    try:
        seed(password)
    except RuntimeError:
        pass
    else:
        raise AssertionError("Repeat seed admitted")
    for statement in (
        "CREATE TABLE public.forbidden_probe(id int)",
        "ALTER TABLE work ADD COLUMN forbidden_probe int",
        "DELETE FROM history_fact WHERE false",
        "UPDATE history_fact SET payload='{}' WHERE false",
        "UPDATE document SET sha256='foreign' WHERE false",
        "UPDATE command_attempt SET intent_digest='foreign' WHERE false",
        "DELETE FROM django_migrations WHERE false",
        "SELECT nextval('django_migrations_id_seq')",
        "CREATE ROLE forbidden_probe",
    ):
        denied(statement)
    resource = storage.LocalStorage(storage.DEV_ROOT)
    direction = access.CATALOG_MODELS["direction"].objects.get().pk
    operation = access.CATALOG_MODELS["operation_kind"].objects.get().pk
    kind = access.CATALOG_MODELS["document_kind"].objects.get().pk
    registered = work.register_work(
        actor,
        {"direction": direction, "operation": operation, "context_note": "DEMO"},
        attempt=attempts.issue_attempt(actor.pk, "OP-01", {"kind": "creation"}),
    )
    work_id = registered["subject"]["id"]
    document_bytes = b"synthetic document through OP-09"
    document_sha = hashlib.sha256(document_bytes).hexdigest()
    result = documents.register_original(
        actor,
        work_id,
        documents.Upload(
            "demo.txt", len(document_bytes), document_sha, io.BytesIO(document_bytes)
        ),
        {"direction": direction, "document_kind": kind},
        "basis",
        attempt=attempts.issue_attempt(actor.pk, "OP-09", {"work_id": work_id}),
        expected=documents.expected_registration(actor, work_id),
        resource=resource,
    )
    with documents.read_original(
        actor, result["subject"]["id"], resource=storage.LocalStorage(storage.DEV_ROOT)
    ) as stream:
        assert stream.read() == document_bytes
    reject_resource("/tmp")
    data = b"synthetic-local-original"
    sha = hashlib.sha256(data).hexdigest()
    token = uuid4()
    key, identity = resource.seal(token, io.BytesIO(data), len(data), sha)
    path = f"d-1/2026/k-1/{token.hex}.txt"
    proof = resource.publish(token, key, identity, path, len(data), sha)
    assert resource.publish(token, key, identity, path, len(data), sha) == proof
    with storage.LocalStorage(storage.DEV_ROOT).open_confirmed(
        path, len(data), sha, identity
    ) as stream:
        assert stream.read() == data
    final = storage.DEV_ROOT / path
    foreign = final.with_suffix(".foreign")
    foreign.write_bytes(data)
    foreign.chmod(0o400)
    os.replace(foreign, final)
    try:
        resource.publish(token, key, identity, path, len(data), sha)
    except storage.StorageUnknown:
        pass
    else:
        raise AssertionError("Equal-byte foreign object admitted")
    print("N09 operational seed, permissions, session, S03 and foreign-object PASS")


if __name__ == "__main__":
    run()
