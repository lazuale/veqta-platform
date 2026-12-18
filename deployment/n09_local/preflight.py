"""Fail closed at the operational entry point before accepting HTTP traffic."""

import django
from django.conf import settings
from django.db import connection


def check():
    from activity.documents import local_resource

    if settings.VEQTA_ENV != "dev-n09-local" or settings.VEQTA_MIGRATION:
        raise RuntimeError("Not the admitted runtime")
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT current_database(), current_user, inet_server_port(), "
            "rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls "
            "FROM pg_roles WHERE rolname=current_user"
        )
        if cursor.fetchone() != (
            "veqta_dev_n09",
            "veqta_n09_runtime",
            55439,
            False,
            False,
            False,
            False,
            False,
        ):
            raise RuntimeError("Unexpected database identity")
    local_resource().verify_root()


if __name__ == "__main__":
    django.setup()
    check()
    print("N09 isolated runtime preflight PASS")
