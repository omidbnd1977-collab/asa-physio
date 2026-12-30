-- Forward-only permission catalogue expansion. 0023 is reserved by a deployed
-- migration outside this repository; never rewrite existing migrations.
-- Preserve existing grants, including the two capabilities historically bundled
-- with messages.view. Newly delegable actions are NOT granted automatically.
CREATE TABLE staff_permissions_new (
    user_id    INTEGER NOT NULL REFERENCES admin_users(id) ON DELETE CASCADE,
    permission TEXT    NOT NULL CHECK (permission IN (
                   'patients.view', 'patients.create', 'patients.edit',
                   'appointments.view', 'appointments.create', 'appointments.move',
                   'appointments.cancel', 'messages.view', 'reception.queue',
                   'clinical.record', 'files.manage', 'appointments.status',
                   'appointments.remind', 'closed_days.manage', 'feedback.manage',
                   'requests.manage', 'sms.inbound.view', 'sms.outbound.view',
                   'sms.retry', 'catalog.manage', 'metrics.view')),
    PRIMARY KEY (user_id, permission)
);
INSERT INTO staff_permissions_new (user_id, permission)
SELECT user_id, permission FROM staff_permissions;
INSERT OR IGNORE INTO staff_permissions_new (user_id, permission)
SELECT user_id, 'requests.manage' FROM staff_permissions WHERE permission = 'messages.view';
INSERT OR IGNORE INTO staff_permissions_new (user_id, permission)
SELECT user_id, 'sms.inbound.view' FROM staff_permissions WHERE permission = 'messages.view';
DROP TABLE staff_permissions;
ALTER TABLE staff_permissions_new RENAME TO staff_permissions;
