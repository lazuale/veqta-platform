"""C03: isolated local CI only. No DEV or PROD configuration."""

import os
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent


def required(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise ImproperlyConfigured(f"Missing setting: {name}")
    return value


if required("VEQTA_ENV") != "clean-ci":
    raise ImproperlyConfigured("C03 permits only the isolated clean-ci environment.")

SECRET_KEY = required("DJANGO_SECRET_KEY")
if len(SECRET_KEY) < 50 or SECRET_KEY.startswith("django-insecure-"):
    raise ImproperlyConfigured("A random DJANGO_SECRET_KEY of at least 50 characters is required.")

DEBUG = False
ALLOWED_HOSTS = ["localhost", "127.0.0.1", "testserver"]

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "accounts.apps.AccountsConfig",
    "directories.apps.DirectoriesConfig",
    "portal.apps.PortalConfig",
    "work.apps.WorkConfig",
    "documents",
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
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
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
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "work:index"
LOGOUT_REDIRECT_URL = "login"
SESSION_COOKIE_NAME = "veqta_clean_ci_session"
CSRF_COOKIE_NAME = "veqta_clean_ci_csrf"
X_FRAME_OPTIONS = "DENY"
ARCHIVE_ROOT = os.environ.get("VEQTA_ARCHIVE_ROOT")
ARCHIVE_STAGING_ROOT = os.environ.get("VEQTA_ARCHIVE_STAGING_ROOT")
ARCHIVE_MAX_UPLOAD_BYTES = 100 * 1024 * 1024
ARCHIVE_BATCH_MAX_FILES = 20
ARCHIVE_BATCH_MAX_BYTES = 250 * 1024 * 1024
DATA_UPLOAD_MAX_NUMBER_FILES = ARCHIVE_BATCH_MAX_FILES


def database_settings(*, migration=False):
    role = "veqta_clean_migrator" if migration else "veqta_clean_runtime"
    if (
        required("DB_NAME") != "veqta_clean_ci"
        or required("DB_USER") != role
        or required("DB_HOST") != "127.0.0.1"
    ):
        raise ImproperlyConfigured("C03 requires the local disposable database and matching role.")
    return {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": "veqta_clean_ci",
        "USER": role,
        "PASSWORD": required("DB_PASSWORD"),
        "HOST": "127.0.0.1",
        "PORT": required("DB_PORT"),
        "OPTIONS": {"sslmode": "disable"},
        "CONN_MAX_AGE": 0,
    }
