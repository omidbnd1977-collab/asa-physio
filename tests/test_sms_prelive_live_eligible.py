"""Pre-activation sms_messages freeze via live_eligible (mock HTTP only)."""

from __future__ import annotations

import datetime as dt
import sqlite3
from pathlib import Path

import httpx
import pytest

from api import repo, sms
from api.config import settings
from api.jalali import now_tehran
from api.policies import SYSTEM

_OPS_ALLOW = "admin_appointment,booked,confirm_request,cancelled,rescheduled"
ROOT = Path(__file__).resolve().parents[1]


def _verify_ok() -> httpx.Response:
    return httpx.Response(
        200,
        json={"status": 1, "message": "ok", "data": {"messageId": 77, "cost": 1.0}},
        request=httpx.Request("POST", "https://api.sms.ir/v1/send/verify"),
    )


def _bulk_ok() -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "status": 1,
            "message": "ok",
            "data": {"messageIds": [88], "cost": 1.0},
        },
        request=httpx.Request("POST", "https://api.sms.ir/v1/send/bulk"),
    )


def _insert_patient(*, phone: str = "09121112233", consent: int = 1) -> int:
    now = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return repo.insert(
        SYSTEM,
        "patients",
        {
            "public_id": f"patlive0{phone[-4:]}",  # length 12
            "full_name": "بیمار تست",
            "phone": phone,
            "national_id": f"48{phone[-8:]}",
            "birth_date": "1990-01-01",
            "birth_jalali": "1368/10/11",
            "sms_service_consent": consent,
            "created_at": now,
            "updated_at": now,
        },
    )


def _insert_appt(patient_id: int) -> int:
    day = (now_tehran().date() + dt.timedelta(days=3)).isoformat()
    now = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return repo.insert(
        SYSTEM,
        "appointments",
        {
            "public_id": "LV12CD34EF",
            "patient_id": patient_id,
            "slot_date": day,
            "slot_time": "11:00",
            "cabin": 1,
            "status": "booked",
            "kind": "first",
            "attendance": "unknown",
            "created_at": now,
            "updated_at": now,
        },
    )


def _snapshot_row(mid: int) -> dict:
    row = repo.select(SYSTEM, "sms_messages", where="id = ?", params=[mid], limit=1)[0]
    return {
        "status": row["status"],
        "attempts": row["attempts"],
        "last_error": row["last_error"],
        "provider": row["provider"],
        "sent_at": row["sent_at"],
        "live_eligible": row["live_eligible"],
        "updated_at": row["updated_at"],
        # Fingerprint only — never assert on body/phone content in freeze tests.
        "kind": row["kind"],
        "has_body": bool(row.get("body")),
    }


def _arm_smsir(monkeypatch) -> list[str]:
    monkeypatch.setattr(settings, "SMS_PROVIDER", "smsir")
    monkeypatch.setattr(settings, "SMS_IR_ALLOWED_KINDS", _OPS_ALLOW)
    monkeypatch.setattr(settings, "SMS_API_KEY", "panel-key")
    monkeypatch.setattr(settings, "SMS_SENDER", "300000000000")
    monkeypatch.setattr(settings, "ADMIN_NOTIFICATION_PHONE", "09127776655")
    calls: list[str] = []

    def fake_post(url, **kwargs):
        calls.append(url)
        payload = kwargs.get("json") or {}
        if "templateId" in payload or "mobile" in payload:
            return _verify_ok()
        return _bulk_ok()

    monkeypatch.setattr(sms.httpx, "post", fake_post)
    return calls


