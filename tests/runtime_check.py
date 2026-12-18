"""Actual non-superuser runtime checks against a disposable migrated database."""

import gzip
import json
from pathlib import Path

import django
from django.conf import settings
from django.db import DatabaseError, connection, transaction
from django.test import Client

django.setup()
from django.contrib.auth import get_user_model

assert settings.VEQTA_MIGRATION is False
user = get_user_model().objects.create_superuser(
    "runtime-owner", password="synthetic-runtime-password"
)
client = Client(enforce_csrf_checks=True)
assert client.login(username=user.username, password="synthetic-runtime-password")
assert client.get("/admin/").status_code == 200
assert client.get(f"/admin/accounts/user/{user.pk}/change/").status_code == 200
assert client.post("/admin/accounts/user/add/", {}).status_code == 403
assert client.get("/admin/accounts/user/add/").status_code == 200
token = client.cookies[settings.CSRF_COOKIE_NAME].value
response = client.post(
    "/admin/accounts/user/add/",
    {
        "username": "runtime-added",
        "usable_password": "true",
        "password1": "synthetic-added-password",
        "password2": "synthetic-added-password",
        "csrfmiddlewaretoken": token,
        "_save": "1",
    },
)
assert response.status_code == 302, response.context
added = get_user_model().objects.get(username="runtime-added")
assert added.check_password("synthetic-added-password")
assert client.get(f"/admin/accounts/user/{added.pk}/delete/").status_code == 403
client.logout()

with connection.cursor() as cursor:
    cursor.execute(
        "SELECT current_user, rolsuper, rolcreatedb, rolcreaterole, rolbypassrls "
        "FROM pg_roles WHERE rolname=current_user"
    )
    role = cursor.fetchone()
    assert role == ("veqta_clean_runtime", False, False, False, False)
    cursor.execute(
        "SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename"
    )
    tables = [row[0] for row in cursor.fetchall()]
    expected = [
        "accounts_user",
        "accounts_user_groups",
        "accounts_user_user_permissions",
        "auth_group",
        "auth_group_permissions",
        "auth_permission",
        "django_admin_log",
        "django_content_type",
        "django_migrations",
        "django_session",
    ]
    physical = json.loads(
        gzip.decompress(
            Path("docs/VEQTA-N08-V01-V05-Final-Blueprint.json.gz").read_bytes()
        )
    )["effective_N08"]["physical"]
    assert tables == sorted(expected + list(physical)), tables

for statement in (
    "CREATE TABLE public.forbidden_probe(id int)",
    "ALTER TABLE accounts_user ADD COLUMN forbidden_probe int",
    "DELETE FROM accounts_user WHERE username='runtime-owner'",
    "DELETE FROM django_migrations WHERE false",
    "UPDATE auth_permission SET name='forbidden' WHERE false",
    "SELECT nextval('django_migrations_id_seq')",
):
    try:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(statement)
    except DatabaseError as exc:
        assert exc.__cause__.sqlstate == "42501", str(exc)
        print("DENIED 42501:", statement)
    else:
        raise AssertionError(f"Unexpectedly permitted: {statement}")
assert get_user_model().objects.filter(pk=user.pk).exists()

# Each invalid setting must fail closed in a new interpreter (performed in shell).
print("runtime role and tables:", role, tables)
print("runtime native login/CSRF/negative ACL PASS")
