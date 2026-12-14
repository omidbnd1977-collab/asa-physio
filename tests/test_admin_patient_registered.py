"""Admin SMS on portal registration — mock HTTP only, never SMS.ir."""

from __future__ import annotations

import httpx
import pytest

from api import notify, repo, sms
from api.config import settings
from api.policies import SYSTEM
from tests.test_portal import NID_A, NID_B, nid, reg_form


def _bulk_ok() -> httpx.Response:
    return httpx.Response(
        200,
        json={"status": 1, "message": "ok", "data": {"messageIds": [91001]}},
        request=httpx.Request("POST", "https://api.sms.ir/v1/send/bulk"),
    )


class TestBodyAndCeiling:
    def test_body_has_name_and_code_not_phone_or_nid(self):
        text = sms.body_admin_patient_registered("سارا کریمی", "abcdef123456")
        assert text == (
            "ثبت‌نام جدید در آسا فیزیو\n"
            "نام و نام خانوادگی: سارا کریمی\n"
            "کد پیگیری: abcdef123456"
        )
        assert "09" not in text
        assert "کد ملی" not in text
        assert "MRI" not in text.upper()

    def test_kind_in_hard_ceiling_not_patient_welcome(self):
        assert "admin_patient_registered" in sms.SMSIR_HARD_ALLOWED_KINDS
        assert "registered" not in sms.SMSIR_HARD_ALLOWED_KINDS
        assert "admin_patient_registered" in sms.ADMIN_SMS_KINDS


class TestAllowlistAndDestination:
    def test_empty_allowlist_file_sink_no_http(self, monkeypatch, tmp_path):
        monkeypatch.setattr(settings, "SMS_PROVIDER", "smsir")
        monkeypatch.setattr(settings, "SMS_IR_ALLOWED_KINDS", "")
        monkeypatch.setattr(settings, "ADMIN_NOTIFICATION_PHONE", "09127776655")
        monkeypatch.setattr(settings, "SMS_API_KEY", "test-key-not-real")
        monkeypatch.setattr(settings, "SMS_SENDER", "3000000000")
        monkeypatch.setattr(settings, "SMS_FILE", tmp_path / "sms-out.txt")
        calls: list[str] = []
        monkeypatch.setattr(sms.httpx, "post", lambda *a, **k: calls.append(a[0]) or _bulk_ok())

        pid = repo.insert(
            SYSTEM,
            "patients",
            {
                "public_id": "patadmreg001",
                "full_name": "بیمار تست",
                "phone": "09121112233",
                "national_id": "0499370899",
                "birth_date": "1991-07-25",
                "birth_jalali": "1370/05/03",
                "sms_service_consent": 0,
            },
        )
        mid = sms.ensure_admin_patient_registered(
            "09127776655",
            sms.body_admin_patient_registered("بیمار تست", "patadmreg001"),
            pid,
        )
        assert sms.deliver(mid) is False
        assert calls == []
        row = repo.select(SYSTEM, "sms_messages", where="id = ?", params=[mid], limit=1)[0]
        assert row["kind"] == "admin_patient_registered"
        assert row["status"] == "logged"
        assert row["provider"] == "file"

    def test_allowlisted_uses_bulk_not_verify(self, monkeypatch):
        monkeypatch.setattr(settings, "SMS_PROVIDER", "smsir")
        monkeypatch.setattr(settings, "SMS_IR_ALLOWED_KINDS", "admin_patient_registered")
        monkeypatch.setattr(settings, "ADMIN_NOTIFICATION_PHONE", "09127776655")
        monkeypatch.setattr(settings, "SMS_API_KEY", "test-key-not-real")
        monkeypatch.setattr(settings, "SMS_SENDER", "3000000000")
        captured: dict = {}

        def fake_post(url, **kwargs):
            captured["url"] = url
            captured["json"] = kwargs.get("json")
            return _bulk_ok()

        monkeypatch.setattr(sms.httpx, "post", fake_post)
        pid = repo.insert(
            SYSTEM,
            "patients",
            {
                "public_id": "patadmreg002",
                "full_name": "بیمار تست",
                "phone": "09121112233",
                "national_id": "1234567891",
                "birth_date": "1991-07-25",
                "birth_jalali": "1370/05/03",
                "sms_service_consent": 0,
            },
        )
        mid, ok = notify.alert_new_patient(
            full_name="بیمار تست",
            public_id="patadmreg002",
            patient_id=pid,
            patient_phone="09121112233",
        )
        assert ok is True and mid
        assert captured["url"] == "https://api.sms.ir/v1/send/bulk"
        text = captured["json"]["messageText"]
        assert "بیمار تست" in text
        assert "patadmreg002" in text
        assert "09121112233" not in text
        assert captured["json"]["mobiles"] == ["09127776655"]

    def test_rejects_non_admin_destination(self, monkeypatch):
        monkeypatch.setattr(settings, "SMS_IR_ALLOWED_KINDS", "admin_patient_registered")
        monkeypatch.setattr(settings, "ADMIN_NOTIFICATION_PHONE", "09127776655")
        with pytest.raises(RuntimeError, match="not ADMIN_NOTIFICATION_PHONE"):
            sms.send_smsir_for_message(
                {
                    "kind": "admin_patient_registered",
                    "phone": "09121112233",
                    "body": "x",
                    "patient_id": None,
                    "live_eligible": 1,
                }
            )

    def test_ensure_is_idempotent(self, monkeypatch):
        monkeypatch.setattr(settings, "ADMIN_NOTIFICATION_PHONE", "09127776655")
        pid = repo.insert(
            SYSTEM,
            "patients",
            {
                "public_id": "patadmreg003",
                "full_name": "بیمار تست",
                "phone": "09121112233",
                "national_id": "0499370890",
                "birth_date": "1991-07-25",
                "birth_jalali": "1370/05/03",
            },
        )
        a = sms.ensure_admin_patient_registered("09127776655", "ثبت‌نام جدید در آسا فیزیو\nنام", pid)
        b = sms.ensure_admin_patient_registered("09127776655", "ثبت‌نام جدید در آسا فیزیو\nنام", pid)
        assert a == b
        rows = repo.select(
            SYSTEM,
            "sms_messages",
            where="patient_id = ? AND kind = 'admin_patient_registered'",
            params=[pid],
        )
        assert len(rows) == 1


