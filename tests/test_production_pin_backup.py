"""Pin-deploy backup acceptance: new asa-<stamp> bundles only (local, no Production)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from ops.backup_core import BackupError, create_backup, verify_bundle
from ops.production_pin_guards import (
    assert_backup_db_counts,
    select_latest_ok_backup_bundle,
)

ROOT = Path(__file__).resolve().parents[1]
DEPLOY_SH = ROOT / "ops" / "deploy_production_pin.sh"


def _seed_db(path: Path) -> None:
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
            CREATE TABLE sessions(
              id INTEGER PRIMARY KEY,
              token TEXT
            );
            INSERT INTO patients VALUES (1,'p1','001','بیمار آزمایشی','09120000000');
            INSERT INTO appointments VALUES (1,'a1',1,'booked','2026-11-26','16:00');
            INSERT INTO sessions VALUES (1,'tok');
            """
        )
        conn.commit()
    finally:
        conn.close()


def _seed_uploads(upload_dir: Path) -> None:
    upload_dir.mkdir(parents=True, exist_ok=True)
    (upload_dir / "f.jpg").write_bytes(b"\xff\xd8\xff\xe0fake")


def test_select_latest_ok_bundle_prefers_newest_complete(tmp_path: Path):
    db = tmp_path / "asa.db"
    uploads = tmp_path / "uploads"
    bak = tmp_path / "backups"
    _seed_db(db)
    _seed_uploads(uploads)
    older = create_backup(db_path=db, upload_dir=uploads, backup_dir=bak, keep=5)
    # Distinct stamp dirs (second-resolution UTC stamp can collide in fast tests).
    older_renamed = bak / "asa-20200101T000000Z"
    older.bundle_dir.rename(older_renamed)
    (older_renamed / "OK").write_text("ok\n", encoding="utf-8")
    newer = create_backup(db_path=db, upload_dir=uploads, backup_dir=bak, keep=5)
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
    db = tmp_path / "asa.db"
    uploads = tmp_path / "uploads"
    bak = tmp_path / "backups"
    _seed_db(db)
    _seed_uploads(uploads)
    result = create_backup(db_path=db, upload_dir=uploads, backup_dir=bak, keep=5)
    man_path = result.bundle_dir / "manifest.json"
    man = json.loads(man_path.read_text(encoding="utf-8"))
    man["database"]["sha256"] = "0" * 64
    man_path.write_text(json.dumps(man, indent=2) + "\n", encoding="utf-8")
    with pytest.raises(BackupError, match="sha256"):
        verify_bundle(result.bundle_dir)


def test_verify_rejects_missing_ok_marker(tmp_path: Path):
    db = tmp_path / "asa.db"
    uploads = tmp_path / "uploads"
    bak = tmp_path / "backups"
    _seed_db(db)
    _seed_uploads(uploads)
    result = create_backup(db_path=db, upload_dir=uploads, backup_dir=bak, keep=5)
    (result.bundle_dir / "OK").unlink()
    with pytest.raises(BackupError, match="missing OK marker"):
        verify_bundle(result.bundle_dir)


def test_assert_backup_counts_match_live_precounts(tmp_path: Path):
    db = tmp_path / "asa.db"
    uploads = tmp_path / "uploads"
    bak = tmp_path / "backups"
    _seed_db(db)
    _seed_uploads(uploads)
    result = create_backup(db_path=db, upload_dir=uploads, backup_dir=bak, keep=5)
    verify_bundle(result.bundle_dir)
    assert_backup_db_counts(
        result.bundle_dir,
        patients=1,
        appointments=1,
        sessions=1,
        schema_migrations=1,
    )


def test_assert_backup_counts_fail_on_mismatch(tmp_path: Path):
    db = tmp_path / "asa.db"
    uploads = tmp_path / "uploads"
    bak = tmp_path / "backups"
    _seed_db(db)
    _seed_uploads(uploads)
    result = create_backup(db_path=db, upload_dir=uploads, backup_dir=bak, keep=5)
    with pytest.raises(RuntimeError, match="backup counts mismatch"):
        assert_backup_db_counts(
            result.bundle_dir,
            patients=99,
            appointments=1,
            sessions=1,
            schema_migrations=1,
        )


def test_backup_keep_zero_does_not_delete_prior_bundles(tmp_path: Path):
    """Pin deploy uses BACKUP_KEEP=0 so retention must not remove existing OK bundles."""
    db = tmp_path / "asa.db"
    uploads = tmp_path / "uploads"
    bak = tmp_path / "backups"
    _seed_db(db)
    _seed_uploads(uploads)
    first = create_backup(db_path=db, upload_dir=uploads, backup_dir=bak, keep=5)
    preserved = bak / "asa-20190101T000000Z"
    first.bundle_dir.rename(preserved)
    (preserved / "OK").write_text("ok\n", encoding="utf-8")
    # keep=0 must retain prior OK bundles (pin deploy contract).
    second = create_backup(db_path=db, upload_dir=uploads, backup_dir=bak, keep=0)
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
