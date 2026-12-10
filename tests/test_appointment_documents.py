"""Per-visit medical documents on returning-patient bookings."""

from __future__ import annotations

import io

import pytest

from tests.test_portal import NID_A, PNG, next_open_weekday, reg_form, tomorrow


@pytest.fixture()
def patient(client):
    from api import auth, repo
    from api.policies import SYSTEM

    owners = repo.select(SYSTEM, "admin_users", where="role = 'owner' AND is_active = 1", limit=2)
    if not owners:
        auth.create_user("t_owner", "a-very-long-test-password", role="owner", full_name="پزشک تست")
    r = client.post(
        "/api/portal/register",
        data=reg_form(),
        files={"med_photo": ("m.png", io.BytesIO(PNG), "image/png")},
    )
    assert r.status_code == 201, r.text
    return r.json()


def _baseline_patient_files():
    from api import repo
    from api.policies import SYSTEM

    rows = repo.select(SYSTEM, "patients", where="national_id = ?", params=[NID_A], limit=1)
    assert rows
    return rows[0]["med_photo"], rows[0]["mri_file"], rows[0]["mri_link"]


class TestVisitDocumentsBooking:
    def test_json_booking_without_docs_still_works(self, client, patient):
        r = client.post(
            "/api/portal/appointments",
            json={"slot_date": tomorrow(), "slot_time": "16:00", "note": "درد کمر"},
        )
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["ok"] is True
        assert body.get("documents") == []
        from api import repo
        from api.policies import SYSTEM

        appts = repo.select(SYSTEM, "appointments", where="public_id = ?", params=[body["code"]])
        assert appts[0]["note"] == "درد کمر"
        docs = repo.select(SYSTEM, "appointment_documents")
        assert docs == []
        # One request → exactly one appointment for this patient.
        assert (
            repo.count(
                SYSTEM,
                "appointments",
                where="patient_id = ? AND status != 'cancelled'",
                params=[appts[0]["patient_id"]],
            )
            == 1
        )

    def test_multipart_without_files_creates_exactly_one_appointment(self, client, patient):
        """Empty multipart (no docs) must still book once — mirrors UI 'no documents' path."""
        r = client.post(
            "/api/portal/appointments",
            data={
                "slot_date": tomorrow(),
                "slot_time": "16:00",
                "note": "بدون مدرک",
            },
        )
        assert r.status_code == 201, r.text
        from api import repo
        from api.policies import SYSTEM

        appts = repo.select(SYSTEM, "appointments", where="status != 'cancelled'")
        assert len(appts) == 1
        assert appts[0]["note"] == "بدون مدرک"
        assert repo.select(SYSTEM, "appointment_documents") == []

    def test_booking_with_docs_creates_exactly_one_appointment(self, client, patient):
        r = client.post(
            "/api/portal/appointments",
            data={
                "slot_date": tomorrow(),
                "slot_time": "17:30",
                "note": "با مدرک",
                "mri_link": "https://example.com/mri/one",
            },
            files={"docs": ("rx.png", io.BytesIO(PNG), "image/png")},
        )
        assert r.status_code == 201, r.text
        from api import repo
        from api.policies import SYSTEM

        appts = repo.select(SYSTEM, "appointments", where="status != 'cancelled'")
        assert len(appts) == 1
        docs = repo.select(SYSTEM, "appointment_documents")
        assert len(docs) == 2  # one file + one mri_link
        assert {d["appointment_id"] for d in docs} == {appts[0]["id"]}

    def test_reserve_js_issues_single_appointments_post(self, client, patient):
        """UI must not fire both JSON and multipart booking calls."""
        html = client.get("/booking/reserve").text
        # Extract the reserve page script: only one POST to /api/portal/appointments (book).
        book_posts = [
            line
            for line in html.splitlines()
            if "/api/portal/appointments'" in line or '/api/portal/appointments"' in line
        ]
        # cancel uses the same path prefix with /{code}/cancel — exclude those.
        create_posts = [
            line
            for line in book_posts
            if "/cancel" not in line and "method:'POST'" in line.replace('"', "'")
        ]
        assert len(create_posts) == 1, create_posts
        assert "BOOKING_SUBMITTED" in html
        assert "hasDocs" in html

    def test_multipart_booking_attaches_files_and_mri_link(self, client, patient):
        med_before, mri_before, link_before = _baseline_patient_files()
        assert med_before.endswith(".png")

        files = [
            ("docs", ("rx1.png", io.BytesIO(PNG), "image/png")),
            ("docs", ("rx2.png", io.BytesIO(PNG), "image/png")),
        ]
        r = client.post(
            "/api/portal/appointments",
            data={
                "slot_date": tomorrow(),
                "slot_time": "17:30",
                "note": "مشکل جدید زانو",
                "mri_link": "https://example.com/mri/new-scan",
            },
            files=files,
        )
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["ok"] is True
        assert len(body["documents"]) == 3  # 2 files + mri_link

        from api import repo
        from api.config import settings
        from api.policies import SYSTEM

        appt = repo.select(
            SYSTEM, "appointments", where="public_id = ?", params=[body["code"]], limit=1
        )[0]
        assert appt["note"] == "مشکل جدید زانو"
        docs = repo.select(
            SYSTEM,
            "appointment_documents",
            where="appointment_id = ?",
            params=[appt["id"]],
            order_by="created_at asc",
        )
        assert len(docs) == 3
        file_docs = [d for d in docs if d["kind"] == "med_photo"]
        link_docs = [d for d in docs if d["kind"] == "mri_link"]
        assert len(file_docs) == 2
        assert len(link_docs) == 1
        assert link_docs[0]["mri_link"] == "https://example.com/mri/new-scan"
        assert link_docs[0]["stored_name"] == ""
        for d in file_docs:
            assert d["stored_name"].startswith("visit-")
            assert (settings.UPLOAD_DIR / d["stored_name"]).is_file()

        # Registration-time patient fields must stay untouched.
        med_after, mri_after, link_after = _baseline_patient_files()
        assert med_after == med_before
        assert mri_after == mri_before
        assert link_after == link_before

    def test_second_visit_keeps_first_visit_docs(self, client, patient):
        # Pick two distinct open weekdays (skip weekly Friday closures).
        day1 = next_open_weekday()
        day2 = next_open_weekday(exclude=day1)
        assert day1 != day2

        from api import repo
        from api.policies import SYSTEM

        first = client.post(
            "/api/portal/appointments",
            data={
                "slot_date": day1,
                "slot_time": "16:00",
                "note": "مراجعه اول",
                "mri_link": "https://example.com/mri/v1",
            },
            files={"docs": ("a.png", io.BytesIO(PNG), "image/png")},
        )
        assert first.status_code == 201, first.text
        first_body = first.json()
        assert len(first_body["documents"]) == 2
        first_docs = {
            (d["kind"], d.get("mri_link") or "", d.get("original_name") or "")
            for d in first_body["documents"]
        }
        assert ("mri_link", "https://example.com/mri/v1", "") in first_docs
        assert any(k == "med_photo" and name == "a.png" for k, _link, name in first_docs)
        first_appt = repo.select(
            SYSTEM, "appointments", where="public_id = ?", params=[first_body["code"]], limit=1
        )[0]["id"]

        second = client.post(
            "/api/portal/appointments",
            data={
                "slot_date": day2,
                "slot_time": "16:00",
                "note": "مراجعه دوم",
                "mri_link": "https://example.com/mri/v2",
            },
            files={"docs": ("b.png", io.BytesIO(PNG), "image/png")},
        )
        assert second.status_code == 201, second.text
        second_body = second.json()
        assert len(second_body["documents"]) == 2
        second_appt = repo.select(
            SYSTEM, "appointments", where="public_id = ?", params=[second_body["code"]], limit=1
        )[0]["id"]
        assert second_appt != first_appt

        all_docs = repo.select(SYSTEM, "appointment_documents")
        assert len(all_docs) == 4  # 2 files + 2 links
        by_appt = {}
        for d in all_docs:
            by_appt.setdefault(d["appointment_id"], []).append(d)
        assert set(by_appt) == {first_appt, second_appt}
        assert len(by_appt[first_appt]) == 2
        assert len(by_appt[second_appt]) == 2

        # First-visit docs remain on the first appointment (not replaced by visit 2).
        first_kinds = {(d["kind"], d.get("mri_link") or "") for d in by_appt[first_appt]}
        second_kinds = {(d["kind"], d.get("mri_link") or "") for d in by_appt[second_appt]}
        assert ("mri_link", "https://example.com/mri/v1") in first_kinds
        assert ("mri_link", "https://example.com/mri/v2") in second_kinds
        assert ("mri_link", "https://example.com/mri/v2") not in first_kinds
        assert ("mri_link", "https://example.com/mri/v1") not in second_kinds
        first_names = {
            d.get("original_name") for d in by_appt[first_appt] if d["kind"] != "mri_link"
        }
        second_names = {
            d.get("original_name") for d in by_appt[second_appt] if d["kind"] != "mri_link"
        }
        assert first_names == {"a.png"}
        assert second_names == {"b.png"}

    def test_rejects_more_than_three_files(self, client, patient):
        files = [("docs", (f"f{i}.png", io.BytesIO(PNG), "image/png")) for i in range(4)]
        r = client.post(
            "/api/portal/appointments",
            data={"slot_date": tomorrow(), "slot_time": "16:00"},
            files=files,
        )
        assert r.status_code == 400
        assert r.json()["error"]["code"] in {"too_many_files", "bad_request"}
        from api import repo
        from api.policies import SYSTEM

        assert repo.select(SYSTEM, "appointments") == []
        assert repo.select(SYSTEM, "appointment_documents") == []

    def test_rejects_oversized_file_without_booking(self, client, patient, monkeypatch):
        from api import visit_docs

        monkeypatch.setattr(visit_docs, "VISIT_FILE_MAX_BYTES", 200)
        big = PNG + b"\x00" * 500
        r = client.post(
            "/api/portal/appointments",
            data={"slot_date": tomorrow(), "slot_time": "16:00"},
            files={"docs": ("big.png", io.BytesIO(big), "image/png")},
        )
        assert r.status_code == 413
        from api import repo
        from api.policies import SYSTEM

        assert repo.select(SYSTEM, "appointments") == []
        assert repo.select(SYSTEM, "appointment_documents") == []

    def test_rejects_bad_file_magic_without_booking(self, client, patient):
        r = client.post(
            "/api/portal/appointments",
            data={"slot_date": tomorrow(), "slot_time": "16:00"},
            files={"docs": ("x.png", io.BytesIO(b"MZ\x90\x00evil"), "image/png")},
        )
        assert r.status_code == 400
        from api import repo
        from api.policies import SYSTEM

        assert repo.select(SYSTEM, "appointments") == []

    def test_doc_attach_failure_rolls_back_appointment(self, client, patient, monkeypatch):
        from api import visit_docs

        def boom(**kwargs):
            raise RuntimeError("simulated disk failure")

        monkeypatch.setattr(visit_docs, "attach_to_new_appointment", boom)
        r = client.post(
            "/api/portal/appointments",
            data={
                "slot_date": tomorrow(),
                "slot_time": "16:00",
                "mri_link": "https://example.com/mri/x",
            },
            files={"docs": ("a.png", io.BytesIO(PNG), "image/png")},
        )
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "visit_docs_failed"
        from api import repo
        from api.policies import SYSTEM

        assert repo.select(SYSTEM, "appointments") == []
        assert repo.select(SYSTEM, "appointment_documents") == []

    def test_reserve_page_mentions_visit_documents(self, client, patient):
        html = client.get("/booking/reserve").text
        assert "مدارک پزشکی مربوط به این مراجعه" in html
        assert "توجه درباره مدارک پزشکی:" in html
        assert "نیازی به ارسال مجدد آن‌ها نیست" in html
        assert "مدارک قبلی شما محفوظ خواهند ماند" in html
        assert "visit_docs" in html
        assert "visit_mri_url" in html
        assert 'id="visitDocsNotice"' in html
        assert 'dir="rtl"' in html


