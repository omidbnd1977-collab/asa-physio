"""Migration 0022 must rebuild sms_messages without losing rows or key fields.

Uses throwaway temp databases only — never Production.
"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MIG_DIR = ROOT / "migrations"


def _apply_through(conn: sqlite3.Connection, last_version: str) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations("
        "version TEXT PRIMARY KEY, checksum TEXT NOT NULL, "
        "applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')))"
    )
    for path in sorted(MIG_DIR.glob("[0-9][0-9][0-9][0-9]_*.sql")):
        ver = path.name[:4]
        if ver > last_version:
            break
        body = path.read_text(encoding="utf-8")
        conn.executescript(body)
        conn.execute(
            "INSERT INTO schema_migrations(version, checksum) VALUES (?, ?)",
            (ver, hashlib.sha256(body.encode()).hexdigest()),
        )
    conn.commit()


def _seed_patient(conn: sqlite3.Connection) -> int:
    # Minimal columns that exist from 0003 onward; later ALTERs have defaults.
    cur = conn.execute(
        "INSERT INTO patients("
        "public_id, national_id, full_name, birth_date, birth_jalali, phone"
        ") VALUES ("
        "'pat000000001', '0499370899', 'بیمار تست', '1990-01-01', '1368/10/11', '09121112233')"
    )
    return int(cur.lastrowid)


def _seed_appointment(conn: sqlite3.Connection, patient_id: int) -> int:
    cur = conn.execute(
        "INSERT INTO appointments("
        "public_id, patient_id, slot_date, slot_time, cabin, status, note"
        ") VALUES ("
        "'appt000001', ?, '2099-01-15', '16:00', 1, 'booked', 'seed')",
        (patient_id,),
    )
    return int(cur.lastrowid)


def test_0022_preserves_all_sms_rows_and_fields(tmp_path: Path):
    db_path = tmp_path / "mig-0022-preserve.sqlite"
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        _apply_through(conn, "0021")
        versions = {
            r["version"] for r in conn.execute("SELECT version FROM schema_migrations")
        }
        assert {"0020", "0021"} <= versions
        assert "0022" not in versions

        pid = _seed_patient(conn)
        aid = _seed_appointment(conn, pid)
        patients_before = conn.execute("SELECT COUNT(*) AS c FROM patients").fetchone()["c"]
        appts_before = conn.execute("SELECT COUNT(*) AS c FROM appointments").fetchone()["c"]

        samples = [
            # frozen pre-live backlog shape
            (
                pid,
                aid,
                "09121112233",
                "admin_appointment",
                "alert-frozen",
                "pending",
                "webhook",
                0,
                "old-err",
                0,
            ),
            (
                pid,
                None,
                "09121112233",
                "booked",
                "patient-booked",
                "failed",
                "file",
                3,
                "boom",
                0,
            ),
            (
                pid,
                aid,
                "09121112233",
                "confirm_request",
                "confirm-live",
                "sent",
                "smsir",
                1,
                "",
                1,
            ),
            (
                None,
                None,
                "09129998877",
                "custom",
                "orphan-phone",
                "logged",
                "file",
                0,
                "",
                0,
            ),
        ]
        for row in samples:
            conn.execute(
                "INSERT INTO sms_messages("
                "patient_id, appointment_id, phone, kind, body, status, provider, "
                "attempts, last_error, live_eligible"
                ") VALUES (?,?,?,?,?,?,?,?,?,?)",
                row,
            )
        conn.commit()

        before = [
            dict(r)
            for r in conn.execute(
                "SELECT id, patient_id, appointment_id, phone, kind, body, status, "
                "provider, attempts, last_error, live_eligible, created_at, updated_at, sent_at "
                "FROM sms_messages ORDER BY id"
            )
        ]
        assert len(before) == 4
        sms_count_before = len(before)

        body22 = (MIG_DIR / "0022_sms_uncertain_idempotent_cost.sql").read_text(encoding="utf-8")
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("BEGIN")
        try:
            conn.executescript(body22)
            conn.execute(
                "INSERT INTO schema_migrations(version, checksum) VALUES (?, ?)",
                ("0022", hashlib.sha256(body22.encode()).hexdigest()),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.execute("PRAGMA foreign_keys=ON")

        after = [
            dict(r)
            for r in conn.execute(
                "SELECT id, patient_id, appointment_id, phone, kind, body, status, "
                "provider, attempts, last_error, live_eligible, created_at, updated_at, sent_at "
                "FROM sms_messages ORDER BY id"
            )
        ]
        assert len(after) == sms_count_before
        assert after == before

        # Business tables untouched by 0022 rebuild.
        assert (
            conn.execute("SELECT COUNT(*) AS c FROM patients").fetchone()["c"] == patients_before
        )
        assert (
            conn.execute("SELECT COUNT(*) AS c FROM appointments").fetchone()["c"]
            == appts_before
        )

        cols_cost = {
            r["name"] for r in conn.execute("PRAGMA table_info(cost_events)").fetchall()
        }
        assert "reference" in cols_cost
        idx = {
            r["name"]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        assert "idx_cost_resource_reference" in idx
        assert "idx_sms_admin_appointment_live_unique" in idx

        # New uncertain status must be accepted by rebuilt CHECK constraint.
        conn.execute(
            "INSERT INTO sms_messages("
            "phone, kind, body, status, provider, attempts, last_error, live_eligible"
            ") VALUES ("
            "'09121112233', 'custom', 'uncertain-row', 'uncertain', 'smsir', 1, 'timeout', 1)"
        )
        conn.commit()
        uncertain = conn.execute(
            "SELECT status, live_eligible FROM sms_messages WHERE body = 'uncertain-row'"
        ).fetchone()
        assert uncertain["status"] == "uncertain"
        assert uncertain["live_eligible"] == 1
    finally:
        conn.close()


def test_0022_via_api_db_only_allowlist_stops_before_future_migrations(tmp_path: Path):
    """RC-2 allowlist applies 0018..0022 on a temp DB; no Production paths."""
    import os
    import subprocess
    import sys

    db_path = tmp_path / "pin-allowlist-0022.sqlite"
    # Seed through 0017 so 0018..0022 are pending.
    seed_conn = sqlite3.connect(str(db_path))
    try:
        _apply_through(seed_conn, "0017")
        n = seed_conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
        assert n == 17
    finally:
        seed_conn.close()

    env = {
        **os.environ,
        "APP_ENV": "development",
        "SECRET_KEY": "test-secret-key-not-a-real-one-0123456789",
        "DB_PATH": str(db_path),
        "BACKUP_DIR": str(tmp_path / "bak"),
        "UPLOAD_DIR": str(tmp_path / "up"),
        "NOTIFY_PROVIDER": "file",
        "SMS_PROVIDER": "file",
        "REMINDER_BACKGROUND": "0",
    }
    proc = subprocess.run(
        [sys.executable, "-m", "api.db", "--only", "0018,0019,0020,0021,0022"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "0022" in proc.stdout

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        versions = sorted(
            r["version"] for r in conn.execute("SELECT version FROM schema_migrations")
        )
        assert versions[-1] == "0022"
        assert len(versions) == 22
        assert "0023" not in versions
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(sms_messages)").fetchall()}
        assert "live_eligible" in cols
        status_check = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='sms_messages'"
        ).fetchone()["sql"]
        assert "uncertain" in status_check
    finally:
        conn.close()
