"""Проверяем отказы установки на временных файлах и заглушках, без рабочих служб."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

ROOT = Path(__file__).resolve().parent.parent
CHECKS = ROOT / "scripts/server_checks.sh"


class DeploymentChecks(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="veqta-deploy-test-")
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name)
        self.bin = self.path / "bin"
        self.bin.mkdir()
        self.env = os.environ.copy()
        self.env.update(
            PATH=str(self.bin) + os.pathsep + self.env["PATH"], VEQTA_TEST_DIR=str(self.path)
        )
        self.script("sleep", "#!/bin/sh\nexit 0\n")

    def script(self, name, text):
        path = self.bin / name
        path.write_text(text, encoding="utf-8")
        path.chmod(0o700)

    def shell(self, body, **env):
        return subprocess.run(
            ["bash", "-c", 'set -Eeuo pipefail; source "$1"\n' + body, "bash", str(CHECKS)],
            check=False,
            env=self.env | env,
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=15,
        )

    def fake_curl(self):
        self.script(
            "curl",
            f"#!{sys.executable}\n"
            + """
import json, os, pathlib, sys
root=pathlib.Path(os.environ["VEQTA_TEST_DIR"])
log=root/"curl.log"
with log.open("a") as stream: stream.write(json.dumps(sys.argv[1:])+"\\n")
mode=os.environ.get("VEQTA_TEST_MODE", "ok")
count=len(log.read_text().splitlines())
code="503" if mode=="transient" and count==1 else "200"
if mode=="redirect": code="302"
cookie="veqta_dev_csrf" if mode=="wrong_contour" else "veqta_prod_csrf"
attribute="HttpOnly" if mode=="insecure" else "Secure"
print(f"HTTP/1.1 {code} Synthetic\\r\\nSet-Cookie: {cookie}=synthetic; Path=/; {attribute}\\r\\n\\r\\n{code}", end="")
sys.exit(7 if mode=="transport_failure" else 0)
""",
        )

    def http(self, mode):
        self.fake_curl()
        return self.shell(
            "veqta_target prod; DOMAIN=release.example.invalid; veqta_check_https",
            VEQTA_TEST_MODE=mode,
        )

    def test_transient_https_error_retries_before_acceptance(self):
        result = self.http("transient")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = [json.loads(line) for line in (self.path / "curl.log").read_text().splitlines()]
        self.assertEqual(len(calls), 3)  # две попытки login и одна static
        self.assertIn("/login/", calls[0][-1])
        self.assertIn("/static/", calls[-1][-1])

    def test_other_contour_is_rejected_even_when_static_would_work(self):
        self.fake_curl()
        result = self.shell(
            "veqta_target prod; DOMAIN=release.example.invalid; if veqta_check_https; then echo ACCEPTED; else exit 1; fi",
            VEQTA_TEST_MODE="wrong_contour",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("ACCEPTED", result.stdout)
        self.assertNotIn("/static/", (self.path / "curl.log").read_text())

    def test_redirect_is_not_a_successful_login(self):
        result = self.http("redirect")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("HTTP=302", result.stderr)

    def test_cookie_without_secure_is_rejected(self):
        self.assertNotEqual(self.http("insecure").returncode, 0)

    def test_transport_error_is_not_hidden_by_http_200(self):
        result = self.http("transport_failure")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("curl=7", result.stderr)

    @unittest.skipUnless(shutil.which("curl"), "Нужен штатный curl")
    def test_real_loopback_ignores_a_broken_proxy(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Set-Cookie", "veqta_prod_csrf=synthetic; Secure; Path=/")
                self.end_headers()

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            result = self.shell(
                'veqta_wait_http test "http://127.0.0.1:$VEQTA_TEST_PORT/login/" veqta_prod_csrf',
                VEQTA_TEST_PORT=str(server.server_port),
                http_proxy="http://127.0.0.1:9",
                HTTP_PROXY="http://127.0.0.1:9",
                ALL_PROXY="http://127.0.0.1:9",
                all_proxy="http://127.0.0.1:9",
                NO_PROXY="",
                no_proxy="",
            )
            self.assertEqual(result.returncode, 0, result.stderr)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def git_repository(self):
        repo = self.path / "repo"
        subprocess.run(["git", "init", "--quiet", str(repo)], check=True, capture_output=True)
        (repo / "source.txt").write_text("synthetic\n")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "-c",
                "user.name=Synthetic Test",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "--quiet",
                "-m",
                "test",
            ],
            check=True,
            capture_output=True,
        )
        self.script("runuser", '#!/bin/sh\nshift 3\nexec "$@"\n')
        return repo

    def git_check(self):
        return self.shell('ACTOR=synthetic; APP="$VEQTA_TEST_DIR/repo"; veqta_clean_checkout')

    def test_clean_git_checkout_is_accepted(self):
        self.git_repository()
        result = self.git_check()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_dirty_git_checkout_is_rejected(self):
        repo = self.git_repository()
        (repo / "source.txt").write_text("changed\n")
        self.assertNotEqual(self.git_check().returncode, 0)

    def test_git_error_is_rejected_even_when_head_is_readable(self):
        repo = self.git_repository()
        (repo / ".git/index").write_bytes(b"invalid index")
        result = self.git_check()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Git не смог", result.stderr)
        self.assertEqual(
            subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"], check=False, capture_output=True
            ).returncode,
            0,
        )

    def nginx(self, mode):
        self.script(
            "nginx",
            """#!/bin/sh
