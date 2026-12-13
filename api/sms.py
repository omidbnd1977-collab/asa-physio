"""SMS delivery — every message is stored, costed and retryable.

Providers: `file` (development only), `webhook` (any gateway), `kavenegar`,
`smsir`. Layer 06 applies: each send is checked against the monthly cap *before*
it costs anything and recorded *after* it succeeds.
"""

from __future__ import annotations

import datetime as dt

import httpx

from . import budget, repo, tracking
from .config import settings
from .errors import BudgetExceeded
from .logging_ import fingerprint, info, warn
from .policies import SYSTEM

RESOURCE = "sms"
CLINIC = "آسا فیزیو"
# If a worker dies after claiming (status=sending), another may reclaim after this.
CLAIM_STALE_SEC = 120


def _now() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _stale_before() -> str:
    return (dt.datetime.now(dt.UTC) - dt.timedelta(seconds=CLAIM_STALE_SEC)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


# --------------------------------------------------------------------------
# message bodies — kept here so the wording is reviewed in one place
# --------------------------------------------------------------------------
def body_registered(name: str) -> str:
    return (
        f"{name} عزیز، اطلاعات شما در {CLINIC} ثبت شد.\n"
        "اکنون می‌توانید نوبت خود را انتخاب کنید.\n"
        "0902464 8159"
    )


def body_admin_patient_registered(full_name: str, public_id: str) -> str:
    """Clinic-manager alert for a new portal registration. No phone/NID/medical data."""
    return (
        "ثبت‌نام جدید در آسا فیزیو\n"
        f"نام و نام خانوادگی: {full_name}\n"
        f"کد پیگیری: {public_id}"
    )


def body_booked(name: str, when: str, code: str) -> str:
    return (
        f"{name} عزیز، نوبت شما در {CLINIC} ثبت شد.\n"
        f"زمان: {when}\n"
        f"کد پیگیری: {code}\n"
        "جزیره قشم، میدان ولایت، ساختمان محسنین، طبقه دوم"
    )


def body_rescheduled(name: str, old: str, new: str) -> str:
    return (
        f"{name} عزیز، نوبت شما در {CLINIC} تغییر کرد.\n"
        f"زمان قبلی: {old}\n"
        f"زمان جدید: {new}\n"
        "در صورت نیاز با ما تماس بگیرید: 0902464 8159"
    )


def body_cancelled(name: str, when: str) -> str:
    return (
        f"{name} عزیز، نوبت شما در {CLINIC} برای {when} لغو شد.\n"
        "برای هماهنگی مجدد تماس بگیرید: 0902464 8159"
    )


def body_followup(name: str, when: str) -> str:
    return f"{name} عزیز، جلسه بعدی فیزیوتراپی شما در {CLINIC} ثبت شد.\nزمان: {when}"


def body_welcome_back(name: str, when: str, gap_days: int) -> str:
    months = max(1, round(gap_days / 30))
    gap_fa = "یک ماه" if months == 1 else f"{months} ماه"
    return (
        f"{name} عزیز، از اینکه بعد از {gap_fa} دوباره {CLINIC} را انتخاب کردید "
        "سپاسگزاریم.\n"
        f"نوبت شما: {when}\n"
        "پرونده‌ی قبلی شما نزد ماست و درمان از همان‌جا ادامه پیدا می‌کند."
    )


def body_session_logged(name: str, when: str, treatments: str) -> str:
    return f"{name} عزیز، جلسه‌ی امروز شما در {CLINIC} ثبت شد.\nدرمان انجام‌شده: {treatments}\n{when}"


def body_confirm(name: str, when: str) -> str:
    return (
        f"{name} عزیز، یادآوری نوبت فیزیوتراپی {CLINIC}.\n"
        f"زمان: {when}\n"
        "برای تأیید حضور عدد ۱ و برای عدم حضور عدد ۲ را ارسال کنید."
    )


def body_custom(name: str, text: str) -> str:
    """A reply the doctor typed in the panel, forwarded to the patient's phone."""
    body = text.strip()[:520]
    return f"{name} عزیز، پیام {CLINIC}:\n{body}"


# --------------------------------------------------------------------------
# providers
# --------------------------------------------------------------------------
def _send_file(phone: str, body: str) -> None:
    settings.SMS_FILE.parent.mkdir(parents=True, exist_ok=True)
    with settings.SMS_FILE.open("a", encoding="utf-8") as fh:
        fh.write(f"=== {_now()}  ->  {phone}\n{body}\n\n")


def _send_webhook(phone: str, body: str) -> None:
    if not settings.SMS_WEBHOOK:
        raise RuntimeError("SMS_WEBHOOK is empty")
    r = httpx.post(
        settings.SMS_WEBHOOK,
        json={"to": phone, "text": body},
        headers={"Authorization": f"Bearer {settings.SMS_API_KEY}"} if settings.SMS_API_KEY else {},
        timeout=10.0,
    )
    r.raise_for_status()


def _send_kavenegar(phone: str, body: str) -> None:
    if not settings.SMS_API_KEY:
        raise RuntimeError("SMS_API_KEY is empty")
    url = f"https://api.kavenegar.com/v1/{settings.SMS_API_KEY}/sms/send.json"
    r = httpx.post(
        url, data={"receptor": phone, "message": body, "sender": settings.SMS_SENDER}, timeout=10.0
    )
    r.raise_for_status()
    payload = r.json()
    status = payload.get("return", {}).get("status")
    if status != 200:
        raise RuntimeError(f"kavenegar status {status}")


def normalize_mobile(phone: str) -> str:
    """Normalize Iranian mobiles to ``09xxxxxxxxx`` for SMS.ir bulk/inbound payloads.

    SMS.ir receive payloads often send ``912…`` (10 digits, no leading zero).
    """
    p = phone.strip().replace(" ", "").replace("-", "")
    if p.startswith("+98"):
        p = "0" + p[3:]
    elif p.startswith("0098"):
        p = "0" + p[4:]
    elif p.startswith("98") and len(p) >= 12:
        p = "0" + p[2:]
    elif p.startswith("9") and len(p) == 10 and p.isdigit():
        p = "0" + p
    return p


def _smsir_line_number() -> int:
    raw = (settings.SMS_SENDER or "").strip()
    if not raw:
        raise RuntimeError("SMS_SENDER (sms.ir lineNumber) is empty")
    try:
        return int(raw)
    except ValueError as exc:
        raise RuntimeError("SMS_SENDER must be a numeric sms.ir lineNumber") from exc


# Official SMS.ir Verify parameter values are capped at 25 characters.
VERIFY_PARAM_MAX_LEN = 25

# Panel template IDs (Issue #27). Names must match the panel keys without #.
SMSIR_TEMPLATE_ADMIN_NEW = 753761  # FULLNAME PHONE DATE TIME CODE → manager
SMSIR_TEMPLATE_BOOKED = 371089  # FULLNAME DATE TIME CODE → patient
SMSIR_TEMPLATE_CONFIRM = 666137  # FULLNAME DATE TIME → patient (reply 1/2)
SMSIR_TEMPLATE_STATUS = 730888  # FULLNAME → patient (status change)
SMSIR_TEMPLATE_RESCHEDULED = 400294  # FULLNAME DATE TIME CODE → patient

VERIFY_TEMPLATES: dict[str, int] = {
    "admin_appointment": SMSIR_TEMPLATE_ADMIN_NEW,
    "booked": SMSIR_TEMPLATE_BOOKED,
    "confirm_request": SMSIR_TEMPLATE_CONFIRM,
    "cancelled": SMSIR_TEMPLATE_STATUS,
    "rescheduled": SMSIR_TEMPLATE_RESCHEDULED,
}

# Operational patient SMS kinds (confirm / remind / cancel / reschedule).
# Live SMS.ir only when listed in SMS_IR_ALLOWED_KINDS ∩ SMSIR_HARD_ALLOWED_KINDS.
PATIENT_SMS_KINDS: frozenset[str] = frozenset(
    {"booked", "confirm_request", "cancelled", "rescheduled"}
)

# Absolute ceiling for live SMS.ir (queue/deliver). ENV may only subset this set.
# custom / registered / welcome_back / promo-like kinds are intentionally absent.
SMSIR_HARD_ALLOWED_KINDS: frozenset[str] = frozenset(
    {
        "admin_appointment",
        "admin_patient_registered",
        "booked",
        "confirm_request",
        "cancelled",
        "rescheduled",
    }
)

# Manager-only queue kinds: never gated on the patient's service-SMS consent.
ADMIN_SMS_KINDS: frozenset[str] = frozenset(
    {"admin_appointment", "admin_patient_registered"}
)

# Legacy clinic-booking notify channel (notify._send_smsir). Not a queue kind;
# destination is still gated to ADMIN_NOTIFICATION_PHONE inside send_smsir.
NOTIFY_BOOKING_ADMIN_KIND = "notify_booking_admin"


def sms_ir_allowed_kinds() -> frozenset[str]:
    """Kinds permitted to use the live SMS.ir provider.

    Default empty ⇒ fail-closed (no real SMS.ir traffic) even if SMS_PROVIDER=smsir.
    Result is always ``requested ∩ SMSIR_HARD_ALLOWED_KINDS`` — never widens the ceiling.
    """
    raw = (settings.SMS_IR_ALLOWED_KINDS or "").strip()
    if not raw:
        return frozenset()
    requested = frozenset(part.strip() for part in raw.split(",") if part.strip())
    return requested & SMSIR_HARD_ALLOWED_KINDS


def kind_may_use_smsir(kind: str | None) -> bool:
    """Server-side gate: kind is in the ENV allowlist ∩ hard-allowed ceiling."""
    if not kind:
        return False
    return kind in sms_ir_allowed_kinds()


def assert_smsir_send_kind_allowed(kind: str | None) -> str:
    """Central gate for every live SMS.ir HTTP call (queue or direct).

    Queue/operational kinds must pass ``kind_may_use_smsir`` (allowlist ∩ hard ceiling).
    ``notify_booking_admin`` is the only non-queue exception (legacy notify path).
    Kinds outside the hard ceiling (e.g. custom) are never permitted.
    """
    if not kind or not str(kind).strip():
        raise RuntimeError("sms.ir send requires kind=")
    normalized = str(kind).strip()
    if normalized in SMSIR_HARD_ALLOWED_KINDS:
        if not kind_may_use_smsir(normalized):
            raise RuntimeError(f"sms.ir kind {normalized!r} is not allowlisted")
        return normalized
    if normalized == NOTIFY_BOOKING_ADMIN_KIND:
        return normalized
    raise RuntimeError(f"sms.ir kind {normalized!r} is not permitted")


def verify_param(name: str, value: str) -> dict[str, str]:
    """Build one Verify parameter; refuse empty or overlong values (no silent trim)."""
    key = name.strip().strip("#")
    if not key:
        raise RuntimeError("sms.ir verify parameter name is empty")
    text = (value or "").strip()
    if not text:
        raise RuntimeError(f"sms.ir verify parameter {key} is empty")
    if len(text) > VERIFY_PARAM_MAX_LEN:
        raise RuntimeError(
            f"sms.ir verify parameter {key} exceeds {VERIFY_PARAM_MAX_LEN} characters"
        )
    return {"name": key, "value": text}


def appointment_date_time(appt: dict) -> tuple[str, str]:
    """Compact Jalali date + slot time for template DATE/TIME (fits 25-char limit)."""
    from .jalali import to_jalali_str

    return to_jalali_str(appt["slot_date"]), str(appt["slot_time"]).strip()


def _load_appointment(appointment_id: int | None) -> dict | None:
    if not appointment_id:
        return None
    rows = repo.select(SYSTEM, "appointments", where="id = ?", params=[appointment_id], limit=1)
    return rows[0] if rows else None


def _load_patient(patient_id: int | None) -> dict | None:
    if not patient_id:
        return None
    rows = repo.select(SYSTEM, "patients", where="id = ?", params=[patient_id], limit=1)
    return rows[0] if rows else None


def build_verify_parameters(kind: str, *, patient: dict, appt: dict | None) -> list[dict[str, str]]:
    """Map queued SMS kinds to SMS.ir Verify parameter lists."""
    name = str(patient.get("full_name") or "").strip()
    if kind == "admin_appointment":
        if not appt:
            raise RuntimeError("admin_appointment verify requires appointment row")
        date_s, time_s = appointment_date_time(appt)
        patient_phone = normalize_mobile(str(patient.get("phone") or ""))
        return [
            verify_param("FULLNAME", name),
            verify_param("PHONE", patient_phone),
            verify_param("DATE", date_s),
            verify_param("TIME", time_s),
            verify_param("CODE", str(appt.get("public_id") or "")),
        ]
    if kind == "booked":
        if not appt:
            raise RuntimeError("booked verify requires appointment row")
        date_s, time_s = appointment_date_time(appt)
        return [
            verify_param("FULLNAME", name),
            verify_param("DATE", date_s),
            verify_param("TIME", time_s),
            verify_param("CODE", str(appt.get("public_id") or "")),
        ]
    if kind == "confirm_request":
        if not appt:
            raise RuntimeError("confirm_request verify requires appointment row")
        date_s, time_s = appointment_date_time(appt)
        return [
            verify_param("FULLNAME", name),
            verify_param("DATE", date_s),
            verify_param("TIME", time_s),
        ]
    if kind == "rescheduled":
        if not appt:
            raise RuntimeError("rescheduled verify requires appointment row")
        date_s, time_s = appointment_date_time(appt)
        return [
            verify_param("FULLNAME", name),
            verify_param("DATE", date_s),
            verify_param("TIME", time_s),
            verify_param("CODE", str(appt.get("public_id") or "")),
        ]
    if kind == "cancelled":
        return [verify_param("FULLNAME", name)]
    raise RuntimeError(f"no SMS.ir verify mapping for kind {kind!r}")


def verify_payload_for_message(msg: dict) -> tuple[int, list[dict[str, str]]] | None:
    """Return (templateId, parameters) for templated kinds, else None → bulk text."""
    kind = msg.get("kind") or ""
    template_id = VERIFY_TEMPLATES.get(kind)
    if template_id is None:
        return None
    appt = _load_appointment(msg.get("appointment_id"))
    patient = _load_patient(msg.get("patient_id"))
    if patient is None and appt is not None:
        patient = _load_patient(appt.get("patient_id"))
    if patient is None:
        raise RuntimeError(f"sms.ir verify for {kind} needs patient row")
    return template_id, build_verify_parameters(kind, patient=patient, appt=appt)


def _smsir_headers() -> dict[str, str]:
    if not settings.SMS_API_KEY:
        raise RuntimeError("SMS_API_KEY is empty")
    return {
        "X-API-KEY": settings.SMS_API_KEY,
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


class SMSDeliveryUncertain(RuntimeError):
    """The provider may have accepted the SMS, but confirmation was lost."""


def _smsir_post(url: str, **kwargs):
    """POST to SMS.ir while distinguishing definite rejection from ambiguity."""
    try:
        response = httpx.post(url, **kwargs)
    except (httpx.ConnectError, httpx.ConnectTimeout):
        # No connection was established: safe to classify as a definite failure.
        raise
    except httpx.TransportError as exc:
        # Read/write timeout or protocol failure may happen after provider acceptance.
        raise SMSDeliveryUncertain(
            f"sms.ir transport outcome is uncertain: {type(exc).__name__}"
        ) from exc

    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        if response.status_code >= 500:
            raise SMSDeliveryUncertain(
                f"sms.ir server response is ambiguous: HTTP {response.status_code}"
            ) from exc
        raise

    return response


def send_smsir_verify(
    phone: str,
    template_id: int,
    parameters: list[dict[str, str]],
    *,
    kind: str,
    patient_id: int | None = None,
    appointment_id: int | None = None,
) -> int | None:
    """Official SMS.ir Verify send: POST https://api.sms.ir/v1/send/verify

    Auth: ``X-API-KEY``. Body: mobile, templateId (int), parameters[{name,value}].
    Parameter values max 25 chars. Success when HTTP 200 and JSON ``status == 1``.
    Returns provider messageId when present; never logs the API key.
    Requires ``kind=``; patient kinds cannot bypass the central hard-deny gate.
    Docs: https://sms.ir/rest-api/
    """
    kind = assert_smsir_send_kind_allowed(kind)
    if kind == "admin_appointment":
        _assert_admin_appointment_destination(
            {
                "kind": kind,
                "phone": phone,
                "patient_id": patient_id,
                "appointment_id": appointment_id,
            }
        )
    elif kind == NOTIFY_BOOKING_ADMIN_KIND:
        _assert_notify_booking_admin_destination(phone)
    mobile = normalize_mobile(phone)
    if not mobile:
        raise RuntimeError("SMS recipient phone is empty")
    if not isinstance(template_id, int) or template_id <= 0:
        raise RuntimeError("sms.ir templateId must be a positive integer")
    if not parameters:
        raise RuntimeError("sms.ir verify parameters are empty")
    # Re-validate every value before the HTTP call.
    safe_params = [verify_param(p["name"], p["value"]) for p in parameters]
    r = _smsir_post(
        "https://api.sms.ir/v1/send/verify",
        headers=_smsir_headers(),
        json={
            "mobile": mobile,
            "templateId": template_id,
            "parameters": safe_params,
        },
        timeout=10.0,
    )
    try:
        payload = r.json()
    except ValueError as exc:
        raise SMSDeliveryUncertain("sms.ir verify returned non-JSON body") from exc
    status = payload.get("status")
    if status != 1:
        raise RuntimeError(f"sms.ir verify status {status}: {payload.get('message') or 'error'}")
    data = payload.get("data") or {}
    message_id = data.get("messageId")
    info(
        "sms.verify_sent",
        template_id=template_id,
        to=fingerprint(mobile),
        message_id=message_id if isinstance(message_id, int) else None,
    )
    return message_id if isinstance(message_id, int) else None


def send_smsir(
    phone: str,
    body: str,
    *,
    kind: str,
    patient_id: int | None = None,
    appointment_id: int | None = None,
) -> None:
    """Official SMS.ir REST bulk send: POST https://api.sms.ir/v1/send/bulk

    Auth: ``X-API-KEY`` header. Body: lineNumber (long), messageText, mobiles[].
    Success when HTTP 200 and JSON ``status == 1``. messageIds entry ``0`` means
    blacklist; ``null`` means invalid number / oversized text.
    Requires ``kind=``; patient kinds cannot bypass the central hard-deny gate.
    Docs: https://sms.ir/rest-api/
    """
    kind = assert_smsir_send_kind_allowed(kind)
    if kind == "admin_appointment":
        _assert_admin_appointment_destination(
            {
                "kind": kind,
                "phone": phone,
                "patient_id": patient_id,
                "appointment_id": appointment_id,
            }
        )
    elif kind == "admin_patient_registered":
        _assert_admin_patient_registered_destination(
            {
                "kind": kind,
                "phone": phone,
                "patient_id": patient_id,
                "appointment_id": appointment_id,
            }
        )
    elif kind == NOTIFY_BOOKING_ADMIN_KIND:
        _assert_notify_booking_admin_destination(phone)
    mobile = normalize_mobile(phone)
    if not mobile:
        raise RuntimeError("SMS recipient phone is empty")
    r = _smsir_post(
        "https://api.sms.ir/v1/send/bulk",
        headers=_smsir_headers(),
        json={
            "lineNumber": _smsir_line_number(),
            "messageText": body,
            "mobiles": [mobile],
        },
        timeout=10.0,
    )
    try:
        payload = r.json()
    except ValueError as exc:
        raise SMSDeliveryUncertain("sms.ir returned non-JSON body") from exc
    status = payload.get("status")
    if status != 1:
        raise RuntimeError(f"sms.ir status {status}: {payload.get('message') or 'error'}")
    data = payload.get("data") or {}
    ids = data.get("messageIds")
    if isinstance(ids, list) and ids:
        first = ids[0]
        if first == 0:
            raise RuntimeError("sms.ir rejected recipient (blacklist)")
        if first is None:
            raise RuntimeError("sms.ir rejected recipient (invalid number or text)")


def _assert_admin_appointment_destination(msg: dict) -> None:
    """Hard gate: admin_appointment may only go to ADMIN_NOTIFICATION_PHONE."""
    admin = normalize_mobile(settings.ADMIN_NOTIFICATION_PHONE or "")
    if not admin:
        raise RuntimeError("ADMIN_NOTIFICATION_PHONE is empty")
    dest = normalize_mobile(str(msg.get("phone") or ""))
    if dest != admin:
        raise RuntimeError("admin_appointment recipient is not ADMIN_NOTIFICATION_PHONE")
    patient = _load_patient(msg.get("patient_id"))
    if patient is None:
        appt = _load_appointment(msg.get("appointment_id"))
        if appt is not None:
            patient = _load_patient(appt.get("patient_id"))
    if patient:
        patient_phone = normalize_mobile(str(patient.get("phone") or ""))
        if patient_phone and patient_phone == admin:
            raise RuntimeError("ADMIN_NOTIFICATION_PHONE must not equal the patient phone")


def _assert_admin_patient_registered_destination(msg: dict) -> None:
    """Hard gate: admin_patient_registered may only go to ADMIN_NOTIFICATION_PHONE."""
    admin = normalize_mobile(settings.ADMIN_NOTIFICATION_PHONE or "")
    if not admin:
        raise RuntimeError("ADMIN_NOTIFICATION_PHONE is empty")
    dest = normalize_mobile(str(msg.get("phone") or ""))
    if dest != admin:
        raise RuntimeError("admin_patient_registered recipient is not ADMIN_NOTIFICATION_PHONE")
    patient = _load_patient(msg.get("patient_id"))
    if patient:
        patient_phone = normalize_mobile(str(patient.get("phone") or ""))
        if patient_phone and patient_phone == admin:
            raise RuntimeError("ADMIN_NOTIFICATION_PHONE must not equal the patient phone")


def _assert_notify_booking_admin_destination(phone: str) -> None:
    """Hard gate: notify_booking_admin may only go to ADMIN_NOTIFICATION_PHONE."""
    admin = normalize_mobile(settings.ADMIN_NOTIFICATION_PHONE or "")
    if not admin:
        raise RuntimeError("ADMIN_NOTIFICATION_PHONE is empty")
    dest = normalize_mobile(phone or "")
    if not dest or dest != admin:
        raise RuntimeError("notify_booking_admin recipient is not ADMIN_NOTIFICATION_PHONE")


def send_smsir_for_message(msg: dict) -> None:
    """Deliver one queued row via Verify when mapped, otherwise bulk text.

    Templated kinds must not silently fall back to free-text bulk — incomplete
    patient/appointment rows fail the delivery attempt so retry can surface the error.
    """
    if not _row_live_eligible(msg):
        raise RuntimeError("sms.ir blocked: sms_messages row is not live_eligible")
    kind = msg.get("kind") or ""
    if not kind_may_use_smsir(kind):
        raise RuntimeError(f"sms.ir kind {kind!r} is not allowlisted")
    if kind == "admin_appointment":
        _assert_admin_appointment_destination(msg)
    if kind == "admin_patient_registered":
        _assert_admin_patient_registered_destination(msg)
    if kind in VERIFY_TEMPLATES:
        built = verify_payload_for_message(msg)
        if built is None:
            raise RuntimeError(f"sms.ir verify mapping missing for kind {kind!r}")
        template_id, parameters = built
        send_smsir_verify(
            msg["phone"],
            template_id,
            parameters,
            kind=kind,
            patient_id=msg.get("patient_id"),
            appointment_id=msg.get("appointment_id"),
        )
        return
    send_smsir(
        msg["phone"],
        msg["body"],
        kind=kind,
        patient_id=msg.get("patient_id"),
        appointment_id=msg.get("appointment_id"),
    )


def _smsir_providers_entry_blocked(phone: str, body: str) -> None:
    """PROVIDERS['smsir'] must not offer an unguarded (phone, body) send."""
    raise RuntimeError(
        "SMS_PROVIDER=smsir cannot send via PROVIDERS entry; "
        "use send_smsir(..., kind=...) or sms.deliver()"
    )


PROVIDERS = {
    "file": _send_file,
    "webhook": _send_webhook,
    "kavenegar": _send_kavenegar,
    "smsir": _smsir_providers_entry_blocked,
}


def dispatch(phone: str, body: str, *, kind: str) -> None:
    """Direct send via ``SMS_PROVIDER`` — still centrally gated for smsir.

    Deprecated for new call sites; prefer ``queue``/``deliver``. Requires ``kind=``.
    """
    if settings.SMS_PROVIDER == "smsir":
        send_smsir(phone, body, kind=kind)
        return
    send = PROVIDERS.get(settings.SMS_PROVIDER)
    if send is None:
        raise RuntimeError(f"unknown SMS provider {settings.SMS_PROVIDER!r}")
    send(phone, body)


# --------------------------------------------------------------------------
# queue
# --------------------------------------------------------------------------
def _patient_has_service_sms_consent(patient_id: int) -> bool:
    rows = repo.select(SYSTEM, "patients", where="id = ?", params=[patient_id], limit=1)
    return bool(rows and rows[0].get("sms_service_consent", 0))


def _row_live_eligible(row: dict | None) -> bool:
    """Fail-closed: only explicit 1/true may use deliver/retry/live provider paths."""
    if not row:
        return False
    value = row.get("live_eligible", 0)
    return value == 1 or value is True


def queue(
    phone: str,
    body: str,
    kind: str,
    *,
    patient_id: int | None = None,
    appointment_id: int | None = None,
) -> int:
    # Patient-facing SMS is opt-in only. Admin notifications have no patient_id.
    if patient_id is not None and not _patient_has_service_sms_consent(patient_id):
        return 0
    now = _now()
    return repo.insert(
        SYSTEM,
        "sms_messages",
        {
            "patient_id": patient_id,
            "appointment_id": appointment_id,
            "phone": phone,
            "kind": kind,
            "body": body[:600],
            "provider": settings.SMS_PROVIDER,
            "live_eligible": 1,
            "updated_at": now,
        },
    )


def ensure_admin_appointment(
    phone: str,
    body: str,
    appointment_id: int,
) -> int:
    """Insert one live_eligible admin_appointment row, or return the existing live id.

    Uniqueness is ``idx_sms_admin_appointment_live_unique`` (live_eligible=1 only).
    Frozen pre-activation rows (live_eligible=0) are never updated, deleted, or returned;
    a new eligible row may coexist for the same appointment.
    """
    now = _now()
    with repo.tx() as conn:
        conn.execute(
            "INSERT INTO sms_messages("
            " patient_id, appointment_id, phone, kind, body, status, provider,"
            " attempts, last_error, sent_at, created_at, updated_at, live_eligible)"
            " VALUES (NULL, ?, ?, 'admin_appointment', ?, 'pending', ?, 0, '', NULL, ?, ?, 1)"
            " ON CONFLICT(appointment_id)"
            " WHERE kind = 'admin_appointment'"
            "   AND appointment_id IS NOT NULL"
            "   AND live_eligible = 1"
            " DO NOTHING",
            (appointment_id, phone, body[:600], settings.SMS_PROVIDER, now, now),
        )
        row = conn.execute(
            "SELECT id FROM sms_messages"
            " WHERE appointment_id = ? AND kind = 'admin_appointment' AND live_eligible = 1",
            (appointment_id,),
        ).fetchone()
    if not row:
        raise RuntimeError("admin_appointment live row missing after upsert")
    return int(row["id"])


def ensure_admin_patient_registered(
    phone: str,
    body: str,
    patient_id: int,
) -> int:
    """Insert one live_eligible admin_patient_registered row, or return the existing live id.

    Uniqueness is ``idx_sms_admin_patient_registered_live_unique`` (live_eligible=1 only).
    """
    now = _now()
    with repo.tx() as conn:
        conn.execute(
            "INSERT INTO sms_messages("
            " patient_id, appointment_id, phone, kind, body, status, provider,"
            " attempts, last_error, sent_at, created_at, updated_at, live_eligible)"
            " VALUES (?, NULL, ?, 'admin_patient_registered', ?, 'pending', ?, 0, '', NULL, ?, ?, 1)"
            " ON CONFLICT(patient_id)"
            " WHERE kind = 'admin_patient_registered'"
            "   AND patient_id IS NOT NULL"
            "   AND live_eligible = 1"
            " DO NOTHING",
            (patient_id, phone, body[:600], settings.SMS_PROVIDER, now, now),
        )
        row = conn.execute(
            "SELECT id FROM sms_messages"
            " WHERE patient_id = ? AND kind = 'admin_patient_registered'"
            "   AND live_eligible = 1",
            (patient_id,),
        ).fetchone()
    if not row:
        raise RuntimeError("admin_patient_registered live row missing after upsert")
    return int(row["id"])


def claim_for_send(message_id: int) -> dict | None:
    """Atomically claim only pending/failed rows; never reclaim a sending row."""
    now = _now()
    with repo.tx() as conn:
        cur = conn.execute(
            "UPDATE sms_messages"
            " SET status = 'sending', updated_at = ?, last_error = ''"
            " WHERE id = ? AND live_eligible = 1"
            " AND status IN ('pending', 'failed')",
            (now, message_id),
        )
        if cur.rowcount != 1:
            return None
        row = conn.execute("SELECT * FROM sms_messages WHERE id = ?", (message_id,)).fetchone()
    return dict(row) if row else None


def _finalize_sms_success(message_id: int, msg: dict, provider: str, attempt: int) -> None:
    """Atomically record SMS cost and mark the message sent."""
    unit, cap, _ = budget.CATALOG[RESOURCE]
    month = budget.month_key()
    cost = unit
    reference = f"sms_message:{message_id}"
    now = _now()
    alert = False

    with repo.tx() as conn:
        row = conn.execute(
            "SELECT status FROM sms_messages WHERE id = ?",
            (message_id,),
        ).fetchone()

        if not row or row["status"] != "sending":
            raise RuntimeError("SMS claim changed before success finalization")

        before = float(
            conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0) AS total "
                "FROM cost_events WHERE resource = ? AND month = ?",
                (RESOURCE, month),
            ).fetchone()["total"]
        )

        inserted = (
            conn.execute(
                "INSERT OR IGNORE INTO cost_events "
                "(resource, units, unit_cost, cost_usd, month, reference) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (RESOURCE, 1.0, unit, cost, month, reference),
            ).rowcount
            == 1
        )

        cur = conn.execute(
            "UPDATE sms_messages SET "
            "status = 'sent', sent_at = ?, attempts = ?, last_error = '', "
            "provider = ?, updated_at = ? "
            "WHERE id = ? AND status = 'sending' AND live_eligible = 1",
            (now, attempt, provider, now, message_id),
        )
        if cur.rowcount != 1:
            raise RuntimeError("SMS success status update affected no row")

        threshold = cap * settings.BUDGET_ALERT_AT
        alert = inserted and before < threshold <= before + cost

    if alert:
        try:
            tracking.notify(
                "budget_alert",
                f"{RESOURCE} crossed {int(settings.BUDGET_ALERT_AT * 100)}% of its monthly cap",
                resource=RESOURCE,
                spent_usd=round(before + cost, 4),
                cap_usd=cap,
            )
        except Exception as exc:  # noqa: BLE001
            warn("sms.budget_alert_failed", exc_type=type(exc).__name__)

    info("cost.recorded", resource=RESOURCE, units=1.0, cost_usd=round(cost, 6))


