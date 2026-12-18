"""Isolated CI or explicitly admitted synthetic local DEV; never existing DEV/PROD."""

import os
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent


def required(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise ImproperlyConfigured(f"Missing setting: {name}")
    return value


VEQTA_ENV = required("VEQTA_ENV")
if VEQTA_ENV not in {"clean-ci", "dev-n09-local"}:
    raise ImproperlyConfigured(
        "Only isolated CI and synthetic N09 local DEV are admitted."
    )
LOCAL_DEV = VEQTA_ENV == "dev-n09-local"

SECRET_KEY = required("DJANGO_SECRET_KEY")
if len(SECRET_KEY) < 50 or SECRET_KEY.startswith("django-insecure-"):
    raise ImproperlyConfigured(
        "A random DJANGO_SECRET_KEY of at least 50 characters is required."
    )

DEBUG = False
ALLOWED_HOSTS = ["localhost", "127.0.0.1", "testserver"]
if LOCAL_DEV:
    ALLOWED_HOSTS = ["localhost", "127.0.0.1"]

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.postgres",
    "accounts.apps.AccountsConfig",
    "activity.apps.ActivityConfig",
]
AUTH_USER_MODEL = "accounts.User"
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
ROOT_URLCONF = "config.urls"
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]
WSGI_APPLICATION = "config.wsgi.application"
AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"
    },
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
LANGUAGE_CODE = "ru"
TIME_ZONE = "Europe/Moscow"
USE_I18N = True
USE_TZ = True
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
LOGIN_URL = "activity:login"
LOGIN_REDIRECT_URL = "activity:home"
LOGOUT_REDIRECT_URL = "activity:login"
SESSION_COOKIE_NAME = (
    "veqta_n09_local_session" if LOCAL_DEV else "veqta_clean_ci_session"
)
CSRF_COOKIE_NAME = "veqta_n09_local_csrf" if LOCAL_DEV else "veqta_clean_ci_csrf"
# HTTP only inside an SSH tunnel to loopback. A network-facing TLS profile is not admitted.
if LOCAL_DEV:
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    CSRF_COOKIE_SAMESITE = "Lax"
X_FRAME_OPTIONS = "DENY"


def database_settings(*, migration=False):
    prefix = "veqta_n09" if LOCAL_DEV else "veqta_clean"
    role = prefix + ("_migrator" if migration else "_runtime")
    name = "veqta_dev_n09" if LOCAL_DEV else "veqta_clean_ci"
    port = required("DB_PORT")
    if (
        required("DB_NAME") != name
        or required("DB_USER") != role
        or required("DB_HOST") != "127.0.0.1"
        or (LOCAL_DEV and port != "55439")
    ):
        raise ImproperlyConfigured(
            "Isolated database, matching role, and admitted endpoint required."
        )
    return {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": name,
        "USER": role,
        "PASSWORD": required("DB_PASSWORD"),
        "HOST": "127.0.0.1",
        "PORT": port,
        "OPTIONS": {"sslmode": "disable"},
        "CONN_MAX_AGE": 0,
    }