class TestPortalOnly:
    def test_portal_register_queues_one_admin_sms(self, client, monkeypatch):
        monkeypatch.setattr(settings, "ADMIN_NOTIFICATION_PHONE", "09127776655")
        r = client.post("/api/portal/register", data=reg_form())
        assert r.status_code == 201, r.text
        rows = repo.select(SYSTEM, "sms_messages", where="kind = 'admin_patient_registered'")
        assert len(rows) == 1
        assert rows[0]["phone"] == "09127776655"
        assert "سارا کریمی" in rows[0]["body"]
        assert r.json()["patient"]["public_id"] in rows[0]["body"]
        assert "0912" not in rows[0]["body"]
        assert NID_A not in rows[0]["body"]

    def test_duplicate_register_does_not_add_sms(self, client, monkeypatch):
        monkeypatch.setattr(settings, "ADMIN_NOTIFICATION_PHONE", "09127776655")
        assert client.post("/api/portal/register", data=reg_form()).status_code == 201
        assert client.post("/api/portal/register", data=reg_form(phone="09120000000")).status_code == 409
        rows = repo.select(SYSTEM, "sms_messages", where="kind = 'admin_patient_registered'")
        assert len(rows) == 1

    def test_login_does_not_queue_admin_registration_sms(self, client, monkeypatch):
        monkeypatch.setattr(settings, "ADMIN_NOTIFICATION_PHONE", "09127776655")
        assert client.post("/api/portal/register", data=reg_form()).status_code == 201
        before = repo.count(SYSTEM, "sms_messages")
        r = client.post(
            "/api/portal/login",
            json={"national_id": NID_A, "birth_date": "1370/05/03"},
        )
        assert r.status_code == 200, r.text
        admin_rows = repo.select(SYSTEM, "sms_messages", where="kind = 'admin_patient_registered'")
        assert len(admin_rows) == 1
        assert repo.count(SYSTEM, "sms_messages") == before

    def test_staff_create_does_not_queue(self, owner_client, monkeypatch):
        monkeypatch.setattr(settings, "ADMIN_NOTIFICATION_PHONE", "09127776655")
        r = owner_client.post(
            "/api/admin/patients",
            json={
                "full_name": "منشی ساخته",
                "national_id": nid(42237089),
                "birth_date": "1370/05/03",
                "phone": "09123334455",
            },
        )
        assert r.status_code == 201, r.text
        rows = repo.select(SYSTEM, "sms_messages", where="kind = 'admin_patient_registered'")
        assert rows == []

    def test_sms_failure_does_not_fail_register(self, client, monkeypatch):
        monkeypatch.setattr(settings, "ADMIN_NOTIFICATION_PHONE", "09127776655")

        def boom(*args, **kwargs):
            raise RuntimeError("forced notify failure")

        monkeypatch.setattr(sms, "ensure_admin_patient_registered", boom)
        r = client.post("/api/portal/register", data=reg_form(national_id=NID_B))
        assert r.status_code == 201, r.text
        assert r.json()["ok"] is True
        assert repo.count(SYSTEM, "patients") == 1
