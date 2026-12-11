"""Правила транспорта PostgreSQL для Django и команд эксплуатации."""

import ipaddress


def is_local_database_host(host):
    """Послабление TLS допустимо для одного локального адреса или сокета."""
    value = (host or "").strip()
    if "," in value:
        return False
    if not value or value.startswith("/") or value.casefold() == "localhost":
        return True
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def validate_sslmode(host, value=None):
    """Удалённое подключение требует проверки имени в сертификате."""
    mode = (value or "prefer").strip().casefold()
    if mode not in {"disable", "allow", "prefer", "require", "verify-ca", "verify-full"}:
        raise ValueError("DB_SSLMODE имеет недопустимое значение")
    if not is_local_database_host(host) and mode != "verify-full":
        raise ValueError("Удалённая PostgreSQL требует DB_SSLMODE=verify-full")
    return mode