def deliver(message_id: int, *, attempts: int = 2) -> bool:
    rows = repo.select(SYSTEM, "sms_messages", where="id = ?", params=[message_id], limit=1)
    if not rows:
        return False
    if rows[0]["status"] == "sent":
        return True
    if rows[0]["status"] == "logged":
        # Local file sink only — not a live delivery; do not reclaim/retry as sent.
        return False
    # Pre-activation backlog: never send and never mutate status/attempts/body.
    if not _row_live_eligible(rows[0]):
        return False

    # A stale sending row may already have reached the provider. Never resend it.
    if rows[0]["status"] == "sending" and rows[0]["updated_at"] < _stale_before():
        repo.update(
            SYSTEM,
            "sms_messages",
            {
                "status": "uncertain",
                "last_error": "stale sending claim: provider outcome unknown",
                "updated_at": _now(),
            },
            where="id = ? AND live_eligible = 1 AND status = 'sending'",
            params=[message_id],
        )
        return False

    if rows[0]["status"] == "uncertain":
        return False

    patient_id = rows[0].get("patient_id")
    kind = rows[0].get("kind") or ""
    if (
        patient_id is not None
        and kind not in ADMIN_SMS_KINDS
        and not _patient_has_service_sms_consent(patient_id)
    ):
        # Suppress legacy/pending messages too; do not retry them if consent is
        # later granted, because consent must not retroactively authorize old SMS.
        repo.update(
            SYSTEM,
            "sms_messages",
            {
                "status": "failed",
                "attempts": 10,
                "last_error": "suppressed: no recorded service SMS consent",
                "updated_at": _now(),
            },
            where="id = ?",
            params=[message_id],
        )
        return False

    msg = claim_for_send(message_id)
    if msg is None:
        # Another worker is sending, or already finished — never send twice.
        again = repo.select(SYSTEM, "sms_messages", where="id = ?", params=[message_id], limit=1)
        return bool(again and again[0]["status"] == "sent")

    send = PROVIDERS.get(settings.SMS_PROVIDER)
    if send is None:
        repo.update(
            SYSTEM,
            "sms_messages",
            {
                "status": "failed",
                "last_error": f"unknown provider {settings.SMS_PROVIDER!r}",
                "updated_at": _now(),
            },
            where="id = ?",
            params=[message_id],
        )
        return False

    # layer 06 — never spend past the monthly cap
    try:
        budget.guard(RESOURCE, 1.0)
    except BudgetExceeded as exc:
        repo.update(
            SYSTEM,
            "sms_messages",
            {"status": "failed", "last_error": str(exc)[:400], "updated_at": _now()},
            where="id = ?",
            params=[message_id],
        )
        tracking.notify(
            "sms_budget_blocked", "an SMS was not sent: cap reached", sms_kind=msg["kind"]
        )
        return False

    last_err = ""
    kind = msg.get("kind") or ""
    use_smsir = settings.SMS_PROVIDER == "smsir" and kind_may_use_smsir(kind)
    # Non-allowlisted kinds never touch SMS.ir — force the local file sink.
    # That path is NOT a live delivery: status becomes "logged" and deliver() returns False
    # so API sms_sent stays honest.
    sink_only = settings.SMS_PROVIDER == "smsir" and not use_smsir
    effective_provider = "smsir" if use_smsir else ("file" if sink_only else settings.SMS_PROVIDER)
    for i in range(attempts):
        try:
            if use_smsir:
                send_smsir_for_message(msg)
            elif sink_only:
                _send_file(msg["phone"], msg["body"])
            else:
                send(msg["phone"], msg["body"])

        except SMSDeliveryUncertain as exc:
            last_err = f"{type(exc).__name__}: {exc}"[:400]
            repo.update(
                SYSTEM,
                "sms_messages",
                {
                    "status": "uncertain",
                    "attempts": msg["attempts"] + i + 1,
                    "last_error": last_err,
                    "provider": effective_provider,
                    "updated_at": _now(),
                },
                where="id = ? AND status = 'sending'",
                params=[message_id],
            )
            warn("sms.delivery_uncertain", kind=kind, provider=effective_provider)
            return False

        except Exception as exc:  # noqa: BLE001 — definite gateway failures may be retried
            last_err = f"{type(exc).__name__}: {exc}"[:400]
            warn("sms.attempt_failed", kind=kind, attempt=i + 1, exc_type=type(exc).__name__)
            continue

        if sink_only:
            repo.update(
                SYSTEM,
                "sms_messages",
                {
                    "status": "logged",
                    "sent_at": None,
                    "attempts": msg["attempts"] + i + 1,
                    "last_error": "sms.ir skipped: kind not allowlisted (local file sink only)",
                    "provider": "file",
                    "updated_at": _now(),
                },
                where="id = ?",
                params=[message_id],
            )
            info(
                "sms.logged_local",
                sms_kind=kind,
                provider="file",
                to=fingerprint(msg["phone"]),
                smsir_allowlisted=False,
            )
            return False

        # Provider accepted the request. Never retry a DB finalization failure.
        try:
            _finalize_sms_success(
                message_id,
                msg,
                effective_provider,
                msg["attempts"] + i + 1,
            )
        except Exception as exc:  # noqa: BLE001 — provider may already have accepted SMS
            last_err = f"success finalization failed: {type(exc).__name__}: {exc}"[:400]
            try:
                repo.update(
                    SYSTEM,
                    "sms_messages",
                    {
                        "status": "uncertain",
                        "last_error": last_err,
                        "provider": effective_provider,
                        "updated_at": _now(),
                    },
                    where="id = ? AND status = 'sending'",
                    params=[message_id],
                )
            except Exception as mark_exc:  # noqa: BLE001
                warn("sms.uncertain_mark_failed", exc_type=type(mark_exc).__name__)

            warn("sms.finalization_uncertain", kind=kind, provider=effective_provider)
            return False

        info(
            "sms.sent",
            sms_kind=kind,
            provider=effective_provider,
            to=fingerprint(msg["phone"]),
            via_verify=bool(use_smsir and kind in VERIFY_TEMPLATES),
            smsir_allowlisted=use_smsir,
        )
        return True

    repo.update(
        SYSTEM,
        "sms_messages",
        {
            "status": "failed",
            "attempts": msg["attempts"] + attempts,
            "last_error": last_err,
            "updated_at": _now(),
        },
        where="id = ?",
        params=[message_id],
    )
    tracking.notify(
        "sms_delivery_failed",
        "an SMS could not be delivered",
        sms_kind=msg["kind"],
        error=last_err[:120],
    )
    return False


def send_now(
    phone: str,
    body: str,
    kind: str,
    *,
    patient_id: int | None = None,
    appointment_id: int | None = None,
) -> tuple[int, bool]:
    mid = queue(phone, body, kind, patient_id=patient_id, appointment_id=appointment_id)
    if not mid:
        return 0, False
    return mid, deliver(mid)


def retry_failed(limit: int = 20) -> dict[str, int]:
    stale = _stale_before()

    # A stale in-flight request may have been accepted by the gateway.
    # Freeze it as uncertain; only definite failures are safe to retry.
    with repo.tx() as conn:
        conn.execute(
            "UPDATE sms_messages"
            " SET status = 'uncertain',"
            " last_error = 'stale sending claim: provider outcome unknown',"
            " updated_at = ?"
            " WHERE live_eligible = 1 AND status = 'sending' AND updated_at < ?",
            (_now(), stale),
        )

    rows = repo.select(
        SYSTEM,
        "sms_messages",
        where="live_eligible = 1 AND status = 'failed' AND attempts < 10",
        order_by="created_at",
        limit=limit,
    )
    ok = sum(1 for r in rows if deliver(r["id"], attempts=1))
    return {"retried": len(rows), "sent": ok, "failed": len(rows) - ok}