class TestVisitDocumentsAdmin:
    def test_owner_sees_documents_per_appointment(self, owner_client, patient):
        book = owner_client.post(
            "/api/portal/appointments",
            data={
                "slot_date": tomorrow(),
                "slot_time": "19:00",
                "note": "درد شانه",
                "mri_link": "https://example.com/mri/shoulder",
            },
            files={"docs": ("rx.png", io.BytesIO(PNG), "image/png")},
        )
        assert book.status_code == 201, book.text
        code = book.json()["code"]

        listed = owner_client.get("/api/admin/patients").json()["items"]
        assert listed
        me = next(p for p in listed if p["national_id"] == NID_A)
        # Registration baseline still present.
        assert me["med_photo"]
        appt = next(a for a in me["appointments"] if a["public_id"] == code)
        assert appt["note"] == "درد شانه"
        assert appt["documents_count"] == 2
        kinds = {d["kind"] for d in appt["documents"]}
        assert kinds == {"med_photo", "mri_link"}

        docs = owner_client.get(f"/api/admin/appointments/{code}/documents").json()["items"]
        assert len(docs) == 2
        file_doc = next(d for d in docs if d["kind"] == "med_photo")
        file_r = owner_client.get(f"/api/admin/documents/{file_doc['public_id']}/file")
        assert file_r.status_code == 200
        assert file_r.content.startswith(b"\x89PNG")
        assert file_r.headers.get("cache-control", "").startswith("private")

    def test_anonymous_cannot_fetch_document_file(self, client, owner_client, patient):
        book = client.post(
            "/api/portal/appointments",
            data={"slot_date": tomorrow(), "slot_time": "20:30"},
            files={"docs": ("rx.png", io.BytesIO(PNG), "image/png")},
        )
        assert book.status_code == 201
        docs = owner_client.get(f"/api/admin/appointments/{book.json()['code']}/documents").json()[
            "items"
        ]
        doc_id = docs[0]["public_id"]
        # Drop staff session.
        client.cookies.clear()
        client.headers.pop("X-CSRF-Token", None)
        assert client.get(f"/api/admin/documents/{doc_id}/file").status_code in {401, 403}

    def test_policy_covers_appointment_documents_table(self):
        from api import db
        from api.policies import missing_policies

        assert "appointment_documents" in db.tables()
        assert missing_policies(db.tables()) == []
