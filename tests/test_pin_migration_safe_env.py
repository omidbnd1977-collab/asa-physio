"""Pin deploy: migrate child must ignore go-live .env values like telegram."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

from ops.production_pin_guards import PIN_MIGRATE_SAFE_ENV, migrate_safe_environ

ROOT = Path(__file__).resolve().parents[1]
DEPLOY_SH = ROOT / "ops" / "deploy_production_pin.sh"
PYTHON = sys.executable


def test_migrate_safe_environ_overlays_without_mutating_base():
    base = {
        "APP_ENV": "production",
        "NOTIFY_PROVIDER": "telegram",
        "SMS_PROVIDER": "smsir",
        "REMINDER_BACKGROUND": "1",
        "SECRET_KEY": "keep-me",
    }
    snapshot = dict(base)
    out = migrate_safe_environ(base)
    assert base == snapshot  # input not mutated
    assert out["NOTIFY_PROVIDER"] == "webhook"
    assert out["SMS_PROVIDER"] == "webhook"
    assert out["REMINDER_BACKGROUND"] == "0"
    assert out["SECRET_KEY"] == "keep-me"
    assert out["APP_ENV"] == "production"
    assert PIN_MIGRATE_SAFE_ENV == {
        "NOTIFY_PROVIDER": "webhook",
        "SMS_PROVIDER": "webhook",
        "REMINDER_BACKGROUND": "0",
    }


def test_migrate_child_isolates_intended_live_smsir_parent():
    """Proof: live smsir + REMINDER_BACKGROUND=1 parent stays unchanged; child is webhook/0."""
    from ops.production_pin_guards import (
        EXPECTED_LIVE_SMS_SENDER,
        assert_live_service_settings,
        assert_migrate_safe_env,
    )

    parent = {
        "APP_ENV": "production",
        "SMS_PROVIDER": "smsir",
        "NOTIFY_PROVIDER": "webhook",  # effective VPS-style notify (historical sink)
        "REMINDER_BACKGROUND": "1",
        "SMS_SENDER": EXPECTED_LIVE_SMS_SENDER,
        "SECRET_KEY": "parent-secret-untouched",
    }
    parent_snapshot = dict(parent)
    assert assert_live_service_settings(parent) == {
        "SMS_PROVIDER": "smsir",
        "NOTIFY_PROVIDER": "webhook",
        "REMINDER_BACKGROUND": "1",
        "SMS_SENDER": EXPECTED_LIVE_SMS_SENDER,
    }
    child = migrate_safe_environ(parent)
    assert parent == parent_snapshot
    assert assert_migrate_safe_env(child) == PIN_MIGRATE_SAFE_ENV
    assert child["SECRET_KEY"] == "parent-secret-untouched"
    assert child["SMS_PROVIDER"] == "webhook"
    assert child["REMINDER_BACKGROUND"] == "0"
    # Parent dict still holds live production values.
    assert parent["SMS_PROVIDER"] == "smsir"
    assert parent["REMINDER_BACKGROUND"] == "1"
    assert parent["NOTIFY_PROVIDER"] == "webhook"


def test_settings_import_rejects_telegram_in_production():
    """Fresh interpreter: production + telegram must fail (reproduces pin failure)."""
    code = textwrap.dedent(
        """
        import importlib
        import sys
        # Force a clean load of api.config in this process.
        for name in list(sys.modules):
            if name == "api" or name.startswith("api."):
                del sys.modules[name]
        import api.config as cfg
        cfg.Settings()
        """
    )
    env = {
        **os.environ,
        "APP_ENV": "production",
        "SECRET_KEY": "pin-test-secret-not-real-0123456789abcd",
        "NOTIFY_PROVIDER": "telegram",
        "SMS_PROVIDER": "smsir",
        "REMINDER_BACKGROUND": "1",
        "DB_PATH": str(Path(os.environ.get("TEMP", "/tmp")) / "asa-pin-tg-fail.db"),
        "BACKUP_DIR": str(Path(os.environ.get("TEMP", "/tmp")) / "asa-pin-tg-fail-bak"),
        "UPLOAD_DIR": str(Path(os.environ.get("TEMP", "/tmp")) / "asa-pin-tg-fail-up"),
    }
    proc = subprocess.run(
        [PYTHON, "-c", code],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "NOTIFY_PROVIDER=telegram is removed" in (proc.stderr + proc.stdout)


def test_settings_import_accepts_webhook_overrides_with_telegram_in_parent_values():
    """Same go-live parent values, but child overlays webhook/0 → Settings OK."""
    code = textwrap.dedent(
        """
        import sys
        for name in list(sys.modules):
            if name == "api" or name.startswith("api."):
                del sys.modules[name]
        import api.config as cfg
        s = cfg.Settings()
        assert s.NOTIFY_PROVIDER == "webhook", s.NOTIFY_PROVIDER
        assert s.SMS_PROVIDER == "webhook", s.SMS_PROVIDER
        assert s.REMINDER_BACKGROUND is False
        print("settings_ok")
        """
    )
    parent = {
        **os.environ,
        "APP_ENV": "production",
        "SECRET_KEY": "pin-test-secret-not-real-0123456789abcd",
        "NOTIFY_PROVIDER": "telegram",
        "SMS_PROVIDER": "smsir",
        "REMINDER_BACKGROUND": "1",
        "DB_PATH": str(Path(os.environ.get("TEMP", "/tmp")) / "asa-pin-tg-ok.db"),
        "BACKUP_DIR": str(Path(os.environ.get("TEMP", "/tmp")) / "asa-pin-tg-ok-bak"),
        "UPLOAD_DIR": str(Path(os.environ.get("TEMP", "/tmp")) / "asa-pin-tg-ok-up"),
    }
    env = migrate_safe_environ(parent)
    assert env["NOTIFY_PROVIDER"] == "webhook"
    assert parent["NOTIFY_PROVIDER"] == "telegram"  # parent dict unchanged by overlay helper
    proc = subprocess.run(
        [PYTHON, "-c", code],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "settings_ok" in proc.stdout


def test_api_db_only_migrate_with_safe_env_despite_telegram(tmp_path: Path):
    """End-to-end: api.db --only with safe overlays boots Settings despite telegram parent env.

    Seed stops at 0017 so 0018..0022 are pending. The good path allowlists RC-2
    versions; Production pin documents ALLOWED_MIG_VERSIONS=0018..0022.
    A Staging-only 0023 file in the repo must fail closed when still pending, and
    must not be applied by the RC-2 allowlist.
    """
    db_path = tmp_path / "mig.db"
    # Seed through 0017 so 0018+ are pending for the --only allowlist exercise.
    seed = textwrap.dedent(
        f"""
        import hashlib, sqlite3, pathlib, sys
        sys.path.insert(0, {str(ROOT)!r})
        from api import db
        conn = sqlite3.connect({str(db_path)!r})
        conn.row_factory = sqlite3.Row
        conn.executescript(db.BOOTSTRAP)
        for path in db._files():
            ver = path.name[:4]
            if ver >= "0018":
                break
            body = path.read_text(encoding="utf-8")
            checksum = hashlib.sha256(body.encode()).hexdigest()
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("BEGIN")
            try:
                for stmt in db.split_statements(body):
                    conn.execute(stmt)
                conn.execute(
                    "INSERT INTO schema_migrations(version, checksum) VALUES (?, ?)",
                    (ver, checksum),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.execute("PRAGMA foreign_keys=ON")
        n = conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
        print(n)
        conn.close()
        """
    )
    seed_env = migrate_safe_environ(
        {
            **os.environ,
            "APP_ENV": "production",
            "SECRET_KEY": "pin-test-secret-not-real-0123456789abcd",
            "NOTIFY_PROVIDER": "telegram",
            "SMS_PROVIDER": "smsir",
            "REMINDER_BACKGROUND": "1",
            "DB_PATH": str(db_path),
            "BACKUP_DIR": str(tmp_path / "bak"),
            "UPLOAD_DIR": str(tmp_path / "up"),
        }
    )
    seeded = subprocess.run(
        [PYTHON, "-c", seed],
        cwd=ROOT,
        env=seed_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert seeded.returncode == 0, seeded.stderr
    assert seeded.stdout.strip() == "17"

    # Without overlays, Settings import via api.db would fail on telegram.
    bad = subprocess.run(
        [PYTHON, "-m", "api.db", "--only", "0018,0019"],
        cwd=ROOT,
        env={
            **os.environ,
            "APP_ENV": "production",
            "SECRET_KEY": "pin-test-secret-not-real-0123456789abcd",
            "NOTIFY_PROVIDER": "telegram",
            "SMS_PROVIDER": "smsir",
            "REMINDER_BACKGROUND": "1",
            "DB_PATH": str(db_path),
            "BACKUP_DIR": str(tmp_path / "bak"),
            "UPLOAD_DIR": str(tmp_path / "up"),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad.returncode != 0
    assert "telegram" in (bad.stderr + bad.stdout)

    # With 0023 present and still pending, RC-2 allowlist must refuse (fail closed).
    blocked = subprocess.run(
        [PYTHON, "-m", "api.db", "--only", "0018,0019,0020,0021,0022"],
        cwd=ROOT,
        env=seed_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert blocked.returncode != 0
    blocked_out = blocked.stderr + blocked.stdout
    assert "outside allowlist" in blocked_out
    assert "0023" in blocked_out

    # Simulate Production pin STAGE (0023 stripped / not pending): record checksum only.
    mark = textwrap.dedent(
        f"""
        import hashlib, sqlite3, sys
        sys.path.insert(0, {str(ROOT)!r})
        from pathlib import Path
        from api import db
        path = next(p for p in db._files() if p.name.startswith("0023"))
        body = path.read_text(encoding="utf-8")
        checksum = hashlib.sha256(body.encode()).hexdigest()
        conn = sqlite3.connect({str(db_path)!r})
        conn.execute(
            "INSERT INTO schema_migrations(version, checksum) VALUES (?, ?)",
            ("0023", checksum),
        )
        conn.commit()
        conn.close()
        print("marked_0023")
        """
    )
    marked = subprocess.run(
        [PYTHON, "-c", mark],
        cwd=ROOT,
        env=seed_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert marked.returncode == 0, marked.stderr
    assert "marked_0023" in marked.stdout

    good = subprocess.run(
        [PYTHON, "-m", "api.db", "--only", "0018,0019,0020,0021,0022"],
        cwd=ROOT,
        env=seed_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert good.returncode == 0, good.stderr
    out = good.stdout
    assert "0018" in out
    assert "0019" in out
    assert "0020" in out
    assert "0021" in out
    assert "0022" in out
    assert "0023" not in out

    # Parent-style env values never written to a .env file by this path.
    assert not (tmp_path / ".env.production").exists()


def test_deploy_script_keeps_backup_and_sms_guards_and_safe_migrate():
    text = DEPLOY_SH.read_text(encoding="utf-8")
    assert "BACKUP_KEEP=0" in text
    assert "ops.backup_core verify" in text
    assert "assert-sms" in text
    assert "live-service SMS/notify/reminder policy" in text
    assert "assert-backup-counts" in text
    assert 'ALLOWED_MIG_VERSIONS="0018,0019,0020,0021,0022"' in text
    assert "EXPECTED_MIG_COUNT=22" in text
    assert "wait-live-health" in text
    assert '--expected-migrations "$EXPECTED_MIG_COUNT"' in text
    # 0023 may live in git for Staging; pin must strip it from STAGE and never allowlist it.
    assert "0023_appointment_documents.sql" in text
    assert "must not allowlist migration 0023" in text
    assert "stripping 0023_appointment_documents.sql from STAGE" in text
    assert "STAGE must not contain migration 0023" in text
    assert 'ALLOWED_MIG_VERSIONS="0018,0019,0020,0021,0022,0023"' not in text
    assert "patients count changed" in text
    assert "appointments count changed" in text
    assert "treatment_sessions count changed" in text
    assert 'count_sql "$DB_PATH" treatment_sessions' in text
    assert "--treatment-sessions" in text
    assert "git archive" in text
    assert "verify-live-install" in text
    assert "systemctl restart" in text
    assert "git checkout " not in text
    assert "checkout --detach" not in text
    # Safe migrate block immediately around api.db (child overlays only)
    assert "env \\" in text
    assert "NOTIFY_PROVIDER=webhook \\" in text
    assert "SMS_PROVIDER=webhook \\" in text
    assert "REMINDER_BACKGROUND=0 \\" in text
    assert "Child-only overlays" in text
    assert "parent unchanged" in text
    assert "SMS_PROVIDER/NOTIFY remain webhook" not in text
    assert "live SMS/notify/reminder unchanged" in text
    assert "migrate child only used webhook/webhook/0 overlays" in text
    assert 'python3 -m api.db --only "$ALLOWED_MIG_VERSIONS"' in text
    # Must not rewrite secrets file (no in-place edit of .env.production around migrate)
    migrate_section = text[text.index("migrate only") :]
    assert "sed -i" not in migrate_section
    assert "tee" not in migrate_section.lower()
    assert '"./.env.${ENVNAME}"' in text


def test_rollback_script_uses_systemd_on_production_and_guards_schema():
    text = (ROOT / "ops" / "rollback.sh").read_text(encoding="utf-8")
    assert '"$ENVNAME" == "production"' in text
    assert "systemctl restart" in text
    assert "assert-rollback-release" in text
    assert "verify-live-install" in text
    assert "SCHEMA_MIGRATIONS" in text
    assert "ops/serve.sh restart" in text  # non-production path retained
    assert "database was not restored" in text
    assert 'APP_REPO="${APP_REPO:-}"' in text
    assert 'GUARDS_PY="${GUARDS_PY:-}"' in text
    assert "REQUIRE_BUNDLE_GUARDS" in text
    assert "wait-live-health" in text
    assert "rollback_install_ok=" in text
    assert "exit 10" in text
    assert "still unhealthy after rollback" not in text
    assert "healthz failed after rollback" not in text