class TestPreliveLiveEligibleFreeze:
    def test_old_failed_row_not_sent_via_deliver_or_retry(self, monkeypatch):
        calls = _arm_smsir(monkeypatch)
        pid = _insert_patient(consent=1)
        aid = _insert_appt(pid)
        now = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        mid = repo.insert(
            SYSTEM,
            "sms_messages",
            {
                "patient_id": pid,
                "appointment_id": aid,
                "phone": "09121112233",
                "kind": "booked",
                "body": "frozen-prelive-body",
                "status": "failed",
                "provider": "webhook",
                "attempts": 2,
                "last_error": "prior failure",
                "live_eligible": 0,
                "created_at": now,
                "updated_at": now,
            },
        )
        before = _snapshot_row(mid)

        assert sms.deliver(mid) is False
        out = sms.retry_failed(limit=20)
        assert out["retried"] == 0
        assert out["sent"] == 0
        assert calls == []
        assert _snapshot_row(mid) == before

    def test_old_admin_failed_row_not_sent(self, monkeypatch):
        calls = _arm_smsir(monkeypatch)
        pid = _insert_patient()
        aid = _insert_appt(pid)
        now = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        mid = repo.insert(
            SYSTEM,
            "sms_messages",
            {
                "patient_id": None,
                "appointment_id": aid,
                "phone": "09127776655",
                "kind": "admin_appointment",
                "body": "admin-frozen-body",
                "status": "failed",
                "provider": "webhook",
                "attempts": 1,
                "last_error": "old",
                "live_eligible": 0,
                "created_at": now,
                "updated_at": now,
            },
        )
        before = _snapshot_row(mid)
        assert sms.deliver(mid) is False
        assert sms.retry_failed(limit=5)["retried"] == 0
        assert calls == []
        assert _snapshot_row(mid) == before

    def test_send_smsir_for_message_blocks_ineligible_row(self, monkeypatch):
        calls = _arm_smsir(monkeypatch)
        with pytest.raises(RuntimeError, match="not live_eligible"):
            sms.send_smsir_for_message(
                {
                    "kind": "booked",
                    "phone": "09121112233",
                    "body": "x",
                    "patient_id": None,
                    "appointment_id": None,
                    "live_eligible": 0,
                }
            )
        with pytest.raises(RuntimeError, match="not live_eligible"):
            sms.send_smsir_for_message(
                {
                    "kind": "admin_appointment",
                    "phone": "09127776655",
                    "body": "x",
                    "patient_id": None,
                    "appointment_id": None,
                    # missing key ⇒ fail-closed
                }
            )
        assert calls == []

    def test_claim_for_send_skips_ineligible(self, monkeypatch):
        _arm_smsir(monkeypatch)
        pid = _insert_patient()
        now = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        mid = repo.insert(
            SYSTEM,
            "sms_messages",
            {
                "patient_id": pid,
                "appointment_id": None,
                "phone": "09121112233",
                "kind": "booked",
                "body": "claim-frozen",
                "status": "pending",
                "provider": "smsir",
                "attempts": 0,
                "last_error": "",
                "live_eligible": 0,
                "created_at": now,
                "updated_at": now,
            },
        )
        before = _snapshot_row(mid)
        assert sms.claim_for_send(mid) is None
        assert _snapshot_row(mid) == before

    def test_new_queue_row_is_live_eligible_and_can_send(self, monkeypatch):
        calls = _arm_smsir(monkeypatch)
        pid = _insert_patient(consent=1)
        aid = _insert_appt(pid)
        mid, ok = sms.send_now(
            "09121112233",
            "new booked body",
            "booked",
            patient_id=pid,
            appointment_id=aid,
        )
        assert mid and ok is True
        assert calls  # mocked SMS.ir reached
        row = repo.select(SYSTEM, "sms_messages", where="id = ?", params=[mid], limit=1)[0]
        assert row["live_eligible"] == 1
        assert row["status"] == "sent"

    def test_new_admin_ensure_is_live_eligible_and_can_send(self, monkeypatch):
        calls = _arm_smsir(monkeypatch)
        pid = _insert_patient()
        aid = _insert_appt(pid)
        mid = sms.ensure_admin_appointment("09127776655", "admin new", aid)
        assert sms.deliver(mid) is True
        assert calls
        row = repo.select(SYSTEM, "sms_messages", where="id = ?", params=[mid], limit=1)[0]
        assert row["live_eligible"] == 1
        assert row["status"] == "sent"

    def test_direct_send_smsir_still_uses_allowlist_only(self, monkeypatch):
        """Direct (non-row) sends are not gated by live_eligible."""
        calls = _arm_smsir(monkeypatch)
        sms.send_smsir(
            "09127776655",
            "direct admin text",
            kind="admin_appointment",
            appointment_id=None,
            patient_id=None,
        )
        assert len(calls) == 1


class TestAdminEnsureBesideFrozenRow:
    def test_ensure_creates_eligible_beside_frozen_and_only_new_sends(self, monkeypatch):
        calls = _arm_smsir(monkeypatch)
        pid = _insert_patient()
        aid = _insert_appt(pid)
        now = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        frozen_id = repo.insert(
            SYSTEM,
            "sms_messages",
            {
                "patient_id": None,
                "appointment_id": aid,
                "phone": "09127776655",
                "kind": "admin_appointment",
                "body": "frozen-admin-body",
                "status": "failed",
                "provider": "webhook",
                "attempts": 2,
                "last_error": "old-admin",
                "live_eligible": 0,
                "created_at": now,
                "updated_at": now,
            },
        )
        frozen_before = _snapshot_row(frozen_id)

        live_id = sms.ensure_admin_appointment("09127776655", "admin after go-live", aid)
        assert live_id != frozen_id
        live_row = repo.select(SYSTEM, "sms_messages", where="id = ?", params=[live_id], limit=1)[0]
        assert live_row["live_eligible"] == 1
        assert live_row["status"] == "pending"

        assert sms.deliver(live_id) is True
        assert calls  # only the new row reached mock SMS.ir
        assert _snapshot_row(frozen_id) == frozen_before
        assert sms.deliver(frozen_id) is False
        assert _snapshot_row(frozen_id) == frozen_before

        again = sms.ensure_admin_appointment("09127776655", "admin after go-live again", aid)
        assert again == live_id
        calls.clear()
        assert sms.deliver(again) is True  # already sent → True, no new HTTP
        assert calls == []

        rows = repo.select(
            SYSTEM,
            "sms_messages",
            where="appointment_id = ? AND kind = 'admin_appointment'",
            params=[aid],
        )
        assert len(rows) == 2
        assert {r["live_eligible"] for r in rows} == {0, 1}

    def test_retry_skips_frozen_but_retries_eligible_failed(self, monkeypatch):
        calls = _arm_smsir(monkeypatch)
        pid = _insert_patient()
        aid = _insert_appt(pid)
        now = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        frozen_id = repo.insert(
            SYSTEM,
            "sms_messages",
            {
                "patient_id": None,
                "appointment_id": aid,
                "phone": "09127776655",
                "kind": "admin_appointment",
                "body": "frozen-retry",
                "status": "failed",
                "provider": "webhook",
                "attempts": 1,
                "last_error": "old",
                "live_eligible": 0,
                "created_at": now,
                "updated_at": now,
            },
        )
        frozen_before = _snapshot_row(frozen_id)
        live_id = sms.ensure_admin_appointment("09127776655", "eligible fail then retry", aid)
        repo.update(
            SYSTEM,
            "sms_messages",
            {
                "status": "failed",
                "attempts": 1,
                "last_error": "transient",
                "updated_at": now,
            },
            where="id = ?",
            params=[live_id],
        )

        out = sms.retry_failed(limit=20)
        assert out["retried"] == 1
        assert out["sent"] == 1
        assert calls  # eligible retried
        assert _snapshot_row(frozen_id) == frozen_before
        live = repo.select(SYSTEM, "sms_messages", where="id = ?", params=[live_id], limit=1)[0]
        assert live["status"] == "sent"
        assert live["live_eligible"] == 1