case "$VEQTA_TEST_MODE" in
  conflict) echo '[warn] conflicting server name "release.example.invalid" on 0.0.0.0:443, ignored' >&2;;
  neighbor) echo '[warn] conflicting server name "other.example.invalid" on 0.0.0.0:443, ignored' >&2;;
  broken) echo 'synthetic syntax error' >&2; exit 1;;
esac
exit 0
""",
        )
        return self.shell(
            "veqta_target prod; DOMAIN=release.example.invalid; veqta_check_nginx",
            VEQTA_TEST_MODE=mode,
        )

    def test_nginx_target_conflict_with_exit_zero_is_rejected(self):
        self.assertNotEqual(self.nginx("conflict").returncode, 0)

    def test_nginx_other_hostname_warning_is_not_misattributed(self):
        self.assertEqual(self.nginx("neighbor").returncode, 0)

    def test_nginx_syntax_error_is_rejected(self):
        self.assertNotEqual(self.nginx("broken").returncode, 0)

    def test_database_failure_stops_verification(self):
        self.script("runuser", "#!/bin/sh\nexit 1\n")
        result = self.shell("veqta_target prod; veqta_check_database; echo ACCEPTED")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("ACCEPTED", result.stdout)

    def hook(self, domains, nginx_status):
        self.script(
            "nginx",
            '#!/bin/sh\necho nginx >> "$VEQTA_TEST_DIR/hook.log"\nexit "$VEQTA_TEST_NGINX_STATUS"\n',
        )
        self.script("systemctl", '#!/bin/sh\necho systemctl >> "$VEQTA_TEST_DIR/hook.log"\n')
        config = self.path / "config"
        config.mkdir(exist_ok=True)
        (config / "prod.env").write_text("VEQTA_HOSTNAME=release.example.invalid\n")
        (config / "dev.env").write_text("VEQTA_HOSTNAME=dev.example.invalid\n")
        hook = self.path / "renew.sh"
        hook.write_text(
            (ROOT / "deploy/letsencrypt/renew-nginx.sh")
            .read_text()
            .replace("/etc/veqta", str(config))
        )
        return subprocess.run(
            ["sh", str(hook)],
            check=False,
            env=self.env
            | {"RENEWED_DOMAINS": domains, "VEQTA_TEST_NGINX_STATUS": str(nginx_status)},
            capture_output=True,
            text=True,
            timeout=5,
        )

    def test_renewal_hook_ignores_other_certificates(self):
        self.assertEqual(self.hook("other.example.invalid", 0).returncode, 0)
        self.assertFalse((self.path / "hook.log").exists())

    def test_renewal_hook_checks_before_reload(self):
        self.assertEqual(self.hook("release.example.invalid", 0).returncode, 0)
        self.assertEqual((self.path / "hook.log").read_text().splitlines(), ["nginx", "systemctl"])

    def test_renewal_hook_does_not_reload_invalid_nginx(self):
        self.assertNotEqual(self.hook("dev.example.invalid", 1).returncode, 0)
        self.assertEqual((self.path / "hook.log").read_text().splitlines(), ["nginx"])


def expose_fixture_static(folder):
    """Для HTTPS-теста открываем на чтение только публичную статику."""
    public = folder / "static"
    if folder.is_symlink() or not public.is_dir() or public.is_symlink():
        raise RuntimeError("Некорректный каталог статики HTTPS-стенда")
    paths = [public, *public.rglob("*")]
    if any(path.is_symlink() or not (path.is_file() or path.is_dir()) for path in paths):
        raise RuntimeError("Неожиданная ссылка или тип объекта в тестовой статике")
    # Каталог можно проходить, но читать разрешено только публичную статику.
    for path in paths:
        path.chmod(0o755 if path.is_dir() else 0o644)
    folder.chmod(0o711)


class HttpsStaticPermissionsTests(unittest.TestCase):
    """Приватный ключ остаётся закрытым, а CSS доступен воркеру Nginx."""

    def test_public_static_traversable_with_private_key_protected(self):
        with tempfile.TemporaryDirectory(prefix="veqta-https-test-") as temporary:
            folder = Path(temporary)
            static = folder / "static" / "admin" / "css"
            static.mkdir(parents=True)
            css = static / "base.css"
            css.write_text("body {}")
            key = folder / "private.key"
            key.write_text("synthetic secret")
            key.chmod(0o600)
            for path in [folder, folder / "static", folder / "static" / "admin", static]:
                path.chmod(0o700)
            css.chmod(0o600)
            expose_fixture_static(folder)
            self.assertEqual(folder.stat().st_mode & 0o777, 0o711)
            self.assertEqual(key.stat().st_mode & 0o777, 0o600)
            self.assertEqual(css.stat().st_mode & 0o777, 0o644)
            for directory in [folder / "static", folder / "static" / "admin", static]:
                self.assertEqual(directory.stat().st_mode & 0o777, 0o755)

    def test_public_static_symlink_is_rejected_without_exposing_private_key(self):
        with tempfile.TemporaryDirectory(prefix="veqta-https-test-") as temporary:
            folder = Path(temporary)
            (folder / "static").mkdir()
            secret = folder / "private.key"
            secret.write_text("synthetic secret")
            secret.chmod(0o600)
            (folder / "static" / "bad.css").symlink_to(secret)
            with self.assertRaisesRegex(RuntimeError, "ссылка"):
                expose_fixture_static(folder)
            self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
            self.assertEqual(secret.stat().st_mode & 0o777, 0o600)


class InstallationConfigurationTests(unittest.TestCase):
    script = DeploymentChecks.script
    shell = DeploymentChecks.shell

    def setUp(self):
        DeploymentChecks.setUp(self)
        self.project = self.path / "project"
        (self.project / "scripts").mkdir(parents=True)
        (self.project / "deploy").mkdir()
        shutil.copy(ROOT / "scripts/create_config.py", self.project / "scripts")
        for contour in ("dev", "prod"):
            shutil.copy(ROOT / f"deploy/{contour}.env.example", self.project / "deploy")
        self.env["VEQTA_TEST_SOURCE"] = str(ROOT)

    def generate(self, contour="prod", hostname="release.example.invalid"):
        args = [
            sys.executable,
            str(self.project / "scripts/create_config.py"),
            "--environment",
            contour,
        ]
        if hostname is not None:
            args += ["--hostname", hostname]
        return subprocess.run(args, check=False, capture_output=True, text=True, timeout=10)

    def test_independent_credentials_and_domains_for_both_contours(self):
        secrets_seen = []
        for contour, hostname in (
            ("dev", "dev.example.invalid"),
            ("prod", "release.example.invalid"),
        ):
            result = self.generate(contour, hostname)
            self.assertEqual(result.returncode, 0, result.stderr)
            for suffix in ("", "-migrate"):
                path = self.project / f".env.{contour}{suffix}"
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                values = dict(
                    line.split("=", 1) for line in path.read_text().splitlines() if "=" in line
                )
                role = f"svc_platform_{contour}" + ("_migrator" if suffix else "")
                self.assertEqual(values["VEQTA_HOSTNAME"], hostname)
                self.assertEqual(values["DB_USER"], role)
                password = values["DB_PASSWORD"]
                self.assertFalse(password in result.stdout or password in result.stderr)
                secrets_seen.append(password)
        self.assertEqual(len(set(secrets_seen)), 4)

    def test_generator_rejects_invalid_or_missing_hostname(self):
        for hostname in (
            None,
            "",
            "https://host.example",
            "*.example.org",
            ".example.org",
            "example.org.",
            "a..example.org",
            "-a.example.org",
            "a-.example.org",
            "a_b.example.org",
            "127.0.0.1",
            "UPPER.example.org",
            "a" * 64 + ".example.org",
            "a.example.org;exit",
        ):
            with self.subTest(hostname=hostname):
                self.assertNotEqual(self.generate(hostname=hostname).returncode, 0)
                self.assertFalse((self.project / ".env.prod").exists())
                self.assertFalse((self.project / ".env.prod-migrate").exists())

    def test_generator_refuses_repetition_without_changing_either_file(self):
        self.assertEqual(self.generate().returncode, 0)
        paths = [self.project / f".env.prod{suffix}" for suffix in ("", "-migrate")]
        before = [path.read_bytes() for path in paths]
        self.assertNotEqual(self.generate().returncode, 0)
        self.assertEqual([path.read_bytes() for path in paths], before)

    def load(self, changes=None, contour="prod"):
        hostname = "release.example.invalid" if contour == "prod" else "dev.example.invalid"
        config = self.project / f".env.{contour}"
        if not config.exists():
            generated = self.generate(contour, hostname)
            self.assertEqual(generated.returncode, 0, generated.stderr)
        content = config.read_text()
        for name, value in (changes or {}).items():
            content = (
                "\n".join(
                    f"{name}={value}" if line.startswith(name + "=") else line
                    for line in content.splitlines()
                )
                + "\n"
            )
        config.write_text(content)
        self.script("stat", f"#!/bin/sh\necho root:veqta-{contour}:640\n")
        return self.shell(
            f'veqta_target {contour}; CONFIG="$VEQTA_TEST_DIR/project/.env.{contour}"; '
            'veqta_load_config; APP="$VEQTA_TEST_SOURCE"; veqta_render_nginx'
        )

    def test_custom_prod_hostname_drives_all_nginx_directives(self):
        result = self.load()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("server_name release.example.invalid;", result.stdout)
        self.assertIn("live/release.example.invalid/fullchain.pem", result.stdout)
        self.assertIn("127.0.0.1:8765", result.stdout)
        self.assertNotIn("__", result.stdout)

    def test_custom_dev_hostname_keeps_separate_port_and_static(self):
        result = self.load(contour="dev")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("server_name dev.example.invalid;", result.stdout)
        self.assertIn("127.0.0.1:8767", result.stdout)
        self.assertIn("/var/www/veqta/dev-static/", result.stdout)

    def test_configuration_rejects_missing_hostname(self):
        self.assertNotEqual(self.load({"VEQTA_HOSTNAME": ""}).returncode, 0)

    def test_remote_database_requires_verify_full(self):
        for host in (
            "db.example.invalid",
            "127.db.example.invalid",
            "127.0.0.1,db.example.invalid",
        ):
            with self.subTest(host=host):
                result = self.load({"DB_HOST": host, "DB_SSLMODE": "prefer"})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("DB_SSLMODE=verify-full", result.stderr)
        result = self.load({"DB_HOST": "db.example.invalid", "DB_SSLMODE": "verify-full"})
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_configuration_rejects_invalid_hostname(self):
        self.assertNotEqual(self.load({"VEQTA_HOSTNAME": "invalid..example.org"}).returncode, 0)

    def test_configuration_rejects_wrong_environment(self):
        self.assertNotEqual(self.load({"VEQTA_ENV": "dev"}).returncode, 0)

    def test_configuration_rejects_wrong_database(self):
        self.assertNotEqual(self.load({"DB_NAME": "veqta_dev"}).returncode, 0)

    def test_configuration_does_not_inherit_missing_postgresql_parameter(self):
        self.env["DB_HOST"] = "127.0.0.1"
        self.assertNotEqual(self.load({"DB_HOST": ""}).returncode, 0)

    def test_service_configuration_rejects_database_name_as_role(self):
        self.assertNotEqual(self.load({"DB_USER": "veqta_prod"}).returncode, 0)

    def test_service_configuration_accepts_server_role(self):
        result = self.load({"DB_USER": "svc_platform_prod"})
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_service_configuration_rejects_server_migrator(self):
        self.assertNotEqual(self.load({"DB_USER": "svc_platform_prod_migrator"}).returncode, 0)

    def test_migration_configuration_accepts_only_target_migrator(self):
        self.assertEqual(self.generate().returncode, 0)
        config = self.project / ".env.prod-migrate"
        original = config.read_text()
        self.script("stat", "#!/bin/sh\necho root:root:600\n")
        command = (
            "veqta_target prod; DB_HOST=127.0.0.1; DB_PORT=5432; DB_SSLMODE=prefer; "
            'MIGRATION_CONFIG="$VEQTA_TEST_DIR/project/.env.prod-migrate"; veqta_load_migration_config'
        )
        for role, accepted in (
            ("svc_platform_prod_migrator", True),
            ("svc_platform_prod", False),
            ("svc_platform_dev_migrator", False),
        ):
            with self.subTest(role=role):
                config.write_text(
                    original.replace("DB_USER=svc_platform_prod_migrator\n", f"DB_USER={role}\n")
                )
                result = self.shell(command)
                self.assertEqual(result.returncode == 0, accepted, result.stderr)

    def test_migration_configuration_rejects_other_postgresql_address(self):
        self.assertEqual(self.generate().returncode, 0)
        config = self.project / ".env.prod-migrate"
        config.write_text(config.read_text().replace("DB_PORT=5432", "DB_PORT=6543"))
        self.script("stat", "#!/bin/sh\necho root:root:600\n")
        self.script("runuser", '#!/bin/sh\necho unexpected > "$VEQTA_TEST_DIR/migration-ran"\n')
        result = self.shell(
            "veqta_target prod; DB_HOST=127.0.0.1; DB_PORT=5432; DB_SSLMODE=prefer; "
            'MIGRATION_CONFIG="$VEQTA_TEST_DIR/project/.env.prod-migrate"; veqta_load_migration_config'
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.path / "migration-ran").exists())


class ServerApplyTests(unittest.TestCase):
    script = DeploymentChecks.script
    shell = DeploymentChecks.shell
    fake_curl = DeploymentChecks.fake_curl

    def setUp(self):
        DeploymentChecks.setUp(self)
        self.app = self.path / "opt/veqta-dev"
        (self.app / ".git").mkdir(parents=True)
        (self.app / ".venv/bin").mkdir(parents=True)
        shutil.copytree(ROOT / "deploy", self.app / "deploy")
        (self.app / "requirements.lock").write_text("")
        (self.app / "manage.py").write_text("# synthetic\n")
        python = self.app / ".venv/bin/python"
        python.write_text("#!/bin/sh\nexit 0\n")
        python.chmod(0o755)
        self.scripts = self.path / "scripts"
        self.scripts.mkdir()
        (self.path / "config").mkdir()
        shutil.copy(ROOT / "config/database_transport.py", self.path / "config")
        for name in ("server_checks.sh", "server_apply.sh"):
            text = (ROOT / "scripts" / name).read_text()
            for prefix in ("/opt/", "/etc/", "/var/www/", "/run/"):
                text = text.replace(prefix, str(self.path) + prefix)
            text = text.replace("[[ $EUID -eq 0 ]]", "true")
            (self.scripts / name).write_text(text)
        for directory in (
            "etc/veqta",
            "etc/nginx/sites-available",
            "etc/nginx/sites-enabled",
            "etc/systemd/system",
            "run/lock",
            "etc/letsencrypt/live/release.example.invalid",
        ):
            (self.path / directory).mkdir(parents=True, exist_ok=True)
        for name in ("fullchain.pem", "privkey.pem"):
            (self.path / "etc/letsencrypt/live/release.example.invalid" / name).write_text(
                "synthetic"
            )
        config = (
            (ROOT / "deploy/dev.env.example")
            .read_text()
            .replace("__HOSTNAME__", "release.example.invalid")
        )
        config = config.replace("DB_PASSWORD=\n", "DB_PASSWORD=synthetic\n")
        config = config.replace("/var/www/", str(self.path) + "/var/www/")
        (self.path / "etc/veqta/dev.env").write_text(config)
        (self.path / "etc/veqta/dev-migrate.env").write_text(
            config.replace("DB_USER=svc_platform_dev\n", "DB_USER=svc_platform_dev_migrator\n")
        )
        self.site = self.path / "etc/nginx/sites-available/veqta-dev"
        self.link = self.path / "etc/nginx/sites-enabled/veqta-dev"
        self.script("runuser", '#!/bin/sh\nshift 3\nexec "$@"\n')
        self.script("id", "#!/bin/sh\nexit 0\n")
        self.script(
            "stat",
            """#!/bin/sh
