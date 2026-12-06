-- 0023_appointment_documents.sql — forward only.
-- Per-visit medical documents attached to an appointment (not the patient row).
-- Registration-time med_photo / mri_file / mri_link on patients stay untouched.

CREATE TABLE appointment_documents (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    public_id       TEXT    NOT NULL UNIQUE CHECK (length(public_id) = 10),
    appointment_id  INTEGER NOT NULL REFERENCES appointments(id) ON DELETE CASCADE,
    patient_id      INTEGER NOT NULL REFERENCES patients(id) ON DELETE CASCADE,
    kind            TEXT    NOT NULL
                            CHECK (kind IN ('med_photo', 'mri_link', 'other')),
    stored_name     TEXT    NOT NULL DEFAULT '' CHECK (length(stored_name) <= 120),
    mri_link        TEXT    NOT NULL DEFAULT '' CHECK (length(mri_link) <= 500),
    original_name   TEXT    NOT NULL DEFAULT '' CHECK (length(original_name) <= 180),
    content_type    TEXT    NOT NULL DEFAULT '' CHECK (length(content_type) <= 80),
    size_bytes      INTEGER NOT NULL DEFAULT 0 CHECK (size_bytes >= 0),
    created_by      TEXT    NOT NULL DEFAULT 'patient'
                            CHECK (created_by IN ('patient', 'staff')),
    created_at      TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    CHECK (
        (kind = 'mri_link' AND length(trim(mri_link)) > 0 AND stored_name = '')
        OR
        (kind != 'mri_link' AND length(trim(stored_name)) > 0 AND mri_link = '')
    )
);
CREATE INDEX idx_appt_docs_appt ON appointment_documents(appointment_id, created_at);
CREATE INDEX idx_appt_docs_patient ON appointment_documents(patient_id, created_at DESC);
