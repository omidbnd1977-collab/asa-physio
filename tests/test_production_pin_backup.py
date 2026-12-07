"""Pin-deploy backup acceptance: new asa-<stamp> bundles only (local, no Production)."""

from __future__ import annotations

import gzip
import json
import sqlite3
from pathlib import Path

import pytest

from api import db
from ops.backup_core import BackupError, create_backup, verify_bundle
from ops.production_pin_guards import (
    assert_backup_db_counts,
    select_latest_ok_backup_bundle,
)

ROOT = Path(__file__).resolve().parents[1]
DEPLOY_SH = ROOT / "ops" / "deploy_production_pin.sh"


def _seed_db(path: Path) -> None:
    """Minimal stub schema for pin-backup helpers (table name matches production)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE schema_migrations(version TEXT PRIMARY KEY);
            INSERT INTO schema_migrations(version) VALUES ('0017');
            CREATE TABLE patients(
              id INTEGER PRIMARY KEY,
              public_id TEXT,
              national_id TEXT,
              full_name TEXT,
              phone TEXT
            );
            CREATE TABLE appointments(
              id INTEGER PRIMARY KEY,
              public_id TEXT,
              patient_id INTEGER,
              status TEXT,
              slot_date TEXT,
              slot_time TEXT
            );
            CREATE TABLE treatment_sessions(
              id INTEGER PRIMARY KEY,
              public_id TEXT,
              patient_id INTEGER,
              session_date TEXT
            );
            INSERT INTO patients VALUES (1,'p1','001','بیمار آزمایشی','09120000000');
            INSERT INTO appointments VALUES (1,'a1',1,'booked','2026-11-26','16:00');
            INSERT INTO treatment_sessions VALUES (1,'ts00000001',1,'2026-11-26');
            """
        )
        conn.commit()
    finally:
        conn.close()


def _seed_uploads(upload_dir: Path) -> None:
    upload_dir.mkdir(parents=True, exist_ok=True)
    (upload_dir / "f.jpg").write_bytes(b"\xff\xd8\xff\xe0fake")


def _live_count(db_path: Path, table: str) -> int:
    """Same shape as deploy_production_pin.sh count_sql (live DB path)."""
    conn = sqlite3.connect(str(db_path))
    try:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    finally:
        conn.close()


def test_select_latest_ok_bundle_prefers_newest_complete(tmp_path: Path):
    db_path = tmp_path / "asa.db"
    uploads = tmp_path / "uploads"
    bak = tmp_path / "backups"
    _seed_db(db_path)
    _seed_uploads(uploads)
    older = create_backup(db_path=db_path, upload_dir=uploads, backup_dir=bak, keep=5)
    # Distinct stamp dirs (second-resolution UTC stamp can collide in fast tests).
    older_renamed = bak / "asa-20200101T000000Z"
    older.bundle_dir.rename(older_renamed)
    (older_renamed / "OK").write_text("ok\n", encoding="utf-8")
    newer = create_backup(db_path=db_path, upload_dir=uploads, backup_dir=bak, keep=5)
    # Legacy file must be ignored.
    (bak / "asa-legacy.db.gz").write_bytes(b"not-a-bundle")
    chosen = select_latest_ok_backup_bundle(bak)
    assert chosen == newer.bundle_dir
    assert chosen != older_renamed
    man = verify_bundle(chosen)
    assert man["status"] == "ok"
    assert man["database"]["integrity"] == "ok"


def test_select_backup_rejects_incomplete_without_ok(tmp_path: Path):
    bak = tmp_path / "backups"
    incomplete = bak / "asa-20260101T000000Z"
    incomplete.mkdir(parents=True)
    (incomplete / "manifest.json").write_text(
        json.dumps({"status": "ok", "format": 2}), encoding="utf-8"
    )
    (incomplete / "database.sqlite.gz").write_bytes(b"x")
    with pytest.raises(FileNotFoundError, match="no complete OK backup bundle"):
        select_latest_ok_backup_bundle(bak)