case "$2" in
  %U:%G) echo root:root;;
  %U) echo root;;
  *) case "$3" in *-migrate.env) echo root:root:600;; *) echo root:veqta-dev:640;; esac;;
esac
""",
        )
        self.script("find", "#!/bin/sh\nexit 0\n")
        self.script(
            "git",
            """#!/bin/sh
case "$*" in *rev-parse*) echo 1111111111111111111111111111111111111111;; esac
""",
        )
        for name in ("openssl", "chgrp", "chmod", "chown"):
            self.script(name, "#!/bin/sh\nexit 0\n")
        self.script(
            "install",
            f"#!{sys.executable}\n"
            + """
import subprocess, sys
args=[]; source=iter(sys.argv[1:])
for arg in source:
    if arg in ('-o','-g'): next(source)
    else: args.append(arg)
raise SystemExit(subprocess.call(['/usr/bin/install',*args]))
""",
        )
        self.script(
            "nginx",
            f"#!{sys.executable}\n"
            + """
import os, pathlib
path=pathlib.Path(os.environ['VEQTA_TEST_DIR'])/'nginx-count'
count=int(path.read_text())+1 if path.exists() else 1
path.write_text(str(count))
raise SystemExit(1 if os.environ.get('VEQTA_TEST_MODE')=='broken-new-site' and count==2 else 0)
""",
        )
        self.script(
            "systemctl",
            """#!/bin/sh
