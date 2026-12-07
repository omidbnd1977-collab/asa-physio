"""Per-appointment medical documents (returning-patient visit attachments).

Registration-time fields on `patients` (med_photo / mri_file / mri_link) are never
modified here. Each visit stores its own rows keyed by appointment_id.
"""

from __future__ import annotations

import pathlib
import secrets
from typing import Any

from fastapi import UploadFile

from . import patients, repo
from .config import settings
from .errors import BadRequest, PayloadTooLarge
from .logging_ import info, warn
from .policies import SYSTEM
from .schemas import clean_text

MAX_VISIT_FILES = 3
VISIT_FILE_MAX_BYTES = 2 * 1024 * 1024  # 2 MiB per file (product rule)


def _public_id() -> str:
    return secrets.token_hex(5)


def _sanitize_original_name(name: str | None) -> str:
    raw = (name or "").replace("\\", "/").split("/")[-1]
    return clean_text(raw, max_len=180)


def _guess_content_type(stored_name: str) -> str:
    lower = stored_name.lower()
    if lower.endswith(".png"):
        return "image/png"
    if lower.endswith(".webp"):
        return "image/webp"
    if lower.endswith(".pdf"):
        return "application/pdf"
    return "image/jpeg"


def validate_and_buffer_uploads(files: list[UploadFile]) -> list[dict[str, Any]]:
    """Validate uploads and stage them under temporary names in UPLOAD_DIR."""
    nonempty = [f for f in files if f is not None and getattr(f, "filename", None)]
    if len(nonempty) > MAX_VISIT_FILES:
        raise BadRequest(
            f"حداکثر {MAX_VISIT_FILES} فایل برای هر مراجعه مجاز است.",
            code="too_many_files",
            fields={"docs": f"حداکثر {MAX_VISIT_FILES} فایل"},
        )
    buffered: list[dict[str, Any]] = []
    try:
        for f in nonempty:
            raw = f.file.read(VISIT_FILE_MAX_BYTES + 1)
            if len(raw) > VISIT_FILE_MAX_BYTES:
                raise PayloadTooLarge(
                    f"حجم هر فایل نباید بیشتر از {VISIT_FILE_MAX_BYTES // (1024 * 1024)} مگابایت باشد."
                )
            if not raw:
                raise BadRequest("یکی از فایل‌های ارسالی خالی است.", fields={"docs": "فایل خالی"})
            # Unique prefix so two identical uploads do not collide on content-hash names.
            name = patients.save_bytes(
                raw,
                prefix=f"visit-tmp-{secrets.token_hex(4)}",
                max_bytes=VISIT_FILE_MAX_BYTES,
            )
            buffered.append(
                {
                    "tmp_name": name,
                    "original_name": _sanitize_original_name(f.filename),
                    "size_bytes": len(raw),
                }
            )
    except Exception:
        discard_upload_names([b["tmp_name"] for b in buffered])
        raise
    return buffered


def promote_buffered_files(
    buffered: list[dict[str, Any]], *, appointment_public_id: str
) -> list[dict[str, Any]]:
    """Rename staged files to final visit- names. Returns metadata for DB insert."""
    out: list[dict[str, Any]] = []
    try:
        for item in buffered:
            tmp = item["tmp_name"]
            path = patients.upload_path(tmp)
            if path is None:
                raise BadRequest("ذخیره فایل با خطا روبه‌رو شد.", code="upload_missing")
            ext = path.suffix
            final = f"visit-{appointment_public_id[:6]}-{secrets.token_hex(8)}{ext}"
            dest = settings.UPLOAD_DIR / final
            path.replace(dest)
            out.append(
                {
                    "stored_name": final,
                    "original_name": item["original_name"],
                    "content_type": _guess_content_type(final),
                    "size_bytes": item["size_bytes"],
                    "kind": "med_photo",
                }
            )
        return out
    except Exception:
        discard_upload_names([x["stored_name"] for x in out])
        discard_upload_names([item["tmp_name"] for item in buffered])
        raise


def discard_upload_names(names: list[str]) -> None:
    """Best-effort delete of upload files (tmp or final)."""
    for name in names:
        if not name:
            continue
        path = patients.upload_path(name)
        if path is None:
            continue
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            warn("visit_docs.unlink_failed", file=name, error=type(exc).__name__)


