"""Granular staff (secretary) capabilities — enforced in the API, not only the UI."""

from __future__ import annotations

from typing import Final

# Stable keys stored in staff_permissions.permission
PATIENTS_VIEW: Final = "patients.view"
PATIENTS_CREATE: Final = "patients.create"
PATIENTS_EDIT: Final = "patients.edit"
APPOINTMENTS_VIEW: Final = "appointments.view"
APPOINTMENTS_CREATE: Final = "appointments.create"
APPOINTMENTS_MOVE: Final = "appointments.move"
APPOINTMENTS_CANCEL: Final = "appointments.cancel"
MESSAGES_VIEW: Final = "messages.view"
RECEPTION_QUEUE: Final = "reception.queue"
CLINICAL_RECORD: Final = "clinical.record"
FILES_MANAGE: Final = "files.manage"
APPOINTMENTS_STATUS: Final = "appointments.status"
APPOINTMENTS_REMIND: Final = "appointments.remind"
CLOSED_DAYS_MANAGE: Final = "closed_days.manage"
FEEDBACK_MANAGE: Final = "feedback.manage"
REQUESTS_MANAGE: Final = "requests.manage"
SMS_INBOUND_VIEW: Final = "sms.inbound.view"
SMS_OUTBOUND_VIEW: Final = "sms.outbound.view"
SMS_RETRY: Final = "sms.retry"
CATALOG_MANAGE: Final = "catalog.manage"
METRICS_VIEW: Final = "metrics.view"

ALL: Final[tuple[str, ...]] = (
    PATIENTS_VIEW,
    PATIENTS_CREATE,
    PATIENTS_EDIT,
    APPOINTMENTS_VIEW,
    APPOINTMENTS_CREATE,
    APPOINTMENTS_MOVE,
    APPOINTMENTS_CANCEL,
    MESSAGES_VIEW,
    RECEPTION_QUEUE,
    CLINICAL_RECORD,
    FILES_MANAGE,
    APPOINTMENTS_STATUS,
    APPOINTMENTS_REMIND,
    CLOSED_DAYS_MANAGE,
    FEEDBACK_MANAGE,
    REQUESTS_MANAGE,
    SMS_INBOUND_VIEW,
    SMS_OUTBOUND_VIEW,
    SMS_RETRY,
    CATALOG_MANAGE,
    METRICS_VIEW,
)

LABELS_FA: Final[dict[str, str]] = {
    PATIENTS_VIEW: "مشاهده فهرست بیماران",
    PATIENTS_CREATE: "ثبت بیمار جدید",
    PATIENTS_EDIT: "ویرایش اطلاعات بیمار",
    APPOINTMENTS_VIEW: "مشاهده نوبت‌ها",
    APPOINTMENTS_CREATE: "ثبت نوبت جدید",
    APPOINTMENTS_MOVE: "جابه‌جایی نوبت",
    APPOINTMENTS_CANCEL: "لغو نوبت",
    MESSAGES_VIEW: "مشاهده و پاسخ پیام‌های بیماران",
    RECEPTION_QUEUE: "صف پذیرش (پیامک و مشاورهٔ بدون مالک)",
    CLINICAL_RECORD: "ثبت جلسه درمانی و اطلاعات بالینی",
    FILES_MANAGE: "مشاهده و مدیریت تصاویر و فایل‌های MRI",
    APPOINTMENTS_STATUS: "ثبت انجام جلسه یا عدم مراجعه",
    APPOINTMENTS_REMIND: "ارسال یادآوری نوبت (تکی و سررسیدها)",
    CLOSED_DAYS_MANAGE: "مشاهده و مدیریت تعطیلات کلینیک",
    FEEDBACK_MANAGE: "مشاهده و انتشار دیدگاه‌ها و پیشنهادها",
    REQUESTS_MANAGE: "مشاهده و پیگیری درخواست‌های سایتِ تخصیص‌یافته",
    SMS_INBOUND_VIEW: "مشاهده پیامک‌های دریافتی بیماران",
    SMS_OUTBOUND_VIEW: "مشاهده پیامک‌های ارسال‌شده بیماران",
    SMS_RETRY: "تلاش مجدد برای پیامک‌های ناموفق",
    CATALOG_MANAGE: "افزودن موارد به فهرست درمان و نواحی بدن",
    METRICS_VIEW: "مشاهده آمار و سنجش نتیجه کلینیک",
}


def normalize(perms: list[str] | tuple[str, ...] | set[str] | None) -> frozenset[str]:
    if not perms:
        return frozenset()
    allowed = set(ALL)
    return frozenset(p for p in perms if p in allowed)