echo "$*" >> "$VEQTA_TEST_DIR/systemctl.log"
if [ "$1" = show ]; then
    active=inactive
    sub=dead
    if grep -qx 'restart veqta-dev.service' "$VEQTA_TEST_DIR/systemctl.log"; then
        active=active
        sub=running
    fi
    actor=veqta-dev
    dropins=
    workers=2
    env_file="$VEQTA_TEST_DIR/etc/veqta/dev.env"
    protect=strict
    write_paths="/mnt/analytics/veqta-dev/archive /mnt/analytics/veqta-dev/staging"
    if [ "$VEQTA_TEST_MODE" = wrong-systemd-write-paths ]; then write_paths=/mnt/analytics; fi
    if [ "$VEQTA_TEST_MODE" = wrong-systemd-user ]; then actor=veqta-prod; fi
    if [ "$VEQTA_TEST_MODE" = wrong-systemd-dropin ]; then dropins=/etc/systemd/system/veqta-dev.service.d/override.conf; fi
    if [ "$VEQTA_TEST_MODE" = wrong-systemd-execstart ]; then workers=1; fi
    if [ "$VEQTA_TEST_MODE" = wrong-systemd-env ]; then env_file="$VEQTA_TEST_DIR/etc/veqta/prod.env"; fi
    if [ "$VEQTA_TEST_MODE" = wrong-systemd-hardening ]; then protect=no; fi
    home=yes
    if [ "$VEQTA_TEST_MODE" = wrong-systemd-home ]; then home=no; fi
    exec_path="$VEQTA_TEST_DIR/opt/veqta-dev/.venv/bin/gunicorn"
    exec_argv="$exec_path config.wsgi:application --bind 127.0.0.1:8767 --workers $workers --timeout 120 --error-logfile - --no-control-socket"
    printf '%s\\n' \\
      "ActiveState=$active" "SubState=$sub" "User=$actor" 'Group=veqta-dev' \\
      "WorkingDirectory=$VEQTA_TEST_DIR/opt/veqta-dev" 'NeedDaemonReload=no' \\
      "FragmentPath=$VEQTA_TEST_DIR/etc/systemd/system/veqta-dev.service" "DropInPaths=$dropins" \\
      'Type=simple' 'Restart=on-failure' 'RestartUSec=5s' 'UMask=0027' \\
      'NoNewPrivileges=yes' 'PrivateTmp=yes' "ProtectSystem=$protect" "ProtectHome=$home" \\
      "EnvironmentFiles=$(if [ "$VEQTA_TEST_MODE" = braced-systemd-env ]; then printf '{ path=%s (ignore_errors=no) }' "$env_file"; else printf '%s (ignore_errors=no)' "$env_file"; fi)" \\
      "ReadWritePaths=$write_paths" \\
      'Environment=PYTHONDONTWRITEBYTECODE=1' \\
      'UnsetEnvironment=DJANGO_SETTINGS_MODULE PYTHONPATH PYTHONHOME DB_MIGRATION_PASSWORD' \\
      "ExecStart={ path=$exec_path ; argv[]=$exec_argv ; ignore_errors=no ; }"