def test_verify_rejects_invalid_database_sha(tmp_path: Path):
    db_path = tmp_path / "asa.db"
    uploads = tmp_path / "uploads"
    bak = tmp_path / "backups"
    _seed_db(db_path)
    _seed_uploads(uploads)
    result = create_backup(db_path=db_path, upload_dir=uploads, backup_dir=bak, keep=5)
    man_path = result.bundle_dir / "manifest.json"
    man = json.loads(man_path.read_text(encoding="utf-8"))
    man["database"]["sha256"] = "0" * 64
    man_path.write_text(json.dumps(man, indent=2) + "\n", encoding="utf-8")
    with pytest.raises(BackupError, match="sha256"):
        verify_bundle(result.bundle_dir)


def test_verify_rejects_missing_ok_marker(tmp_path: Path):
    db_path = tmp_path / "asa.db"
    uploads = tmp_path / "uploads"
    bak = tmp_path / "backups"
    _seed_db(db_path)
    _seed_uploads(uploads)
    result = create_backup(db_path=db_path, upload_dir=uploads, backup_dir=bak, keep=5)
    (result.bundle_dir / "OK").unlink()
    with pytest.raises(BackupError, match="missing OK marker"):
        verify_bundle(result.bundle_dir)


def test_assert_backup_counts_match_live_precounts(tmp_path: Path):
    db_path = tmp_path / "asa.db"
    uploads = tmp_path / "uploads"
    bak = tmp_path / "backups"
    _seed_db(db_path)
    _seed_uploads(uploads)
    result = create_backup(db_path=db_path, upload_dir=uploads, backup_dir=bak, keep=5)
    verify_bundle(result.bundle_dir)
    assert_backup_db_counts(
        result.bundle_dir,
        patients=1,
        appointments=1,
        treatment_sessions=1,
        schema_migrations=1,
    )


def test_assert_backup_counts_fail_on_mismatch(tmp_path: Path):
    db_path = tmp_path / "asa.db"
    uploads = tmp_path / "uploads"
    bak = tmp_path / "backups"
    _seed_db(db_path)
    _seed_uploads(uploads)
    result = create_backup(db_path=db_path, upload_dir=uploads, backup_dir=bak, keep=5)
    with pytest.raises(RuntimeError, match="backup counts mismatch"):
        assert_backup_db_counts(
            result.bundle_dir,
            patients=99,
            appointments=1,
            treatment_sessions=1,
            schema_migrations=1,
        )


