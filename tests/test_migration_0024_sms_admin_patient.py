"""Migration 0024 rebuilds sms_messages CHECK and adds live unique index.

Uses throwaway temp databases only — never Production.
"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest

from api import db

ROOT = Path(__file__).resolve().parents[1]
SMS_SNAPSHOT_COLS = (
    "id, patient_id, appointment_id, phone, kind, body, status, "
    "provider, attempts, last_error, live_eligible, created_at, updated_at, sent_at"
)


def _apply_through_migrate_path(conn: sqlite3.Connection, last_version: str) -> None:
    conn.executescript(db.BOOTSTRAP)
    for path in db._files():
        ver = path.name[:4]
        if ver > last_version:
            break
        body = path.read_text(encoding="utf-8")
        checksum = hashlib.sha256(body.encode()).hexdigest()
        statements = db.split_statements(body)
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("BEGIN")
        try:
            for stmt in statements:
                conn.execute(stmt)
            conn.execute(
                "INSERT INTO schema_migrations(version, checksum) VALUES (?, ?)",
                (ver, checksum),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            conn.execute("PRAGMA foreign_keys=ON")
            raise
        conn.execute("PRAGMA foreign_keys=ON")


def test_0024_preserves_sms_rows_and_adds_kind(tmp_path: Path):
    db_path = tmp_path / "mig-0024.sqlite"
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        _apply_through_migrate_path(conn, "0023")
        versions = {r["version"] for r in conn.execute("SELECT version FROM schema_migrations")}
        assert "0023" in versions
        assert "0024" not in versions

        conn.execute(
            "INSERT INTO patients("
            "public_id, national_id, full_name, birth_date, birth_jalali, phone"
            ") VALUES ("
            "'pat000000001', '0499370899', 'بیمار تست', '1990-01-01', '1368/10/11', '09121112233')"
        )
        pid = conn.execute("SELECT id FROM patients").fetchone()[0]
        conn.execute(
            "INSERT INTO sms_messages("
            "patient_id, phone, kind, body, status, provider, live_eligible"
            ") VALUES (?, '09121112233', 'booked', 'keep-me', 'sent', 'file', 1)",
            (pid,),
        )
        conn.commit()
        before = [
            dict(r)
            for r in conn.execute(f"SELECT {SMS_SNAPSHOT_COLS} FROM sms_messages ORDER BY id")
        ]

        applied = db.migrate(conn)
        assert any(name.startswith("0024_") for name in applied)
        after = [
            dict(r)
            for r in conn.execute(f"SELECT {SMS_SNAPSHOT_COLS} FROM sms_messages ORDER BY id")
        ]
        assert after == before
        idx = {
            r["name"]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert "idx_sms_admin_patient_registered_live_unique" in idx
        assert "idx_sms_admin_appointment_live_unique" in idx

        conn.execute(
            "INSERT INTO sms_messages("
            "patient_id, phone, kind, body, status, provider, live_eligible"
            ") VALUES (?, '09127776655', 'admin_patient_registered', "
            "'ثبت‌نام جدید در آسا فیزیو', 'pending', 'file', 1)",
            (pid,),
        )
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO sms_messages("
                "patient_id, phone, kind, body, status, provider, live_eligible"
                ") VALUES (?, '09127776655', 'admin_patient_registered', "
                "'ثبت‌نام جدید در آسا فیزیو', 'pending', 'file', 1)",
                (pid,),
            )
    finally:
        conn.close()
