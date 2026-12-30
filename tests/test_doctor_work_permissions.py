"""Explicit doctor-delegated work permissions, with owner-only account/system gates."""

from __future__ import annotations

import datetime as dt
import sqlite3

from api import auth, db, reminders, repo, scheduling, sms
from api import permissions as perms
from api.jalali import TEHRAN, now_tehran
from api.policies import SYSTEM
from tests.test_admin_search import _appointment, _patient


def _create_staff(owner_client, caps, username="work_access_staff"):
    r = owner_client.post(
        "/api/admin/secretaries",
        json={
            "full_name": "منشی آزمون",
            "username": username,
            "password": "work-test-password-12",
            "permissions": list(caps),
        },
    )
    assert r.status_code == 201, r.text
    return r.json()


def _login(client, username="work_access_staff"):
    client.cookies.clear()
    r = client.post(
        "/api/admin/login", json={"username": username, "password": "work-test-password-12"}
    )
    assert r.status_code == 200, r.text
    client.headers["X-CSRF-Token"] = r.json()["csrf"]
    return client


def _owner_id():
    return repo.select(SYSTEM, "admin_users", where="username = 't_owner'")[0]["id"]


def test_all_work_checkboxes_enable_all_work_sections_but_not_owner_only(owner_client):
    sec = _create_staff(owner_client, perms.ALL)
    assert len(sec["permissions"]) == 21
    c = _login(owner_client)
    me = c.get("/api/admin/me").json()
    assert me["role"] == "staff" and set(me["permissions"]) == set(perms.ALL)
    assert not me["can_manage_secretaries"]
    for path in (
        "patients",
        "appointments",
        "closed-days",
        "catalog",
        "messages",
        "sms",
        "bookings",
        "metrics",
        "feedback",
    ):
        r = c.get(f"/api/admin/{path}")
        assert r.status_code == 200, (path, r.text)
    for path in ("secretaries", "orphan-secretaries", "orphan-patients", "ops", "costs"):
        assert c.get(f"/api/admin/{path}").status_code == 403
    assert c.post("/api/admin/breaker/close").status_code == 403
    assert (
        c.patch(f"/api/admin/secretaries/{sec['id']}", json={"permissions": []}).status_code == 403
    )


def test_no_work_permissions_no_work_sections(owner_client):
    _create_staff(owner_client, [])
    c = _login(owner_client)
    for path in (
        "patients",
        "appointments",
        "closed-days",
        "catalog",
        "messages",
        "sms",
        "bookings",
        "metrics",
        "feedback",
        "secretaries",
        "ops",
    ):
        assert c.get(f"/api/admin/{path}").status_code == 403, path


def test_update_permission_live_session_and_independent_actions(owner_client):
    pid = _patient(_owner_id(), 101234, "بیمار آزمایشی")
    code = _appointment(pid, 1, (now_tehran().date() + dt.timedelta(days=1)).isoformat())
    feedback_id = "feedback0001"
    repo.insert(
        SYSTEM,
        "feedback",
        {"public_id": feedback_id, "name": "تست", "category": "suggestion", "body": "پیام آزمایشی"},
    )
    created = _create_staff(owner_client, [perms.APPOINTMENTS_VIEW])
    from fastapi.testclient import TestClient

    from api.main import app

    with TestClient(app) as staff:
        _login(staff)
        assert (
            staff.patch(
                f"/api/admin/appointments/{code}/status", json={"status": "attended"}
            ).status_code
            == 403
        )
        assert staff.get("/api/admin/feedback").status_code == 403
        grants = [
            perms.APPOINTMENTS_VIEW,
            perms.APPOINTMENTS_STATUS,
            perms.FEEDBACK_MANAGE,
            perms.CLOSED_DAYS_MANAGE,
            perms.CATALOG_MANAGE,
        ]
        update = owner_client.patch(
            f"/api/admin/secretaries/{created['id']}", json={"permissions": grants}
        )
        assert update.status_code == 200 and set(update.json()["permissions"]) == set(grants)
        assert (
            staff.patch(
                f"/api/admin/appointments/{code}/status", json={"status": "no_show"}
            ).status_code
            == 200
        )
        assert (
            staff.patch(
                f"/api/admin/appointments/{code}/status", json={"status": "cancelled"}
            ).status_code
            == 403
        )
        assert (
            staff.patch(
                f"/api/admin/appointments/{code}/status", json={"status": "booked"}
            ).status_code
            == 403
        )
        assert (
            staff.patch(f"/api/admin/feedback/{feedback_id}", json={"published": True}).status_code
            == 200
        )
        assert (
            staff.post(
                "/api/admin/catalog/treatments", json={"name": "درمان آزمایشی جدید"}
            ).status_code
            == 201
        )
        # Use a date with no synthetic appointment.
        day = next(
            x["date"]
            for x in scheduling.open_days()
            if x["date"] not in scheduling.closed_days_map()
            and x["date"]
            not in {
                now_tehran().date().isoformat(),
                (now_tehran().date() + dt.timedelta(days=1)).isoformat(),
            }
        )
        assert (
            staff.post("/api/admin/closed-days", json={"date": day, "reason": "آزمون"}).status_code
            == 201
        )
        assert staff.delete(f"/api/admin/closed-days/{day}").status_code == 200
        assert (
            owner_client.patch(
                f"/api/admin/secretaries/{created['id']}", json={"permissions": []}
            ).status_code
            == 200
        )
        for path in ("appointments", "feedback", "closed-days"):
            assert staff.get(f"/api/admin/{path}").status_code == 403
        assert (
            staff.patch(f"/api/admin/feedback/{feedback_id}", json={"published": False}).status_code
            == 403
        )


