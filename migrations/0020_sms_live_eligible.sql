-- 0020_sms_live_eligible.sql — forward only.
-- Marks which queued sms_messages rows may ever hit a live provider path.
-- Existing rows receive DEFAULT 0 (frozen pre-activation backlog).
-- New inserts from queue / ensure_admin_appointment set live_eligible = 1.
-- Does not delete, rewrite, or change status of prior messages.

ALTER TABLE sms_messages ADD COLUMN live_eligible INTEGER NOT NULL DEFAULT 0
    CHECK (live_eligible IN (0, 1));