class TestMigration0020LiveEligible:
    def test_raw_insert_defaults_live_eligible_zero(self):
        """After 0020, omitting live_eligible yields 0 (fail-closed backlog shape)."""
        pid = _insert_patient()
        now = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        mid = repo.insert(
            SYSTEM,
            "sms_messages",
            {
                "patient_id": pid,
                "appointment_id": None,
                "phone": "09121112233",
                "kind": "booked",
                "body": "default-eligible-check",
                "status": "failed",
                "provider": "webhook",
                "attempts": 3,
                "last_error": "old",
                "created_at": now,
                "updated_at": now,
                # live_eligible intentionally omitted
            },
        )
        row = repo.select(SYSTEM, "sms_messages", where="id = ?", params=[mid], limit=1)[0]
        assert row["live_eligible"] == 0
        assert row["status"] == "failed"
        assert row["attempts"] == 3

    def test_migrate_0020_on_temp_database_only(self, tmp_path):
        """Forward-only apply of all migrations on a throwaway file (not Production)."""
        import os
        import subprocess
        import sys

        db_path = tmp_path / "migrate-prelive.sqlite"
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
            [sys.executable, "-m", "api.db"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert db_path.is_file()
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        try:
            versions = {
                r["version"]
                for r in conn.execute("SELECT version FROM schema_migrations").fetchall()
            }
            assert "0020" in versions
            assert "0021" in versions
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(sms_messages)").fetchall()}
            assert "live_eligible" in cols
            idx = {
                r["name"]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index'"
                ).fetchall()
            }
            assert "idx_sms_admin_appointment_live_unique" in idx
            assert "idx_sms_admin_appointment_unique" not in idx
        finally:
            conn.close()

    def test_migrate_0021_from_prior_unique_index_on_temp_db(self, tmp_path):
        """Apply through 0020 (old unique index), then 0021 swaps index without row rewrites."""
        import hashlib

        db_path = tmp_path / "migrate-0021.sqlite"
        src = ROOT / "migrations"
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations("
            "version TEXT PRIMARY KEY, checksum TEXT NOT NULL, "
            "applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')))"
        )
        try:
            for path in sorted(src.glob("*.sql")):
                if path.name[:4] > "0020":
                    continue
                body = path.read_text(encoding="utf-8")
                conn.executescript(body)
                conn.execute(
                    "INSERT INTO schema_migrations(version, checksum) VALUES (?, ?)",
                    (path.name[:4], hashlib.sha256(body.encode()).hexdigest()),
                )
            conn.commit()
            versions = {
                r["version"]
                for r in conn.execute("SELECT version FROM schema_migrations").fetchall()
            }
            assert {"0018", "0019", "0020"} <= versions
            idx_names = {
                r["name"]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                ).fetchall()
            }
            assert "idx_sms_admin_appointment_unique" in idx_names

            body21 = (src / "0021_sms_admin_live_unique.sql").read_text(encoding="utf-8")
            conn.executescript(body21)
            conn.execute(
                "INSERT INTO schema_migrations(version, checksum) VALUES (?, ?)",
                ("0021", hashlib.sha256(body21.encode()).hexdigest()),
            )
            conn.commit()
            idx2 = {
                r["name"]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                ).fetchall()
            }
            assert "idx_sms_admin_appointment_unique" not in idx2
            assert "idx_sms_admin_appointment_live_unique" in idx2
            assert conn.execute("SELECT COUNT(*) AS c FROM sms_messages").fetchone()["c"] == 0
        finally:
            conn.close()
