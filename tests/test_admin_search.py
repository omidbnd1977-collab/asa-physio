"""Doctor search uses the complete, clinic-scoped dataset and literal terms."""

from __future__ import annotations

import datetime as dt

import pytest

from api import auth, repo
from api.jalali import now_tehran
from api.policies import SYSTEM


def _patient(owner_id: int, index: int, name: str) -> dict:
    pid = repo.insert(
        SYSTEM,
        "patients",
        {
            "owner_id": owner_id,
            "public_id": f"P{index:011d}",
            "national_id": f"{index:010d}",
            "full_name": name,
            "birth_date": "1990-01-01",
            "birth_jalali": "1368-10-11",
            "phone": f"0912{index:07d}",
        },
    )
    return repo.select(SYSTEM, "patients", where="id = ?", params=[pid])[0]


def _appointment(patient: dict, index: int, day: str, status: str = "booked") -> str:
    public_id = f"A{index:09d}"
    repo.insert(
        SYSTEM,
        "appointments",
        {
            "patient_id": patient["id"],
            "public_id": public_id,
            "slot_date": day,
            "slot_time": "16:00",
            "cabin": index,
            "status": status,
        },
    )
    return public_id


@pytest.fixture()
def records(owner_client):
    owner = repo.select(SYSTEM, "admin_users", where="username = ?", params=["t_owner"])[0]
    other_owner = auth.create_user("search_other_owner", "other-owner-strong-123", role="owner")
    target = _patient(owner["id"], 101234, "علي محمدي")
    _patient(owner["id"], 202345, "زهرا کریمی")
    other = _patient(other_owner, 303456, "علی محمدی")
    today = now_tehran().date()
    past = _appointment(target, 1, (today - dt.timedelta(days=1)).isoformat(), "attended")
    future = _appointment(target, 2, (today + dt.timedelta(days=1)).isoformat())
    _appointment(other, 3, (today + dt.timedelta(days=1)).isoformat())
    return owner_client, target, other, past, future


@pytest.mark.parametrize(
    "term",
    [
        "علی",
        "علی محمدی",
        "علي‌محمدي",
        "۰۰۰۰۱۰۱۲۳۴",
        "٠٠٠٠١٠١٢٣٤",
        "0000101234",
        "۰۰۰۰-۱۰۱۲۳۴",
        "09120101234",
    ],
)
def test_patient_search_normalizes_names_and_digits(records, term):
    client, target, _, _, _ = records
    r = client.post("/api/admin/patients/search", json={"q": term})
    assert r.status_code == 200, r.text
    assert r.json()["total"] == 1
    assert [x["public_id"] for x in r.json()["items"]] == [target["public_id"]]
    assert "no-store" in r.headers["cache-control"]


def test_search_appointments_all_dates_and_filtered_before_pagination(records):
    client, _, _, past, future = records
    for page, expected in [(1, past), (2, future)]:
        r = client.post(
            "/api/admin/appointments/search",
            params={"page": page, "per_page": 1},
            json={"q": "۰۰۰۰۱۰۱۲۳۴"},
        )
        assert r.status_code == 200, r.text
        assert r.json()["total"] == 2
        assert [x["public_id"] for x in r.json()["items"]] == [expected]
        assert "no-store" in r.headers["cache-control"]
    r = client.post("/api/admin/appointments/search?scope=upcoming", json={"q": "محمدی"})
    assert r.status_code == 200, r.text
    assert [x["public_id"] for x in r.json()["items"]] == [future]


@pytest.mark.parametrize("path", ["patients", "appointments"])
def test_search_isolation_and_literal_wildcards(records, path):
    client, _, other, _, _ = records
    for term in [other["national_id"], "%", "_", "notfound", "' OR 1=1 --"]:
        r = client.post(f"/api/admin/{path}/search", json={"q": term})
        assert r.status_code == 200, r.text
        assert r.json()["total"] == 0
    no_csrf = client.post(
        f"/api/admin/{path}/search", json={"q": "علی"}, headers={"X-CSRF-Token": ""}
    )
    assert no_csrf.status_code == 403
    client.cookies.clear()
    r = client.post(f"/api/admin/{path}/search", json={"q": "علی"})
    assert r.status_code == 401


def test_existing_get_patient_search_remains_compatible(records):
    client, target, _, _, _ = records
    r = client.get("/api/admin/patients", params={"q": "محمدی"})
    assert r.status_code == 200, r.text
    assert [x["public_id"] for x in r.json()["items"]] == [target["public_id"]]


def test_search_respects_staff_tab_permissions(records):
    from api import permissions as perms

    client, target, _, _, _ = records
    secretary = auth.create_user(
        "search_limited_staff",
        "search-staff-strong-123",
        role="staff",
        created_by=target["owner_id"],
    )
    auth.replace_permissions(secretary, [perms.APPOINTMENTS_VIEW])
    client.cookies.clear()
    login = client.post(
        "/api/admin/login",
        json={"username": "search_limited_staff", "password": "search-staff-strong-123"},
    )
    assert login.status_code == 200, login.text
    client.headers["X-CSRF-Token"] = login.json()["csrf"]
    r = client.post("/api/admin/appointments/search", json={"q": "علی"})
    assert r.status_code == 200 and r.json()["total"] == 2
    assert client.post("/api/admin/patients/search", json={"q": "علی"}).status_code == 403


def test_patient_search_filters_before_pagination(records):
    client, target, _, _, _ = records
    r = client.post("/api/admin/patients/search?per_page=1&page=1", json={"q": "محمدی"})
    assert r.status_code == 200
    assert r.json()["total"] == 1
    assert [x["public_id"] for x in r.json()["items"]] == [target["public_id"]]
