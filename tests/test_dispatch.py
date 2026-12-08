#!/usr/bin/env python3
"""
W4 automated tests for tools/social_dispatch.py:
- Atomic SQLite claim lock (no double dispatch)
- Latest 2 posts + 5-minute duplicate window prevention (FB & IG)
- All 3 Facebook posting modes (photo+link appended, link-card feed, text-only) + unpublished test mode
- Instagram two-step container publish + existing container status inspection on retry
- Automatic retry cap (max 2 attempts = 1 initial + 1 retry) & partial_failed aggregation
- Token/secret masking in SQLite error_message and audit logs
- --dry-run makes zero API calls and leaves DB state untouched
"""
from __future__ import annotations

import datetime
import pathlib
import sqlite3
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import social_dispatch as sd  # noqa: E402

SCHEMA_PATH = ROOT / "db" / "schema.sql"
TW = datetime.timezone(datetime.timedelta(hours=8))


class FakeMetaClient(sd.MetaGraphClient):
    def __init__(self):
        super().__init__("v20.0", "EAAGFAKE_SUPER_SECRET_TOKEN_1234567890")
        self.calls = []
        self.recent_fb = []
        self.recent_ig = []
        self.container_statuses = {}
        self.fail_next_fb = None
        self.fail_next_ig_publish = None
        self.next_id = 100

    def get_recent_fb_posts(self, page_id):
        self.calls.append(("get_recent_fb_posts", page_id))
        return list(self.recent_fb)

    def publish_fb(self, page_id, endpoint, params):
        self.calls.append(("publish_fb", page_id, endpoint, dict(params)))
        if self.fail_next_fb:
            err = self.fail_next_fb
            self.fail_next_fb = None
            raise err
        self.next_id += 1
        return f"fb_{self.next_id}"

    def get_recent_ig_media(self, ig_business_id):
        self.calls.append(("get_recent_ig_media", ig_business_id))
        return list(self.recent_ig)

    def create_ig_container(self, ig_business_id, image_url, caption):
        self.calls.append(("create_ig_container", ig_business_id, image_url, caption))
        self.next_id += 1
        return f"cnt_{self.next_id}"

    def get_ig_container_status(self, container_id):
        self.calls.append(("get_ig_container_status", container_id))
        return self.container_statuses.get(container_id, "FINISHED")

    def publish_ig_container(self, ig_business_id, container_id):
        self.calls.append(("publish_ig_container", ig_business_id, container_id))
        if self.fail_next_ig_publish:
            err = self.fail_next_ig_publish
            self.fail_next_ig_publish = None
            raise err
        self.next_id += 1
        return f"ig_{self.next_id}"


CHANNELS = {
    "main": {
        "key": "main",
        "name": "Main Page",
        "fb_page_id": "10001",
        "fb_enabled": True,
        "ig_enabled": True,
        "ig_business_id": "20001",
    },
    "events": {
        "key": "events",
        "name": "Events Page",
        "fb_page_id": "10002",
        "fb_enabled": True,
        "ig_enabled": False,
        "ig_business_id": "",
    },
}