def insert_file_rows(
    *,
    appointment_id: int,
    patient_id: int,
    files: list[dict[str, Any]],
    created_by: str = "patient",
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for f in files:
        pid = _public_id()
        repo.insert(
            SYSTEM,
            "appointment_documents",
            {
                "public_id": pid,
                "appointment_id": appointment_id,
                "patient_id": patient_id,
                "kind": f["kind"],
                "stored_name": f["stored_name"],
                "mri_link": "",
                "original_name": f.get("original_name", ""),
                "content_type": f.get("content_type", ""),
                "size_bytes": int(f.get("size_bytes") or 0),
                "created_by": created_by,
            },
        )
        rows.append({"public_id": pid, **f})
    return rows


def insert_mri_link_row(
    *,
    appointment_id: int,
    patient_id: int,
    mri_link: str,
    created_by: str = "patient",
) -> dict[str, Any] | None:
    link = clean_text(mri_link, max_len=500)
    if not link:
        return None
    pid = _public_id()
    repo.insert(
        SYSTEM,
        "appointment_documents",
        {
            "public_id": pid,
            "appointment_id": appointment_id,
            "patient_id": patient_id,
            "kind": "mri_link",
            "stored_name": "",
            "mri_link": link,
            "original_name": "",
            "content_type": "",
            "size_bytes": 0,
            "created_by": created_by,
        },
    )
    return {"public_id": pid, "kind": "mri_link", "mri_link": link}


def list_for_appointment(appointment_id: int) -> list[dict[str, Any]]:
    rows = repo.select(
        SYSTEM,
        "appointment_documents",
        where="appointment_id = ?",
        params=[appointment_id],
        order_by="created_at asc",
    )
    return [public_view(r) for r in rows]


def list_for_appointments(appointment_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
    if not appointment_ids:
        return {}
    marks = ",".join("?" for _ in appointment_ids)
    rows = repo.select(
        SYSTEM,
        "appointment_documents",
        where=f"appointment_id IN ({marks})",
        params=appointment_ids,
        order_by="created_at asc",
    )
    out: dict[int, list[dict[str, Any]]] = {i: [] for i in appointment_ids}
    for r in rows:
        out.setdefault(int(r["appointment_id"]), []).append(public_view(r))
    return out


def public_view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "public_id": row["public_id"],
        "kind": row["kind"],
        "stored_name": row["stored_name"] or None,
        "mri_link": row["mri_link"] or None,
        "original_name": row["original_name"] or None,
        "content_type": row["content_type"] or None,
        "size_bytes": row["size_bytes"],
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "has_file": bool(row["stored_name"]),
    }


def get_owned_document(public_id: str) -> dict[str, Any] | None:
    rows = repo.select(
        SYSTEM,
        "appointment_documents",
        where="public_id = ?",
        params=[public_id[:10]],
        limit=1,
    )
    return rows[0] if rows else None


def resolve_file(row: dict[str, Any]) -> pathlib.Path | None:
    if not row.get("stored_name"):
        return None
    return patients.upload_path(row["stored_name"])


def attach_to_new_appointment(
    *,
    patient: dict[str, Any],
    appointment: dict[str, Any],
    buffered: list[dict[str, Any]],
    mri_link: str,
) -> list[dict[str, Any]]:
    """Persist document rows for a freshly allocated appointment.

    On any failure after files were promoted, callers must roll back the appointment
    and call ``discard_upload_names`` on every stored name.
    """
    promoted = promote_buffered_files(buffered, appointment_public_id=appointment["public_id"])
    saved_names = [f["stored_name"] for f in promoted]
    try:
        docs = insert_file_rows(
            appointment_id=int(appointment["id"]),
            patient_id=int(patient["id"]),
            files=promoted,
            created_by="patient",
        )
        link_row = insert_mri_link_row(
            appointment_id=int(appointment["id"]),
            patient_id=int(patient["id"]),
            mri_link=mri_link,
            created_by="patient",
        )
        if link_row:
            docs.append(link_row)
        info(
            "visit_docs.attached",
            appointment_id=appointment["id"],
            files=len(promoted),
            has_mri_link=bool(link_row),
        )
        return docs
    except Exception:
        discard_upload_names(saved_names)
        raise


def rollback_appointment(appointment_id: int, stored_names: list[str]) -> None:
    """Remove a half-created booking (cascades document rows) and discard files."""
    repo.delete(SYSTEM, "appointments", where="id = ?", params=[appointment_id])
    discard_upload_names(stored_names)
    info("visit_docs.rollback_appointment", appointment_id=appointment_id)