def test_sms_read_retry_and_reminders_stay_inside_own_clinic(owner_client, monkeypatch):
    oid = _owner_id()
    other_owner = auth.create_user("separate_clinic", "other-owner-test-123", role="owner")
    mine, other = _patient(oid, 101234, "بیمار خود"), _patient(other_owner, 202345, "بیمار دیگر")
    now = dt.datetime(2026, 12, 30, 15, 30, tzinfo=TEHRAN)
    mine_code = _appointment(mine, 1, now.date().isoformat())
    other_code = _appointment(other, 2, now.date().isoformat())
    for patient in (mine, other):
        repo.insert(
            SYSTEM,
            "sms_messages",
            {
                "patient_id": patient["id"],
                "phone": patient["phone"],
                "kind": "custom",
                "body": "پیام آزمایشی",
                "status": "failed",
                "live_eligible": 1,
            },
        )
        repo.insert(
            SYSTEM,
            "sms_inbound",
            {
                "patient_id": patient["id"],
                "owner_id": patient["owner_id"],
                "phone": patient["phone"],
                "body": "1",
            },
        )
    repo.insert(
        SYSTEM,
        "sms_messages",
        {
            "phone": "09123334455",
            "kind": "custom",
            "body": "بدون مالک",
            "status": "failed",
            "live_eligible": 1,
        },
    )
    called = []
    monkeypatch.setattr(sms, "deliver", lambda mid, attempts=1: called.append(mid) or True)
    sent = []
    monkeypatch.setattr(
        sms, "send_now", lambda phone, *args, **kwargs: (sent.append(phone) or 1, True)
    )
    monkeypatch.setattr(reminders, "now_tehran", lambda: now)
    _create_staff(
        owner_client,
        [
            perms.SMS_INBOUND_VIEW,
            perms.SMS_OUTBOUND_VIEW,
            perms.SMS_RETRY,
            perms.APPOINTMENTS_REMIND,
            perms.APPOINTMENTS_STATUS,
        ],
    )
    c = _login(owner_client)
    log = c.get("/api/admin/sms").json()
    assert [x["phone"] for x in log["items"]] == [mine["phone"]]
    assert [x["phone"] for x in log["inbound"]] == [mine["phone"]]
    assert c.post("/api/admin/sms/retry").json()["retried"] == 1
    assert called == [log["items"][0]["id"]]
    assert c.post(f"/api/admin/appointments/{other_code}/remind").status_code == 404
    assert (
        c.patch(
            f"/api/admin/appointments/{other_code}/status", json={"status": "attended"}
        ).status_code
        == 404
    )
    r = c.post("/api/admin/reminders/run")
    assert r.status_code == 200, r.text
    assert r.json()["sent"] == 1 and sent == [mine["phone"]]
    assert repo.select(SYSTEM, "appointments", where="public_id = ?", params=[mine_code])[0][
        "confirm_sent_at"
    ]
    assert not repo.select(SYSTEM, "appointments", where="public_id = ?", params=[other_code])[0][
        "confirm_sent_at"
    ]


def test_shared_global_work_is_not_exposed_to_staff_of_another_clinic(owner_client):
    auth.create_user("another_doctor", "another-doctor-pass-12", role="owner")
    _create_staff(
        owner_client,
        [perms.CLOSED_DAYS_MANAGE, perms.FEEDBACK_MANAGE, perms.METRICS_VIEW, perms.CATALOG_MANAGE],
    )
    c = _login(owner_client)
    for path in ("closed-days", "feedback", "metrics"):
        assert c.get(f"/api/admin/{path}").status_code == 403
    assert c.post("/api/admin/catalog/treatments", json={"name": "درمان تست"}).status_code == 403


def test_permission_migration_keeps_existing_effective_grants(monkeypatch, tmp_path):
    conn = sqlite3.connect(tmp_path / "permissions-migration.sqlite")
    conn.row_factory = sqlite3.Row
    files = db._files()
    try:
        with monkeypatch.context() as m:
            m.setattr(db, "_files", lambda: [x for x in files if x.name[:4] < "0024"])
            db.migrate(conn)
        conn.execute(
            "INSERT INTO admin_users (id, username, password_hash, full_name, role) VALUES (100, 'old_owner', ?, 'Owner', 'owner')",
            ("x" * 24,),
        )
        conn.execute(
            "INSERT INTO admin_users (id, username, password_hash, full_name, role, created_by) VALUES (101, 'old_staff', ?, 'Staff', 'staff', 100)",
            ("x" * 24,),
        )
        conn.executemany(
            "INSERT INTO staff_permissions(user_id, permission) VALUES (101, ?)",
            [(perms.PATIENTS_VIEW,), (perms.MESSAGES_VIEW,)],
        )
        conn.commit()
        applied = db.migrate(conn)
        assert applied == ["0024_doctor_work_permissions.sql"]
        saved = {
            r[0]
            for r in conn.execute("SELECT permission FROM staff_permissions WHERE user_id = 101")
        }
        assert saved == {
            perms.PATIENTS_VIEW,
            perms.MESSAGES_VIEW,
            perms.REQUESTS_MANAGE,
            perms.SMS_INBOUND_VIEW,
        }
        for cap in perms.ALL:
            conn.execute(
                "INSERT OR IGNORE INTO staff_permissions(user_id, permission) VALUES (101, ?)",
                (cap,),
            )
        assert conn.execute("SELECT count(*) FROM staff_permissions WHERE user_id=101").fetchone()[
            0
        ] == len(perms.ALL)
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        conn.close()