class TestSocialDispatch(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = pathlib.Path(self._tmp.name) / "social.sqlite"
        conn = sqlite3.connect(str(self.db_path))
        conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        conn.close()

    def tearDown(self):
        self._tmp.cleanup()

    def _insert_scheduled(self, title, body, scheduled_at, targets, link_url="", image_url="", ig_override=""):
        conn = sd.open_db(self.db_path)
        try:
            cur = conn.execute(
                """
                INSERT INTO social_posts (
                    title, body, ig_body_override, link_url, image_object_key, image_public_url,
                    is_routine, routine_category, status, scheduled_at,
                    created_by, updated_by, approved_by, approved_at, approval_type, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 1, 'event_digest', 'scheduled', ?, 'ed@example.org', 'ed@example.org',
                          'ed@example.org', '2026-12-08T10:00:00+08:00', 'self_routine', '2026-12-08T10:00:00+08:00', '2026-12-08T10:00:00+08:00')
                """,
                (title, body, ig_override, link_url, "social/20261208-a1b2c3d4e5f6.jpg" if image_url else "", image_url, scheduled_at),
            )
            pid = cur.lastrowid
            for ch, plat in targets:
                conn.execute(
                    "INSERT INTO social_post_targets (post_id, channel_key, platform, target_status, idempotency_key) VALUES (?, ?, ?, 'pending', ?)",
                    (pid, ch, plat, f"post_{pid}_{ch}_{plat}"),
                )
            conn.commit()
            return pid
        finally:
            conn.close()

    def test_fb_three_modes_and_unpublished_flag(self):
        ep1, p1 = sd.build_fb_payload({"body": "看活動", "link_url": "https://example.org/a", "image_public_url": "https://media.example.org/x.jpg"}, True)
        self.assertEqual(ep1, "photos")
        self.assertEqual(p1["caption"], "看活動\n\nhttps://example.org/a")
        self.assertEqual(p1["published"], "false")

        # Do not duplicate link if already present in body
        ep1b, p1b = sd.build_fb_payload({"body": "詳見 https://example.org/a", "link_url": "https://example.org/a", "image_public_url": "https://media.example.org/x.jpg"}, False)
        self.assertEqual(ep1b, "photos")
        self.assertEqual(p1b["caption"], "詳見 https://example.org/a")
        self.assertNotIn("published", p1b)

        ep2, p2 = sd.build_fb_payload({"body": "純連結貼文", "link_url": "https://example.org/b", "image_public_url": ""}, True)
        self.assertEqual(ep2, "feed")
        self.assertEqual(p2["link"], "https://example.org/b")

        ep3, p3 = sd.build_fb_payload({"body": "純文字貼文", "link_url": "", "image_public_url": ""}, False)
        self.assertEqual(ep3, "feed")
        self.assertNotIn("link", p3)

    def test_atomic_claim_and_dry_run(self):
        self._insert_scheduled("準時貼文", "文案內容", "2026-12-08T19:00:00+08:00", [("events", "fb")])
        self._insert_scheduled("未來貼文", "還沒到點", "2026-12-08T21:00:00+08:00", [("events", "fb")])
        now = datetime.datetime(2026, 12, 8, 19, 1, 0, tzinfo=TW)

        dry = sd.run_dispatch(self.db_path, CHANNELS, None, now, dry_run=True)
        self.assertEqual(dry["due_count"], 1)

        conn = sd.open_db(self.db_path)
        try:
            first = sd.claim_due_targets(conn, now)
            second = sd.claim_due_targets(conn, now)
            self.assertEqual(len(first), 1)
            self.assertEqual(len(second), 0, "Second concurrent claim must receive 0 targets")
        finally:
            conn.close()

    def test_duplicate_prevention_within_5_minutes(self):
        self._insert_scheduled("防重發測試", "這是測試文案前綴用來檢查五分鐘內是否已發過", "2026-12-08T19:00:00+08:00", [("events", "fb")])
        now = datetime.datetime(2026, 12, 8, 19, 2, 0, tzinfo=TW)
        client = FakeMetaClient()
        client.recent_fb = [
            {"id": "fb_existing_99", "message": "這是測試文案前綴用來檢查五分鐘內是否已發過", "created_time": "2026-12-08T19:00:30+08:00"}
        ]
        res = sd.run_dispatch(self.db_path, CHANNELS, client, now, unpublished_test_mode=True)
        self.assertEqual(res["results"][0]["remote_post_id"], "fb_existing_99")
        self.assertFalse(any(c[0] == "publish_fb" for c in client.calls), "Duplicate detected -> must NOT call publish_fb")

    def test_ig_container_reuse_and_retry_cap_and_token_masking(self):
        pid = self._insert_scheduled(
            "FB與IG同步",
            "主文案內容",
            "2026-12-08T19:00:00+08:00",
            [("main", "fb"), ("main", "ig")],
            image_url="https://media.example.org/social/20261208-a1b2c3d4e5f6.jpg",
            ig_override="IG 精簡文案",
        )
        now = datetime.datetime(2026, 12, 8, 19, 1, 0, tzinfo=TW)
        client = FakeMetaClient()
        # Tick 1: FB succeeds, IG publish times out after container creation with a leaked token in error text
        client.fail_next_ig_publish = sd.MetaGraphError("500", "Timeout calling graph with access_token=EAAGLEAKEDSECRETTOKEN123456789012")
        res1 = sd.run_dispatch(self.db_path, CHANNELS, client, now)
        self.assertEqual(len(res1["results"]), 2)

        conn = sd.open_db(self.db_path)
        try:
            post_row = conn.execute("SELECT status FROM social_posts WHERE id = ?", (pid,)).fetchone()
            self.assertEqual(post_row["status"], "scheduled", "Post stays scheduled while failed target has retry left")
            ig_row = conn.execute("SELECT target_status, attempt_count, remote_container_id, error_message FROM social_post_targets WHERE post_id = ? AND platform = 'ig'", (pid,)).fetchone()
            self.assertEqual(ig_row["target_status"], "pending")
            self.assertEqual(ig_row["attempt_count"], 1)
            self.assertTrue(ig_row["remote_container_id"].startswith("cnt_"))
            self.assertNotIn("EAAGLEAKEDSECRET", ig_row["error_message"], "Meta token must be masked in error_message")
            saved_container = ig_row["remote_container_id"]
        finally:
            conn.close()

        # Tick 2: IG retries by inspecting existing container status (FINISHED) -> publishes WITHOUT creating new container!
        client.calls.clear()
        client.container_statuses[saved_container] = "FINISHED"
        res2 = sd.run_dispatch(self.db_path, CHANNELS, client, now + datetime.timedelta(minutes=1))
        self.assertEqual(len(res2["results"]), 1)
        self.assertEqual(res2["results"][0]["status"], "published")
        self.assertFalse(any(c[0] == "create_ig_container" for c in client.calls), "Must reuse existing FINISHED container instead of recreating")
        self.assertTrue(any(c[0] == "get_ig_container_status" and c[1] == saved_container for c in client.calls))

        conn = sd.open_db(self.db_path)
        try:
            post_row = conn.execute("SELECT status FROM social_posts WHERE id = ?", (pid,)).fetchone()
            self.assertEqual(post_row["status"], "published")
        finally:
            conn.close()

    def test_exhausted_retry_marks_partial_failed(self):
        pid = self._insert_scheduled(
            "部分失敗測試",
            "文案",
            "2026-12-08T19:00:00+08:00",
            [("main", "fb"), ("main", "ig")],
            image_url="https://media.example.org/social/20261208-a1b2c3d4e5f6.jpg",
        )
        now = datetime.datetime(2026, 12, 8, 19, 1, 0, tzinfo=TW)
        client = FakeMetaClient()
        client.fail_next_ig_publish = sd.MetaGraphError("190", "Invalid OAuth token EAAGSECRET9999999999999999")
        sd.run_dispatch(self.db_path, CHANNELS, client, now)

        # Second attempt also fails -> hits MAX_ATTEMPTS=2 -> target=failed, post=partial_failed
        client.fail_next_ig_publish = sd.MetaGraphError("190", "Invalid OAuth token again")
        sd.run_dispatch(self.db_path, CHANNELS, client, now + datetime.timedelta(minutes=1))

        conn = sd.open_db(self.db_path)
        try:
            post_row = conn.execute("SELECT status FROM social_posts WHERE id = ?", (pid,)).fetchone()
            self.assertEqual(post_row["status"], "partial_failed")
            audits = conn.execute("SELECT note FROM social_audit_logs WHERE post_id = ?", (pid,)).fetchall()
            for a in audits:
                self.assertNotIn("EAAGSECRET", a["note"], "Audit log must never store unmasked token")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
