-- Social Scheduler SQLite Schema (Phase 1 / W1)
-- Runtime MUST execute:
--   PRAGMA journal_mode = WAL;
--   PRAGMA busy_timeout = 5000;
--   PRAGMA foreign_keys = ON;
--
-- Storage requirement:
--   SOCIAL_STATE_DIR/social.sqlite MUST reside on a local filesystem (never NFS/SMB).
--   Backups MUST use `sqlite3 .backup` or `VACUUM INTO`, never raw file copy.

CREATE TABLE IF NOT EXISTS social_posts (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    title             TEXT    NOT NULL CHECK (length(title) > 0 AND length(title) <= 60),
    body              TEXT    NOT NULL CHECK (length(body) > 0),
    ig_body_override  TEXT    NOT NULL DEFAULT '' CHECK (length(ig_body_override) <= 2200),
    link_url          TEXT    NOT NULL DEFAULT '',
    image_object_key  TEXT    NOT NULL DEFAULT '',
    image_public_url  TEXT    NOT NULL DEFAULT '',
    is_routine        INTEGER NOT NULL DEFAULT 0 CHECK (is_routine IN (0, 1)),
    routine_category  TEXT    NOT NULL DEFAULT '',
    status            TEXT    NOT NULL CHECK (status IN (
                          'draft',
                          'pending_approval',
                          'scheduled',
                          'publishing',
                          'published',
                          'partial_failed',
                          'failed',
                          'cancelled'
                      )),
    scheduled_at      TEXT    NOT NULL,
    created_by        TEXT    NOT NULL,
    updated_by        TEXT    NOT NULL,
    submitted_at      TEXT    NOT NULL DEFAULT '',
    approved_by       TEXT    NOT NULL DEFAULT '',
    approved_at       TEXT    NOT NULL DEFAULT '',
    approval_type     TEXT    NOT NULL DEFAULT '' CHECK (approval_type IN ('', 'self_routine', 'approver')),
    rejected_reason   TEXT    NOT NULL DEFAULT '',
    created_at        TEXT    NOT NULL,
    updated_at        TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_social_posts_status_scheduled
    ON social_posts (status, scheduled_at);

CREATE INDEX IF NOT EXISTS idx_social_posts_approval_type
    ON social_posts (approval_type, approved_at);

CREATE TABLE IF NOT EXISTS social_post_targets (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id             INTEGER NOT NULL REFERENCES social_posts(id) ON DELETE CASCADE,
    channel_key         TEXT    NOT NULL,
    platform            TEXT    NOT NULL CHECK (platform IN ('fb', 'ig', 'threads', 'telegram', 'discord')),
    target_status       TEXT    NOT NULL CHECK (target_status IN (
                            'pending',
                            'dispatching',
                            'published',
                            'failed',
                            'cancelled'
                        )),
    idempotency_key     TEXT    NOT NULL UNIQUE,
    attempt_count       INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    remote_container_id TEXT    NOT NULL DEFAULT '',
    remote_post_id      TEXT    NOT NULL DEFAULT '',
    remote_post_url     TEXT    NOT NULL DEFAULT '',
    error_code          TEXT    NOT NULL DEFAULT '',
    error_message       TEXT    NOT NULL DEFAULT '',
    published_at        TEXT    NOT NULL DEFAULT '',
    last_attempt_at     TEXT    NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_social_post_targets_post_status
    ON social_post_targets (post_id, target_status);

CREATE INDEX IF NOT EXISTS idx_social_post_targets_status
    ON social_post_targets (target_status);

CREATE TABLE IF NOT EXISTS social_audit_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id     INTEGER NOT NULL,
    actor_email TEXT    NOT NULL,
    actor_role  TEXT    NOT NULL CHECK (actor_role IN ('approver', 'editor', 'system')),
    action      TEXT    NOT NULL CHECK (action IN (
                    'create',
                    'edit',
                    'submit',
                    'approve_self',
                    'approve_approver',
                    'reject',
                    'edit_after_approve',
                    'reschedule',
                    'cancel',
                    'dispatch_ok',
                    'dispatch_fail',
                    'retry'
                )),
    from_status TEXT    NOT NULL DEFAULT '',
    to_status   TEXT    NOT NULL DEFAULT '',
    note        TEXT    NOT NULL DEFAULT '',
    created_at  TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_social_audit_logs_post
    ON social_audit_logs (post_id, created_at);

CREATE INDEX IF NOT EXISTS idx_social_audit_logs_action
    ON social_audit_logs (action, created_at);

-- Immutability guards: social_audit_logs is strictly append-only.
CREATE TRIGGER IF NOT EXISTS trg_social_audit_logs_no_update
BEFORE UPDATE ON social_audit_logs
BEGIN
    SELECT RAISE(ABORT, 'social_audit_logs is append-only: UPDATE forbidden');
END;

CREATE TRIGGER IF NOT EXISTS trg_social_audit_logs_no_delete
BEFORE DELETE ON social_audit_logs
BEGIN
    SELECT RAISE(ABORT, 'social_audit_logs is append-only: DELETE forbidden');
END;
