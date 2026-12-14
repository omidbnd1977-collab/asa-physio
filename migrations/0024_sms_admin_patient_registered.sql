-- 0024_sms_admin_patient_registered.sql — forward only.
-- Allow kind admin_patient_registered on sms_messages and one live row per patient.
-- Does not UPDATE or DELETE existing sms_messages rows.

CREATE TABLE sms_messages_new (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id     INTEGER NULL REFERENCES patients(id) ON DELETE SET NULL,
    appointment_id INTEGER NULL REFERENCES appointments(id) ON DELETE SET NULL,
    phone          TEXT NOT NULL
                   CHECK (phone GLOB '09[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]'),
    kind           TEXT NOT NULL CHECK (kind IN (
                       'registered', 'booked', 'rescheduled', 'cancelled',
                       'followup', 'confirm_request', 'custom',
                       'welcome_back', 'session_logged', 'admin_appointment',
                       'admin_patient_registered')),
    body           TEXT NOT NULL CHECK (length(body) BETWEEN 1 AND 600),
    status         TEXT NOT NULL DEFAULT 'pending'
                   CHECK (status IN (
                       'pending', 'sending', 'sent', 'failed', 'logged', 'uncertain')),
    provider       TEXT NOT NULL DEFAULT '',
    attempts       INTEGER NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND 20),
    last_error     TEXT NOT NULL DEFAULT '' CHECK (length(last_error) <= 400),
    sent_at        TEXT NULL,
    created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    live_eligible  INTEGER NOT NULL DEFAULT 0 CHECK (live_eligible IN (0, 1))
);

INSERT INTO sms_messages_new (
    id, patient_id, appointment_id, phone, kind, body, status, provider,
    attempts, last_error, sent_at, created_at, updated_at, live_eligible
)
SELECT
    id, patient_id, appointment_id, phone, kind, body, status, provider,
    attempts, last_error, sent_at, created_at, updated_at, live_eligible
FROM sms_messages;

DROP TABLE sms_messages;
ALTER TABLE sms_messages_new RENAME TO sms_messages;

CREATE INDEX idx_sms_patient
    ON sms_messages(patient_id, created_at DESC);

CREATE INDEX idx_sms_status
    ON sms_messages(status, created_at);

CREATE UNIQUE INDEX idx_sms_admin_appointment_live_unique
    ON sms_messages(appointment_id)
    WHERE kind = 'admin_appointment'
      AND appointment_id IS NOT NULL
      AND live_eligible = 1;

CREATE UNIQUE INDEX idx_sms_admin_patient_registered_live_unique
    ON sms_messages(patient_id)
    WHERE kind = 'admin_patient_registered'
      AND patient_id IS NOT NULL
      AND live_eligible = 1;
