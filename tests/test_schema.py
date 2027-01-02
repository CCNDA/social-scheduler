#!/usr/bin/env python3
"""Verify SQLite schema creation, constraints, and append-only audit log triggers."""
import pathlib
import sqlite3
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCHEMA_PATH = ROOT / "db" / "schema.sql"


def open_test_db(db_path: pathlib.Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    return conn


def test_schema_and_immutability():
    assert SCHEMA_PATH.exists(), "Missing db/schema.sql"
    with tempfile.TemporaryDirectory() as tmp:
        db_file = pathlib.Path(tmp) / "social.sqlite"
        conn = open_test_db(db_file)
        try:
            # 1. Insert a valid post
            cur = conn.execute(
                """
                INSERT INTO social_posts (
                    title, body, is_routine, routine_category, status,
                    scheduled_at, created_by, updated_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "Sample scheduled post",
                    "First paragraph.\n\nSecond paragraph.",
                    1,
                    "event_digest",
                    "scheduled",
                    "2026-12-10T19:00:00+08:00",
                    "editor@example.org",
                    "editor@example.org",
                    "2026-12-08T19:00:00+08:00",
                    "2026-12-08T19:00:00+08:00",
                ),
            )
            post_id = cur.lastrowid

            # 2. Target idempotency_key uniqueness
            conn.execute(
                """
                INSERT INTO social_post_targets (
                    post_id, channel_key, platform, target_status, idempotency_key
                ) VALUES (?, 'main', 'fb', 'pending', ?)
                """,
                (post_id, f"post_{post_id}_main_fb"),
            )
            dup_blocked = False
            try:
                conn.execute(
                    """
                    INSERT INTO social_post_targets (
                        post_id, channel_key, platform, target_status, idempotency_key
                    ) VALUES (?, 'main', 'fb', 'pending', ?)
                    """,
                    (post_id, f"post_{post_id}_main_fb"),
                )
            except sqlite3.IntegrityError:
                dup_blocked = True
            assert dup_blocked, "Duplicate idempotency_key must raise IntegrityError"

            # 2b. Verify all 5 API platforms and remote_post_url are supported, while unsupported platforms are rejected
            for plat, url in (
                ("threads", "https://www.threads.net/@example/post/1"),
                ("telegram", "https://t.me/example/1"),
                ("discord", "https://discord.com/channels/1/2/3"),
            ):
                conn.execute(
                    """
                    INSERT INTO social_post_targets (
                        post_id, channel_key, platform, target_status, idempotency_key, remote_post_url
                    ) VALUES (?, 'main', ?, 'pending', ?, ?)
                    """,
                    (post_id, plat, f"post_{post_id}_main_{plat}", url),
                )
            bad_plat_blocked = False
            try:
                conn.execute(
                    """
                    INSERT INTO social_post_targets (
                        post_id, channel_key, platform, target_status, idempotency_key
                    ) VALUES (?, 'main', 'unknown_net', 'pending', ?)
                    """,
                    (post_id, f"post_{post_id}_main_unknown"),
                )
            except sqlite3.IntegrityError:
                bad_plat_blocked = True
            assert bad_plat_blocked, "Unsupported platform must raise IntegrityError"

            # 3. Verify scheduled_remote is NOT allowed in Phase 1 single-path dispatch
            remote_blocked = False
            try:
                conn.execute(
                    """
                    INSERT INTO social_post_targets (
                        post_id, channel_key, platform, target_status, idempotency_key
                    ) VALUES (?, 'main', 'ig', 'scheduled_remote', ?)
                    """,
                    (post_id, f"post_{post_id}_main_ig"),
                )
            except sqlite3.IntegrityError:
                remote_blocked = True
            assert remote_blocked, "scheduled_remote must not be permitted in Phase 1 schema"

            # 4. Append audit log with edit_after_approve and verify immutability triggers
            conn.execute(
                """
                INSERT INTO social_audit_logs (
                    post_id, actor_email, actor_role, action,
                    from_status, to_status, note, created_at
                ) VALUES (?, 'editor@example.org', 'editor', 'edit_after_approve',
                          'scheduled', 'draft', 'changed body', '2026-12-08T19:05:00+08:00')
                """,
                (post_id,),
            )
            conn.commit()

            update_blocked = False
            try:
                conn.execute("UPDATE social_audit_logs SET note = 'tampered' WHERE id = 1")
            except sqlite3.IntegrityError as exc:
                assert "UPDATE forbidden" in str(exc)
                update_blocked = True
            finally:
                conn.rollback()
            assert update_blocked, "UPDATE on social_audit_logs must be aborted by trigger"

            delete_blocked = False
            try:
                conn.execute("DELETE FROM social_audit_logs WHERE id = 1")
            except sqlite3.IntegrityError as exc:
                assert "DELETE forbidden" in str(exc)
                delete_blocked = True
            finally:
                conn.rollback()
            assert delete_blocked, "DELETE on social_audit_logs must be aborted by trigger"

            # 5. Verify hot backup via SQLite backup API produces readable copy
            backup_file = pathlib.Path(tmp) / "social_backup.sqlite"
            bconn = sqlite3.connect(str(backup_file))
            try:
                conn.backup(bconn)
                cnt = bconn.execute("SELECT COUNT(*) FROM social_audit_logs").fetchone()[0]
                assert cnt == 1, f"Expected 1 audit row in backup, got {cnt}"
            finally:
                bconn.close()
        finally:
            conn.close()


def main():
    test_schema_and_immutability()
    print("OK: SQLite schema, single-path target constraints, and audit log immutability verified")


if __name__ == "__main__":
    main()
