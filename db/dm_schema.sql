-- Social Scheduler DM AI Customer Support Module Schema (Phase 2)
-- Designed to coexist in SOCIAL_STATE_DIR/social.sqlite (SQLite WAL).
-- Runtime MUST execute:
--   PRAGMA journal_mode = WAL;
--   PRAGMA busy_timeout = 5000;
--   PRAGMA foreign_keys = ON;
--
-- Privacy requirement:
--   DM content may contain PII; this database MUST reside strictly on the
--   organization's own local host filesystem and NEVER be replicated to
--   third-party logging or SaaS analytics services.

CREATE TABLE IF NOT EXISTS dm_messages (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    platform          TEXT    NOT NULL CHECK (platform IN ('line', 'fb', 'ig')),
    channel_key       TEXT    NOT NULL DEFAULT '',
    external_msg_id   TEXT    NOT NULL CHECK (length(external_msg_id) > 0),
    sender_id_hash    TEXT    NOT NULL CHECK (length(sender_id_hash) > 0),
    sender_label      TEXT    NOT NULL DEFAULT '',
    message_text      TEXT    NOT NULL,
    category          TEXT    NOT NULL CHECK (category IN ('faq', 'human', 'spam')),
    faq_id            TEXT    NOT NULL DEFAULT '',
    confidence        REAL    NOT NULL DEFAULT 0.0 CHECK (confidence >= 0.0 AND confidence <= 1.0),
    auto_replied      INTEGER NOT NULL DEFAULT 0 CHECK (auto_replied IN (0, 1)),
    reply_text        TEXT    NOT NULL DEFAULT '',
    suggested_reply   TEXT    NOT NULL DEFAULT '',
    escalation_reason TEXT    NOT NULL DEFAULT '',
    handler_name      TEXT    NOT NULL DEFAULT '',
    status             TEXT    NOT NULL CHECK (status IN (
                           'received',
                           'processing',
                           'replying',
                           'auto_replied',
                           'escalated',
                           'human_replied',
                           'ignored_spam',
                           'failed',
                           'dead'
                       )),
    claimed_at         TEXT    NOT NULL DEFAULT '',
    reply_attempted_at TEXT    NOT NULL DEFAULT '',
    retry_attempts     INTEGER NOT NULL DEFAULT 0 CHECK (retry_attempts >= 0),
    next_retry_at      TEXT    NOT NULL DEFAULT '',
    received_at        TEXT    NOT NULL,
    replied_at         TEXT    NOT NULL DEFAULT '',
    updated_at         TEXT    NOT NULL,
    UNIQUE (platform, external_msg_id)
);

CREATE INDEX IF NOT EXISTS idx_dm_messages_status_received
    ON dm_messages (status, received_at);

CREATE INDEX IF NOT EXISTS idx_dm_messages_status_retry
    ON dm_messages (status, next_retry_at, updated_at);

CREATE INDEX IF NOT EXISTS idx_dm_messages_platform_category
    ON dm_messages (platform, category, received_at);

CREATE INDEX IF NOT EXISTS idx_dm_messages_sender_hash
    ON dm_messages (platform, sender_id_hash, received_at);

CREATE TABLE IF NOT EXISTS dm_audit_logs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    dm_message_id INTEGER NOT NULL REFERENCES dm_messages(id) ON DELETE RESTRICT,
    actor         TEXT    NOT NULL,
    action        TEXT    NOT NULL CHECK (action IN (
                      'receive',
                      'retry_resume',
                      'classify',
                      'force_human_guard',
                      'reply_prepare',
                      'auto_reply_ok',
                      'auto_reply_fail',
                      'escalate_tg_ok',
                      'escalate_tg_fail',
                      'escalate_dead',
                      'dead_letter_alert_ok',
                      'dead_letter_alert_fail',
                      'dead_letter_alert_missing',
                      'human_reply',
                      'ignore_spam'
                  )),
    detail        TEXT    NOT NULL DEFAULT '',
    created_at    TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_dm_audit_logs_msg
    ON dm_audit_logs (dm_message_id, created_at);

-- Immutability guards: dm_audit_logs is strictly append-only.
CREATE TRIGGER IF NOT EXISTS trg_dm_audit_logs_no_update
BEFORE UPDATE ON dm_audit_logs
BEGIN
    SELECT RAISE(ABORT, 'dm_audit_logs is append-only: UPDATE forbidden');
END;

CREATE TRIGGER IF NOT EXISTS trg_dm_audit_logs_no_delete
BEFORE DELETE ON dm_audit_logs
BEGIN
    SELECT RAISE(ABORT, 'dm_audit_logs is append-only: DELETE forbidden');
END;

CREATE TRIGGER IF NOT EXISTS trg_dm_audit_logs_no_replace
BEFORE INSERT ON dm_audit_logs
WHEN NEW.id IS NOT NULL AND EXISTS (SELECT 1 FROM dm_audit_logs WHERE id = NEW.id)
BEGIN
    SELECT RAISE(ABORT, 'dm_audit_logs is append-only: INSERT OR REPLACE forbidden');
END;
