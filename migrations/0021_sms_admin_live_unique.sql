-- 0021_sms_admin_live_unique.sql — forward only.
-- Allow one live_eligible=1 admin_appointment row per appointment while keeping
-- pre-activation frozen rows (live_eligible=0) untouched and unsendable.
-- Does not UPDATE or DELETE existing sms_messages rows.

DROP INDEX IF EXISTS idx_sms_admin_appointment_unique;

CREATE UNIQUE INDEX idx_sms_admin_appointment_live_unique
    ON sms_messages(appointment_id)
    WHERE kind = 'admin_appointment'
      AND appointment_id IS NOT NULL
      AND live_eligible = 1;
