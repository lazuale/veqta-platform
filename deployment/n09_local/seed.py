"""One-time synthetic Accounts and catalog bootstrap via canonical OP-24."""

import getpass

import django
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password

PERMISSIONS = (
    "view_work",
    "participate_activity",
    "manage_activity",
    "manage_catalog",
    "correct_archive",
    "read_control",
)
CATALOG = (
    ("direction", "ДЕМО — направление", "DEMO_DIRECTION"),
    ("operation_kind", "ДЕМО — операция", "DEMO_OPERATION"),
    ("document_kind", "ДЕМО — документ", "DEMO_DOCUMENT"),
    ("organization", "ДЕМО — организация", None),
    ("site", "ДЕМО — участок", None),
)


def seed(password):
    from django.contrib.auth.models import Permission

    from activity import access, catalog
    from activity.models import CommandAttempt, Document, HistoryFact, Work

    if settings.VEQTA_ENV != "dev-n09-local" or settings.VEQTA_MIGRATION:
        raise RuntimeError("Only synthetic N09 runtime is admitted")
    user_model = get_user_model()
    if any(
        model.objects.exists()
        for model in (
            user_model,
            Work,
            Document,
            HistoryFact,
            CommandAttempt,
            *access.CATALOG_MODELS.values(),
        )
    ):
        raise RuntimeError("Bootstrap requires a pristine database; no automatic retry")
    permissions = list(
        Permission.objects.filter(
            content_type__app_label="activity",
            content_type__model="work",
            codename__in=PERMISSIONS,
        )
    )
    if {permission.codename for permission in permissions} != set(PERMISSIONS):
        raise RuntimeError("Permission migration incomplete")
    validate_password(password, user_model(username="demo-owner"))
    actor = user_model.objects.create_superuser("demo-owner", password=password)
    actor.user_permissions.add(*permissions)
    for kind, label, code in CATALOG:
        scope = {"catalog_kind": kind, "catalog_id": None}
        result = catalog.change_catalog_value(
            actor,
            kind,
            None,
            "create",
            label,
            code=code,
            attempt=catalog.issue_form_attempt(actor, "OP-24", scope),
        )
        if result["kind"] != "changed":
            raise RuntimeError("Bootstrap incomplete")
    return actor


if __name__ == "__main__":
    django.setup()
    password = getpass.getpass("Synthetic demo-owner password: ")
    if password != getpass.getpass("Repeat password: "):
        raise SystemExit("Passwords differ")
    seed(password)
    print("Synthetic owner and five catalogs created via OP-24.")
