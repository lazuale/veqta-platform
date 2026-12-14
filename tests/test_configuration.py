"""Проверки конфигурации без подключения к рабочему PostgreSQL."""

import os
import subprocess
import sys
from unittest.mock import MagicMock, patch

from django.core.exceptions import ImproperlyConfigured
from django.core.management.base import CommandError
from django.test import SimpleTestCase

from config.database import require_runtime_settings, verify_connection


class ConfigurationTests(SimpleTestCase):
    def settings_process(self, module="config.settings", **overrides):
        environment = os.environ | {
            "VEQTA_ENV": "dev",
            "DB_NAME": "veqta_dev",
            "DB_USER": "svc_platform_dev",
            "DB_PASSWORD": "synthetic-password",
            "DB_HOST": "127.0.0.1",
            "DB_PORT": "5432",
            "DB_SSLMODE": "prefer",
            "DJANGO_SECRET_KEY": "synthetic-key-for-configuration-tests-not-a-real-secret-1234",
            "DJANGO_ALLOWED_HOSTS": "localhost",
            "DJANGO_DEBUG": "0",
            "DJANGO_TRUST_PROXY": "0",
            "DJANGO_SECURE_COOKIES": "0",
            "DJANGO_CSRF_TRUSTED_ORIGINS": "",
            **overrides,
        }
        return subprocess.run(
            [sys.executable, "-c", f"import {module}"],
            env=environment,
            check=False,
            capture_output=True,
            timeout=10,
        ).returncode

    def test_runtime_and_migration_are_separated(self):
        self.assertEqual(self.settings_process(), 0)
        self.assertEqual(
            self.settings_process("config.migration", DB_USER="svc_platform_dev_migrator"), 0
        )
        self.assertNotEqual(self.settings_process(DB_NAME="veqta_prod"), 0)
        self.assertNotEqual(self.settings_process(DB_USER="svc_platform_dev_migrator"), 0)
        self.assertNotEqual(self.settings_process("config.migration"), 0)

    def test_production_is_rejected(self):
        self.assertNotEqual(self.settings_process(
            VEQTA_ENV="prod", DB_NAME="veqta_prod", DB_USER="svc_platform_prod"
        ), 0)

    def test_remote_connection_requires_verify_full(self):
        self.assertNotEqual(self.settings_process(DB_HOST="db.example.invalid"), 0)

    def test_actual_identity_is_checked(self):
        db = MagicMock()
        db.settings_dict = {"HOST": "127.0.0.1"}
        cursor = db.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = ("veqta_prod", "svc_platform_dev", "svc_platform_dev", True, False)
        with self.assertRaises(CommandError):
            verify_connection(db, "veqta_dev", "svc_platform_dev")
        cursor.fetchone.return_value = ("veqta_dev", "svc_platform_dev", "svc_platform_dev", True, False)
        verify_connection(db, "veqta_dev", "svc_platform_dev")

    def test_runtime_does_not_accept_migration_settings(self):
        with (
            patch("config.database.settings.VEQTA_MIGRATION", True),
            self.assertRaises(ImproperlyConfigured),
        ):
            require_runtime_settings()