fi
""",
        )
        self.fake_curl()
        curl = self.bin / "curl"
        curl.write_text(
            curl.read_text()
            .replace("veqta_dev_csrf", "SWAP_COOKIE")
            .replace("veqta_prod_csrf", "veqta_dev_csrf")
            .replace("SWAP_COOKIE", "veqta_prod_csrf")
        )

    def apply(self, mode="ok"):
        return subprocess.run(
            ["bash", str(self.scripts / "server_apply.sh"), "dev", "--migrate"],
            check=False,
            env=self.env | {"VEQTA_TEST_MODE": mode},
            capture_output=True,
            text=True,
            timeout=20,
        )

    def test_repeated_apply_accepts_custom_hostname_and_preserves_neighbor(self):
        neighbor = self.path / "etc/nginx/sites-available/neighbor"
        neighbor.write_text("unchanged neighbor")
        for _ in range(2):
            result = self.apply()
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            self.assertIn("SERVER APPLY: PASS", result.stdout)
            self.assertIn("server_name release.example.invalid;", self.site.read_text())
            self.assertEqual(self.link.resolve(), self.site)
            self.assertEqual(neighbor.read_text(), "unchanged neighbor")
        self.assertNotIn("veqta-prod", (self.path / "systemctl.log").read_text())

    def test_unit_is_checked_before_start_without_requiring_active_state(self):
        result = self.apply()
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        calls = (self.path / "systemctl.log").read_text().splitlines()
        reload_index = calls.index("daemon-reload")
        enable_index = calls.index("enable veqta-dev.service")
        restart_index = calls.index("restart veqta-dev.service")
        show_indexes = [
            i for i, line in enumerate(calls) if line.startswith("show veqta-dev.service")
        ]
        self.assertLess(reload_index, show_indexes[0])
        self.assertLess(show_indexes[0], enable_index)
        self.assertLess(enable_index, restart_index)
        self.assertTrue(any(i > restart_index for i in show_indexes))
        self.assertIn("SERVER APPLY: PASS", result.stdout)

    def test_unit_accepts_braced_systemd_environment_file_format(self):
        result = self.apply("braced-systemd-env")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("SERVER APPLY: PASS", result.stdout)

    def test_apply_recreates_missing_virtualenv_before_readiness_check(self):
        shutil.rmtree(self.app / ".venv")
        self.script(
            "python3.14",
            """#!/bin/sh
