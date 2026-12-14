"""Migration 0022 must rebuild sms_messages without losing rows or key fields.

Uses throwaway temp databases only — never Production.
Applies 0022 through ``api.db.migrate()`` (split_statements + explicit transaction),
not ``Connection.executescript`` (which can commit the open transaction).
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
    """Mirror ``api.db.migrate`` statement/transaction handling up to ``last_version``."""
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


def _seed_patient(conn: sqlite3.Connection) -> int:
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


def _seed_sms_samples(conn: sqlite3.Connection, pid: int, aid: int) -> None:
    samples = [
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


def _snapshot_sms(conn: sqlite3.Connection) -> list[dict]:
    return [
        dict(r) for r in conn.execute(f"SELECT {SMS_SNAPSHOT_COLS} FROM sms_messages ORDER BY id")
    ]


def _table_names(conn: sqlite3.Connection) -> set[str]:
    return {
        r["name"]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }


def _prepare_db_through_0021_with_sms(db_path: Path) -> tuple[list[dict], set[str], set[str]]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        _apply_through_migrate_path(conn, "0021")
        versions = {r["version"] for r in conn.execute("SELECT version FROM schema_migrations")}
        assert {"0020", "0021"} <= versions
        assert "0022" not in versions

        pid = _seed_patient(conn)
        aid = _seed_appointment(conn, pid)
        _seed_sms_samples(conn, pid, aid)
        before = _snapshot_sms(conn)
        assert len(before) == 4
        tables = _table_names(conn)
        cost_cols = {r["name"] for r in conn.execute("PRAGMA table_info(cost_events)").fetchall()}
        return before, tables, cost_cols
    finally:
        conn.close()


def test_0022_preserves_all_sms_rows_and_fields_via_migrate(tmp_path: Path):
    db_path = tmp_path / "mig-0022-preserve.sqlite"
    before, _tables_before, cost_cols_before = _prepare_db_through_0021_with_sms(db_path)
    assert "reference" not in cost_cols_before

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        patients_before = conn.execute("SELECT COUNT(*) AS c FROM patients").fetchone()["c"]
        appts_before = conn.execute("SELECT COUNT(*) AS c FROM appointments").fetchone()["c"]

        applied = db.migrate(conn)
        assert any(name.startswith("0022_") for name in applied)

        after = _snapshot_sms(conn)
        assert len(after) == len(before)
        assert after == before  # full row content, not merely counts

        assert conn.execute("SELECT COUNT(*) AS c FROM patients").fetchone()["c"] == patients_before
        assert (
            conn.execute("SELECT COUNT(*) AS c FROM appointments").fetchone()["c"] == appts_before
        )
        assert "0022" in {
            r["version"] for r in conn.execute("SELECT version FROM schema_migrations")
        }
        assert "sms_messages_new" not in _table_names(conn)

        cols_cost = {r["name"] for r in conn.execute("PRAGMA table_info(cost_events)").fetchall()}
        assert "reference" in cols_cost
        idx = {
            r["name"]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert "idx_cost_resource_reference" in idx
        assert "idx_sms_admin_appointment_live_unique" in idx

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


def test_0022_mid_migration_failure_rolls_back_and_keeps_sms(tmp_path: Path, monkeypatch):
    """Fail after copying into sms_messages_new; migrate must roll back fully."""
    db_path = tmp_path / "mig-0022-rollback.sqlite"
    before, tables_before, cost_cols_before = _prepare_db_through_0021_with_sms(db_path)
    assert "reference" not in cost_cols_before
    assert "sms_messages_new" not in tables_before

    real_split = db.split_statements

    def split_with_mid_failure(body: str) -> list[str]:
        stmts = real_split(body)
        if "sms_messages_new" not in body:
            return stmts
        out: list[str] = []
        for stmt in stmts:
            out.append(stmt)
            # After rows are copied into the rebuild table, fail before DROP.
            if stmt.lstrip().upper().startswith("INSERT INTO SMS_MESSAGES_NEW"):
                out.append("SELECT * FROM __rc2_mid_migration_boom__")
        return out

    monkeypatch.setattr(db, "split_statements", split_with_mid_failure)

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        with pytest.raises(sqlite3.OperationalError, match="__rc2_mid_migration_boom__"):
            db.migrate(conn)

        versions = {r["version"] for r in conn.execute("SELECT version FROM schema_migrations")}
        assert "0022" not in versions

        after = _snapshot_sms(conn)
        assert after == before
        assert "sms_messages" in _table_names(conn)
        assert "sms_messages_new" not in _table_names(conn)

        cost_cols = {r["name"] for r in conn.execute("PRAGMA table_info(cost_events)").fetchall()}
        assert "reference" not in cost_cols
        assert cost_cols == cost_cols_before
    finally:
        conn.close()


def test_0022_via_api_db_only_allowlist_stops_before_future_migrations(tmp_path: Path):
    """RC-2 allowlist keeps Production at 0018..0022 / EXPECTED_MIG_COUNT=22.

    With later files (0023+) still pending in the tree, ``--only`` must fail closed
    (same guard as Production pin). After a STAGE-style strip of those futures,
    allowlist applies exactly through 0022 and never records them.
    """
    import os
    import subprocess
    import sys

    db_path = tmp_path / "pin-allowlist-0022.sqlite"
    seed_conn = sqlite3.connect(str(db_path))
    try:
        _apply_through_migrate_path(seed_conn, "0017")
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
    allowlist = "0018,0019,0020,0021,0022"
    future_globs = sorted((ROOT / "migrations").glob("002[3-9]_*.sql"))
    assert future_globs, "expected migrations beyond 0022 in the tree"

    # Later migrations present + pending → refuse; apply nothing (Production pin fail-closed).
    blocked = subprocess.run(
        [sys.executable, "-m", "api.db", "--only", allowlist],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert blocked.returncode != 0
    blocked_out = blocked.stderr + blocked.stdout
    assert "outside allowlist" in blocked_out
    assert "0023" in blocked_out
    seed_check = sqlite3.connect(str(db_path))
    try:
        assert seed_check.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0] == 17
    finally:
        seed_check.close()

    # Simulate pin STAGE strip: park every migration after 0022.
    parked: list[tuple[Path, Path]] = []
    for src in future_globs:
        dest = tmp_path / src.name
        src.rename(dest)
        parked.append((src, dest))
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "api.db", "--only", allowlist],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert "0022" in proc.stdout
        assert "0023" not in proc.stdout
        assert "0024" not in proc.stdout

        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        try:
            versions = sorted(
                r["version"] for r in conn.execute("SELECT version FROM schema_migrations")
            )
            assert versions[-1] == "0022"
            assert len(versions) == 22  # EXPECTED_MIG_COUNT
            assert "0023" not in versions
            assert "0024" not in versions
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(sms_messages)").fetchall()}
            assert "live_eligible" in cols
            status_check = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='sms_messages'"
            ).fetchone()["sql"]
            assert "uncertain" in status_check
        finally:
            conn.close()
    finally:
        for src, dest in parked:
            dest.rename(src)
            assert src.is_file()