def test_assert_backup_counts_real_schema_treatment_sessions(tmp_path: Path):
    """Live + backup pin counts use treatment_sessions from real migrations (0005).

    Proves assert_backup_db_counts works against project schema and does not raise
    ``no such table: sessions`` (the old wrong clinical table name).
    """
    db_path = tmp_path / "asa-real.db"
    uploads = tmp_path / "uploads"
    bak = tmp_path / "backups"
    uploads.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        applied = db.migrate(conn)
        assert any(name.startswith("0005_") for name in applied) or "treatment_sessions" in {
            r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        tables = {
            r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "treatment_sessions" in tables
        # Auth staff sessions may exist; pin must still count clinical treatment_sessions.
        assert "sessions" in tables

        conn.execute(
            "INSERT INTO patients("
            "public_id, national_id, full_name, birth_date, birth_jalali, phone"
            ") VALUES ("
            "'pat000000001', '0499370899', 'بیمار تست', '1990-01-01', '1368/10/11', '09121112233')"
        )
        pid = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO appointments("
            "public_id, patient_id, slot_date, slot_time, cabin, status, note"
            ") VALUES ("
            "'appt000001', ?, '2099-01-15', '16:00', 1, 'booked', 'seed')",
            (pid,),
        )
        aid = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        for i, day in enumerate(("2099-01-15", "2099-01-22"), start=1):
            conn.execute(
                "INSERT INTO treatment_sessions("
                "public_id, patient_id, appointment_id, session_date, findings, plan"
                ") VALUES (?, ?, ?, ?, '', '')",
                (f"ts{i:08d}", pid, aid if i == 1 else None, day),
            )
        # One auth session so COUNT(sessions) ≠ COUNT(treatment_sessions).
        conn.execute(
            "INSERT INTO admin_users(username, password_hash, role) VALUES ("
            "'pin_owner', 'x' || printf('%020d', 1), 'owner')"
        )
        uid = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO sessions(id, user_id, expires_at) VALUES (?, ?, '2099-01-01T00:00:00Z')",
            ("a" * 64, uid),
        )
        conn.commit()

        live_patients = int(conn.execute("SELECT COUNT(*) FROM patients").fetchone()[0])
        live_appts = int(conn.execute("SELECT COUNT(*) FROM appointments").fetchone()[0])
        live_ts = int(conn.execute("SELECT COUNT(*) FROM treatment_sessions").fetchone()[0])
        live_mig = int(conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0])
        live_auth = int(conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0])
    finally:
        conn.close()

    assert live_ts == 2
    assert live_auth == 1
    assert live_auth != live_ts

    # Live path (deploy script count_sql shape).
    assert _live_count(db_path, "patients") == live_patients
    assert _live_count(db_path, "appointments") == live_appts
    assert _live_count(db_path, "treatment_sessions") == live_ts
    assert _live_count(db_path, "schema_migrations") == live_mig

    result = create_backup(db_path=db_path, upload_dir=uploads, backup_dir=bak, keep=5)
    verify_bundle(result.bundle_dir)

    # Backup path: must query treatment_sessions — no OperationalError for sessions.
    assert_backup_db_counts(
        result.bundle_dir,
        patients=live_patients,
        appointments=live_appts,
        treatment_sessions=live_ts,
        schema_migrations=live_mig,
    )

    # Gunzip and prove clinical table is present; old wrong name is not the clinical count.
    with gzip.open(result.bundle_dir / "database.sqlite.gz", "rb") as src:
        raw = src.read()
    check = tmp_path / "backup-check.sqlite"
    check.write_bytes(raw)
    c2 = sqlite3.connect(str(check))
    try:
        assert c2.execute("SELECT COUNT(*) FROM treatment_sessions").fetchone()[0] == live_ts
        with pytest.raises(sqlite3.OperationalError, match="no such table: clinical_sessions"):
            c2.execute("SELECT COUNT(*) FROM clinical_sessions").fetchone()
        # Passing auth session count as treatment_sessions must fail closed.
    finally:
        c2.close()

    with pytest.raises(RuntimeError, match="backup counts mismatch"):
        assert_backup_db_counts(
            result.bundle_dir,
            patients=live_patients,
            appointments=live_appts,
            treatment_sessions=live_auth,  # wrong table's count
            schema_migrations=live_mig,
        )


def test_backup_keep_zero_does_not_delete_prior_bundles(tmp_path: Path):
    """Pin deploy uses BACKUP_KEEP=0 so retention must not remove existing OK bundles."""
    db_path = tmp_path / "asa.db"
    uploads = tmp_path / "uploads"
    bak = tmp_path / "backups"
    _seed_db(db_path)
    _seed_uploads(uploads)
    first = create_backup(db_path=db_path, upload_dir=uploads, backup_dir=bak, keep=5)
    preserved = bak / "asa-20190101T000000Z"
    first.bundle_dir.rename(preserved)
    (preserved / "OK").write_text("ok\n", encoding="utf-8")
    # keep=0 must retain prior OK bundles (pin deploy contract).
    second = create_backup(db_path=db_path, upload_dir=uploads, backup_dir=bak, keep=0)
    assert preserved.is_dir()
    assert (preserved / "OK").is_file()
    assert second.bundle_dir.is_dir()
    assert (second.bundle_dir / "OK").is_file()
    remaining = sorted(p.name for p in bak.iterdir() if p.is_dir() and p.name.startswith("asa-"))
    assert preserved.name in remaining
    assert second.bundle_dir.name in remaining


def test_deploy_script_disables_backup_retention_prune():
    text = DEPLOY_SH.read_text(encoding="utf-8")
    assert "BACKUP_KEEP=0 ops/backup.sh" in text
    assert 'count_sql "$DB_PATH" treatment_sessions' in text
    assert 'count_sql "$DB_PATH" sessions' not in text
    assert "--treatment-sessions" in text
    assert "treatment_sessions count changed" in text