set -eu
[ "$1" = -m ] && [ "$2" = venv ]
mkdir -p "$3/bin"
printf '#!/bin/sh\nexit 0\n' > "$3/bin/python"
/usr/bin/chmod +x "$3/bin/python"
""",
        )
        result = self.apply()
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("SERVER APPLY: PASS", result.stdout)
        self.assertTrue((self.app / ".venv/bin/python").is_file())

    def test_acl_failure_stops_apply_before_service_restart(self):
        python = self.app / ".venv/bin/python"
        python.write_text("""#!/bin/sh
if [ "$*" = '-B -m scripts.database_access' ]; then
  echo 'Отклонения в PostgreSQL' >&2
  exit 1
fi
""")
        result = self.apply()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Отклонения в PostgreSQL", result.stderr)
        self.assertFalse((self.path / "systemctl.log").exists())

    def test_wrong_loaded_user_stops_apply_before_restart(self):
        result = self.apply("wrong-systemd-user")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("неверное свойство User", result.stderr)
        calls = (self.path / "systemctl.log").read_text()
        self.assertNotIn("restart", calls)
        self.assertNotIn("reload nginx", calls)

    def test_missing_protect_home_is_rejected_before_restart(self):
        result = self.apply("wrong-systemd-home")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("неверное свойство ProtectHome", result.stderr)
        calls = (self.path / "systemctl.log").read_text()
        self.assertNotIn("restart", calls)
        self.assertNotIn("reload nginx", calls)

    def test_loaded_dropin_is_rejected_before_restart(self):
        result = self.apply("wrong-systemd-dropin")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("неверное свойство DropInPaths", result.stderr)
        self.assertNotIn("restart", (self.path / "systemctl.log").read_text())

    def test_loaded_execstart_is_rejected_before_restart(self):
        result = self.apply("wrong-systemd-execstart")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ExecStart не соответствует", result.stderr)
        self.assertNotIn("restart", (self.path / "systemctl.log").read_text())

    def test_loaded_environment_file_is_rejected_before_restart(self):
        result = self.apply("wrong-systemd-env")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("неверное свойство EnvironmentFiles", result.stderr)
        self.assertNotIn("restart", (self.path / "systemctl.log").read_text())

    def test_broad_write_paths_are_rejected_before_restart(self):
        result = self.apply("wrong-systemd-write-paths")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("неверные ReadWritePaths DEV", result.stderr)
        self.assertNotIn("restart", (self.path / "systemctl.log").read_text())

    def test_loaded_hardening_is_rejected_before_restart(self):
        result = self.apply("wrong-systemd-hardening")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("неверное свойство ProtectSystem", result.stderr)
        self.assertNotIn("restart", (self.path / "systemctl.log").read_text())

    def test_nginx_failure_restores_existing_file_without_reload(self):
        previous = "previous exact site\n"
        self.site.write_text(previous)
        self.link.symlink_to(self.site)
        result = self.apply("broken-new-site")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.site.read_text(), previous)
        self.assertEqual(self.link.resolve(), self.site)
        self.assertFalse((self.path / "systemctl.log").exists())

    def test_insecure_checkout_is_rejected_before_mutation(self):
        self.script("find", "#!/bin/sh\necho /opt/veqta-dev/config/settings.py\n")
        result = self.apply()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("недоверенный каталог пути checkout", result.stderr)
        self.assertFalse((self.path / "systemctl.log").exists())

    def test_nginx_failure_removes_only_new_site_and_link(self):
        result = self.apply("broken-new-site")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.site.exists())
        self.assertFalse(self.link.is_symlink())
        self.assertFalse((self.path / "systemctl.log").exists())
