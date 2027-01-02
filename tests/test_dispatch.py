#!/usr/bin/env python3
"""
W4 automated tests for tools/social_dispatch.py and tools/backup_sqlite.sh:
- SQL-level W3 approval re-verification (draft/pending/unapproved/rejected self_routine/non-routine self_routine blocked)
- Atomic SQLite claim lock (no double dispatch) & --dry-run
- Retry-only full-text 5-minute duplicate guard (including >5 min negative control & shared-40-char-prefix distinct posts)
- All 3 Facebook posting modes + unpublished test mode + Authorization: Bearer header (no token in GET query)
- Fatal auth/permission errors (190, 10, 102, 200) immediate abort, release remaining targets, zero attempt consumption, stderr alert
- Rate-limit errors (4, 17, 32, 613) cooldown backoff without consuming retry attempts
- Non-MetaGraphError exception isolation (INTERNAL failed, batch continues) & stale dispatching (>15 min) alert-only watchdog
- Token file permission validation (chmod 600 + owner uid)
- Instagram two-step container polling (IN_PROGRESS -> FINISHED; timeout/9007 not consuming attempt; PUBLISHED resolves real media_id)
- Automatic retry cap (max 2 attempts) & partial_failed aggregation & secret masking
- backup_sqlite.sh WAL uncheckpointed hot backup + integrity_check + same-second non-overwrite
"""
from __future__ import annotations

import datetime
import io
import json
import os
import pathlib
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout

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
        self.container_status_seq = {}
        self.fail_next_fb = None
        self.fail_fb_queue = []
        self.fail_next_ig_publish = None
        self.raise_on_recent_fb = None
        self.next_id = 100

    def get_recent_fb_posts(self, page_id):
        self.calls.append(("get_recent_fb_posts", page_id))
        if self.raise_on_recent_fb:
            err = self.raise_on_recent_fb
            self.raise_on_recent_fb = None
            raise err
        return list(self.recent_fb)

    def publish_fb(self, page_id, endpoint, params):
        self.calls.append(("publish_fb", page_id, endpoint, dict(params)))
        if self.fail_fb_queue:
            err = self.fail_fb_queue.pop(0)
            if err is not None:
                raise err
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
        seq = self.container_status_seq.get(container_id)
        if seq:
            return seq.pop(0)
        return self.container_statuses.get(container_id, "FINISHED")

    def publish_ig_container(self, ig_business_id, container_id):
        self.calls.append(("publish_ig_container", ig_business_id, container_id))
        if self.fail_next_ig_publish:
            err = self.fail_next_ig_publish
            self.fail_next_ig_publish = None
            raise err
        self.next_id += 1
        return f"ig_{self.next_id}"

    def get_fb_post_permalink(self, page_id, post_id):
        self.calls.append(("get_fb_post_permalink", page_id, post_id))
        return f"https://www.facebook.com/{page_id}/posts/{post_id}"

    def get_ig_media_permalink(self, media_id):
        self.calls.append(("get_ig_media_permalink", media_id))
        return f"https://www.instagram.com/p/{media_id}/" if media_id else ""


class FakeThreadsClient(sd.ThreadsGraphClient):
    def __init__(self):
        super().__init__("THAAFAKE_THREADS_SECRET_TOKEN_1234567890")
        self.calls = []
        self.recent_threads = []
        self.container_statuses = {}
        self.fail_next_publish = None
        self.next_id = 500

    def get_recent_threads(self, threads_user_id):
        self.calls.append(("get_recent_threads", threads_user_id))
        return list(self.recent_threads)

    def create_threads_container(self, threads_user_id, text, image_url=""):
        self.calls.append(("create_threads_container", threads_user_id, text, image_url))
        self.next_id += 1
        return f"th_cnt_{self.next_id}"

    def get_threads_container_status(self, container_id):
        self.calls.append(("get_threads_container_status", container_id))
        return self.container_statuses.get(container_id, "FINISHED")

    def publish_threads_container(self, threads_user_id, container_id):
        self.calls.append(("publish_threads_container", threads_user_id, container_id))
        if self.fail_next_publish:
            err = self.fail_next_publish
            self.fail_next_publish = None
            raise err
        self.next_id += 1
        return f"th_{self.next_id}"

    def get_threads_permalink(self, media_id):
        self.calls.append(("get_threads_permalink", media_id))
        return f"https://www.threads.net/@example_org/post/{media_id}" if media_id else ""


class FakeTelegramClient(sd.TelegramBotClient):
    def __init__(self):
        super().__init__("123456789:AAFAKE_TELEGRAM_BOT_SECRET_TOKEN_123456")
        self.calls = []
        self.fail_next = None
        self.next_id = 700

    def publish_telegram(self, chat_id, text, image_url="", public_username=""):
        self.calls.append(("publish_telegram", chat_id, text, image_url, public_username))
        if self.fail_next:
            err = self.fail_next
            self.fail_next = None
            raise err
        self.next_id += 1
        mid = str(self.next_id)
        uname = (public_username or "").lstrip("@") or (str(chat_id).lstrip("@") if str(chat_id).startswith("@") else "")
        if uname:
            return mid, f"https://t.me/{uname}/{mid}"
        if str(chat_id).startswith("-100"):
            return mid, f"https://t.me/c/{str(chat_id)[4:]}/{mid}"
        return mid, ""


class FakeDiscordClient(sd.DiscordWebhookClient):
    def __init__(self):
        super().__init__("https://discord.com/api/webhooks/111222333444/FAKE_DISCORD_WEBHOOK_SECRET_TOKEN")
        self.calls = []
        self.fail_next = None
        self.next_id = 900

    def publish_discord(self, text, image_url="", guild_id="", channel_id=""):
        self.calls.append(("publish_discord", text, image_url, guild_id, channel_id))
        if self.fail_next:
            err = self.fail_next
            self.fail_next = None
            raise err
        self.next_id += 1
        mid = str(self.next_id)
        cid = channel_id or "888888"
        url = f"https://discord.com/channels/{guild_id}/{cid}/{mid}" if guild_id else ""
        return mid, url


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

    def _insert_post(
        self,
        title,
        body,
        scheduled_at,
        targets,
        *,
        status="scheduled",
        is_routine=1,
        approval_type="self_routine",
        approved_by="ed@example.org",
        approved_at="2026-12-08T10:00:00+08:00",
        link_url="",
        image_url="",
        ig_override="",
        target_status="pending",
        attempt_count=0,
        last_attempt_at="",
        remote_container_id="",
        add_reject_audit=False,
    ):
        conn = sd.open_db(self.db_path)
        try:
            cur = conn.execute(
                """
                INSERT INTO social_posts (
                    title, body, ig_body_override, link_url, image_object_key, image_public_url,
                    is_routine, routine_category, status, scheduled_at,
                    created_by, updated_by, approved_by, approved_at, approval_type, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'event_digest', ?, ?, 'ed@example.org', 'ed@example.org',
                          ?, ?, ?, '2026-12-08T10:00:00+08:00', '2026-12-08T10:00:00+08:00')
                """,
                (
                    title,
                    body,
                    ig_override,
                    link_url,
                    "social/20261208-a1b2c3d4e5f6.jpg" if image_url else "",
                    image_url,
                    is_routine,
                    status,
                    scheduled_at,
                    approved_by,
                    approved_at,
                    approval_type,
                ),
            )
            pid = cur.lastrowid
            for ch, plat in targets:
                conn.execute(
                    """
                    INSERT INTO social_post_targets (
                        post_id, channel_key, platform, target_status, idempotency_key,
                        attempt_count, last_attempt_at, remote_container_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (pid, ch, plat, target_status, f"post_{pid}_{ch}_{plat}", attempt_count, last_attempt_at, remote_container_id),
                )
            if add_reject_audit:
                conn.execute(
                    """
                    INSERT INTO social_audit_logs (post_id, actor_email, actor_role, action, from_status, to_status, note, created_at)
                    VALUES (?, 'boss@example.org', 'approver', 'reject', 'pending_approval', 'draft', '退回重寫', '2026-12-08T09:00:00+08:00')
                    """,
                    (pid,),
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

    def test_bearer_auth_header_not_in_get_query(self):
        c = sd.MetaGraphClient("v20.0", "EAAGMYSECRETTOKEN999999999999")
        req = c._build_request("GET", "10001/posts", {"fields": "id,message", "limit": "2"})
        self.assertNotIn("access_token", req.full_url)
        self.assertNotIn("EAAGMYSECRETTOKEN", req.full_url)
        self.assertEqual(req.get_header("Authorization"), "Bearer EAAGMYSECRETTOKEN999999999999")

    def test_atomic_claim_and_dry_run(self):
        self._insert_post("準時貼文", "文案內容", "2026-12-08T19:00:00+08:00", [("events", "fb")])
        self._insert_post("未來貼文", "還沒到點", "2026-12-08T21:00:00+08:00", [("events", "fb")])
        now = datetime.datetime(2026, 12, 8, 19, 1, 0, tzinfo=TW)

        dry = sd.run_dispatch(self.db_path, CHANNELS, None, now, dry_run=True)
        self.assertEqual(dry["due_count"], 1)

        conn = sd.open_db(self.db_path)
        try:
            first, rej1 = sd.claim_due_targets(conn, now)
            second, rej2 = sd.claim_due_targets(conn, now)
            self.assertEqual(len(first), 1)
            self.assertEqual(len(rej1), 0)
            self.assertEqual(len(second), 0, "Second concurrent claim must receive 0 targets")
            self.assertEqual(len(rej2), 0)
        finally:
            conn.close()

    def test_approval_recheck_blocks_non_scheduled_and_unapproved_and_rejected_self_routine(self):
        """Item 1 + Item 8 negative controls: non-scheduled & unapproved posts must NEVER publish."""
        now = datetime.datetime(2026, 12, 8, 19, 1, 0, tzinfo=TW)
        # Non-scheduled statuses
        self._insert_post("草稿", "草稿不該發", "2026-12-08T18:00:00+08:00", [("events", "fb")], status="draft")
        self._insert_post("待審", "待審不該發", "2026-12-08T18:00:00+08:00", [("events", "fb")], status="pending_approval")
        # (a) scheduled but empty approval_type / approved_by / approved_at
        pid_empty = self._insert_post(
            "缺核可", "缺核可不該發", "2026-12-08T18:00:00+08:00", [("events", "fb")],
            approval_type="", approved_by="", approved_at="",
        )
        # (b) scheduled + self_routine, but audit log has a prior reject
        pid_rej = self._insert_post(
            "退回後自核", "退回自核不該發", "2026-12-08T18:00:00+08:00", [("events", "fb")],
            is_routine=1, approval_type="self_routine", add_reject_audit=True,
        )
        # (c) scheduled + is_routine=0 marked as self_routine
        pid_nonr = self._insert_post(
            "非例行自核", "非例行自核不該發", "2026-12-08T18:00:00+08:00", [("events", "fb")],
            is_routine=0, approval_type="self_routine",
        )
        # Valid approver-approved post (even with prior reject -> approver approval IS valid)
        pid_ok = self._insert_post(
            "主管核可", "主管核可應發", "2026-12-08T18:00:00+08:00", [("events", "fb")],
            is_routine=0, approval_type="approver", approved_by="boss@example.org", add_reject_audit=True,
        )

        # --dry-run must see only the 1 valid post
        dry = sd.run_dispatch(self.db_path, CHANNELS, None, now, dry_run=True)
        self.assertEqual([d["post_id"] for d in dry["due"]], [pid_ok])

        client = FakeMetaClient()
        res = sd.run_dispatch(self.db_path, CHANNELS, client, now)
        self.assertEqual(res["claimed_count"], 1)
        self.assertEqual(res["rejected_unapproved_count"], 3)
        fb_pubs = [c for c in client.calls if c[0] == "publish_fb"]
        self.assertEqual(len(fb_pubs), 1, "Only the valid approver-approved post may publish")

        conn = sd.open_db(self.db_path)
        try:
            for bad_pid in (pid_empty, pid_rej, pid_nonr):
                trow = conn.execute("SELECT target_status, error_code FROM social_post_targets WHERE post_id = ?", (bad_pid,)).fetchone()
                prow = conn.execute("SELECT status FROM social_posts WHERE id = ?", (bad_pid,)).fetchone()
                arow = conn.execute("SELECT action, note FROM social_audit_logs WHERE post_id = ? AND action = 'dispatch_fail'", (bad_pid,)).fetchone()
                self.assertEqual(trow["target_status"], "failed")
                self.assertEqual(trow["error_code"], "NOT_APPROVED")
                self.assertEqual(prow["status"], "failed")
                self.assertIsNotNone(arow)
                self.assertIn("NOT_APPROVED", arow["note"])
        finally:
            conn.close()

    def test_dedup_only_on_retry_and_full_text_and_5min_window_boundary(self):
        """Item 4 + Item 8: shared 40-char prefix distinct posts publish; >5 min publishes; retry exact match skips."""
        now = datetime.datetime(2026, 12, 8, 19, 2, 0, tzinfo=TW)
        prefix = "【協會每週活動快訊】歡迎各位弟兄姊妹踴躍報名參加本週線上聚會，詳細資訊請見以下說明："
        self.assertGreater(len(prefix), 40)

        # Case 1: First attempt with same 40-char prefix as an existing post within 5 min -> MUST publish (not skipped!)
        pid_distinct = self._insert_post("同前綴不同文", prefix + " 第二場：週六上午十點", "2026-12-08T19:00:00+08:00", [("events", "fb")])
        client = FakeMetaClient()
        client.recent_fb = [
            {"id": "fb_first_post", "message": prefix + " 第一場：週五晚上七點", "created_time": "2026-12-08T19:01:00+08:00"}
        ]
        res1 = sd.run_dispatch(self.db_path, CHANNELS, client, now)
        self.assertEqual(res1["results"][0]["status"], "published")
        self.assertNotEqual(res1["results"][0]["remote_post_id"], "fb_first_post")
        self.assertFalse(any(c[0] == "get_recent_fb_posts" for c in client.calls), "First attempt should not run dedup query")

        # Case 2: Retry with SAME 40-char prefix but DIFFERENT tail -> MUST publish (full normalized text differs)
        pid_retry_diff = self._insert_post(
            "重試同前綴異尾",
            prefix + " 第三場：主日下午三點",
            "2026-12-08T19:00:00+08:00",
            [("events", "fb")],
            attempt_count=1,
            last_attempt_at="2026-12-08T19:01:00+08:00",
        )
        client.calls.clear()
        res2 = sd.run_dispatch(self.db_path, CHANNELS, client, now)
        self.assertEqual(res2["results"][0]["post_id"], pid_retry_diff)
        self.assertEqual(res2["results"][0]["status"], "published")
        self.assertTrue(any(c[0] == "publish_fb" for c in client.calls), "Different full text must NOT be treated as duplicate")

        # Case 3: Retry with EXACT same full text within 5 minutes -> MUST skip publish and record existing id
        pid_retry_dup = self._insert_post(
            "重試真重複",
            prefix + " 第一場：週五晚上七點",
            "2026-12-08T19:00:00+08:00",
            [("events", "fb")],
            attempt_count=1,
            last_attempt_at="2026-12-08T19:01:00+08:00",
        )
        client.calls.clear()
        res3 = sd.run_dispatch(self.db_path, CHANNELS, client, now)
        self.assertEqual(res3["results"][0]["post_id"], pid_retry_dup)
        self.assertEqual(res3["results"][0]["remote_post_id"], "fb_first_post")
        self.assertFalse(any(c[0] == "publish_fb" for c in client.calls), "Exact duplicate within 5 min on retry must skip publish")

        # Case 4: Negative control — Retry with EXACT same full text OLDER than 5 minutes (6 min ago) -> MUST publish!
        pid_old_same = self._insert_post(
            "超過五分鐘重發",
            prefix + " 舊文案完全相同",
            "2026-12-08T19:00:00+08:00",
            [("events", "fb")],
            attempt_count=1,
            last_attempt_at="2026-12-08T19:01:00+08:00",
        )
        client.calls.clear()
        client.recent_fb = [
            {"id": "fb_old_6min", "message": prefix + " 舊文案完全相同", "created_time": "2026-12-08T18:55:59+08:00"}
        ]
        res4 = sd.run_dispatch(self.db_path, CHANNELS, client, now)
        self.assertEqual(res4["results"][0]["post_id"], pid_old_same)
        self.assertNotEqual(res4["results"][0]["remote_post_id"], "fb_old_6min")
        self.assertTrue(any(c[0] == "publish_fb" for c in client.calls), "Posts older than 5 min must NOT block publishing")

    def test_fatal_auth_190_aborts_tick_releases_remaining_and_alerts(self):
        """Item 2: 190 / 10 / 102 / 200-299 must abort tick immediately, not consume attempts, and alert."""
        now = datetime.datetime(2026, 12, 8, 19, 1, 0, tzinfo=TW)
        p1 = self._insert_post("第一篇", "內文1", "2026-12-08T19:00:00+08:00", [("events", "fb")])
        p2 = self._insert_post("第二篇", "內文2", "2026-12-08T19:00:10+08:00", [("events", "fb")])
        p3 = self._insert_post("第三篇", "內文3", "2026-12-08T19:00:20+08:00", [("events", "fb")])

        client = FakeMetaClient()
        client.fail_fb_queue = [sd.MetaGraphError("190", "Error validating access token EAAGSECRET123456789012345")]
        err_buf = io.StringIO()
        with redirect_stderr(err_buf):
            res = sd.run_dispatch(self.db_path, CHANNELS, client, now)

        self.assertTrue(res["fatal_error"])
        self.assertEqual(len([c for c in client.calls if c[0] == "publish_fb"]), 1, "Must stop immediately after first 190")
        self.assertIn("ALERT:", err_buf.getvalue())
        self.assertNotIn("EAAGSECRET123456", err_buf.getvalue())

        conn = sd.open_db(self.db_path)
        try:
            for pid in (p1, p2, p3):
                trow = conn.execute("SELECT target_status, attempt_count FROM social_post_targets WHERE post_id = ?", (pid,)).fetchone()
                prow = conn.execute("SELECT status FROM social_posts WHERE id = ?", (pid,)).fetchone()
                self.assertEqual(trow["target_status"], "pending", f"post {pid} must return to pending")
                self.assertEqual(trow["attempt_count"], 0, f"post {pid} must NOT consume an attempt")
                self.assertEqual(prow["status"], "scheduled")
        finally:
            conn.close()

        # Verify helper covers 10, 102, and 200-299
        for code in ("190", "10", "102", "200", "250"):
            self.assertTrue(sd.is_fatal_auth_error(code))
        self.assertFalse(sd.is_fatal_auth_error("500"))

    def test_rate_limit_does_not_consume_attempt_and_respects_backoff(self):
        """Item 2: 4 / 17 / 32 / 613 must NOT consume attempt_count and must back off."""
        now = datetime.datetime(2026, 12, 8, 19, 1, 0, tzinfo=TW)
        pid = self._insert_post("限流測試", "文案", "2026-12-08T19:00:00+08:00", [("events", "fb")])

        client = FakeMetaClient()
        client.fail_next_fb = sd.MetaGraphError("32", "Page request limit reached")
        res1 = sd.run_dispatch(self.db_path, CHANNELS, client, now)
        self.assertTrue(res1["results"][0].get("rate_limited"))

        conn = sd.open_db(self.db_path)
        try:
            trow = conn.execute("SELECT target_status, attempt_count, error_code FROM social_post_targets WHERE post_id = ?", (pid,)).fetchone()
            self.assertEqual(trow["target_status"], "pending")
            self.assertEqual(trow["attempt_count"], 0, "Rate limit must not consume retry attempt")
            self.assertEqual(trow["error_code"], "32")
        finally:
            conn.close()

        # 1 minute later (within 5-min backoff) -> skipped, 0 API calls
        client.calls.clear()
        res_early = sd.run_dispatch(self.db_path, CHANNELS, client, now + datetime.timedelta(minutes=1))
        self.assertEqual(res_early["claimed_count"], 0)
        self.assertEqual(len(client.calls), 0)

        # 6 minutes later (past 5-min backoff) -> publishes normally
        res_after = sd.run_dispatch(self.db_path, CHANNELS, client, now + datetime.timedelta(minutes=6))
        self.assertEqual(res_after["claimed_count"], 1)
        self.assertEqual(res_after["results"][0]["status"], "published")

    def test_non_meta_exception_marks_internal_failed_and_does_not_strand_batch(self):
        """Item 3: Unexpected ValueError marks only that target failed (INTERNAL), rest of batch proceeds."""
        now = datetime.datetime(2026, 12, 8, 19, 1, 0, tzinfo=TW)
        p1 = self._insert_post(
            "會炸例外", "內文1", "2026-12-08T19:00:00+08:00", [("events", "fb")],
            attempt_count=1, last_attempt_at="2026-12-08T19:00:00+08:00",
        )
        p2 = self._insert_post("正常續發", "內文2", "2026-12-08T19:00:10+08:00", [("events", "fb")])

        client = FakeMetaClient()
        client.raise_on_recent_fb = ValueError("unexpected parser crash")
        res = sd.run_dispatch(self.db_path, CHANNELS, client, now)
        self.assertEqual(len(res["results"]), 2)
        self.assertEqual(res["results"][0]["status"], "failed")
        self.assertEqual(res["results"][0]["error_code"], "INTERNAL")
        self.assertEqual(res["results"][1]["status"], "published")

        conn = sd.open_db(self.db_path)
        try:
            r1 = conn.execute("SELECT target_status, error_code FROM social_post_targets WHERE post_id = ?", (p1,)).fetchone()
            r2 = conn.execute("SELECT target_status FROM social_post_targets WHERE post_id = ?", (p2,)).fetchone()
            self.assertEqual(r1["target_status"], "failed")
            self.assertEqual(r1["error_code"], "INTERNAL")
            self.assertEqual(r2["target_status"], "published")
        finally:
            conn.close()

    def test_stale_dispatching_watchdog_alerts_without_republishing(self):
        """Item 3: Target stuck in dispatching > 15 min emits alert without auto-republishing."""
        now = datetime.datetime(2026, 12, 8, 19, 30, 0, tzinfo=TW)
        pid = self._insert_post(
            "卡住目標", "內文", "2026-12-08T19:00:00+08:00", [("events", "fb")],
            status="publishing", target_status="dispatching",
            attempt_count=1, last_attempt_at="2026-12-08T19:10:00+08:00",
        )
        client = FakeMetaClient()
        err_buf = io.StringIO()
        with redirect_stderr(err_buf):
            res = sd.run_dispatch(self.db_path, CHANNELS, client, now)

        self.assertEqual(len(res["stale_dispatching"]), 1)
        self.assertEqual(res["stale_dispatching"][0]["post_id"], pid)
        self.assertIn("ALERT:", err_buf.getvalue())
        self.assertEqual(len(client.calls), 0, "Stale dispatching must NEVER be auto-republished")

        conn = sd.open_db(self.db_path)
        try:
            trow = conn.execute("SELECT target_status FROM social_post_targets WHERE post_id = ?", (pid,)).fetchone()
            self.assertEqual(trow["target_status"], "dispatching")
        finally:
            conn.close()

    def test_token_file_permission_validation(self):
        """Item 5: Reject group/world-readable token files or wrong owner uid on POSIX."""
        tok_path = pathlib.Path(self._tmp.name) / "meta_token"
        tok_path.write_text("EAAGTEST1234567890", encoding="utf-8")

        fake_open = types.SimpleNamespace(st_mode=0o100644, st_uid=1000)
        err_open = sd.validate_token_file_permissions(tok_path, stat_result=fake_open, current_uid=1000, force_posix_check=True)
        self.assertIsNotNone(err_open)
        self.assertIn("600", err_open)

        fake_wrong_uid = types.SimpleNamespace(st_mode=0o100600, st_uid=0)
        err_uid = sd.validate_token_file_permissions(tok_path, stat_result=fake_wrong_uid, current_uid=1000, force_posix_check=True)
        self.assertIsNotNone(err_uid)
        self.assertIn("owner", err_uid)

        fake_ok = types.SimpleNamespace(st_mode=0o100600, st_uid=1000)
        self.assertIsNone(sd.validate_token_file_permissions(tok_path, stat_result=fake_ok, current_uid=1000, force_posix_check=True))

        self.assertIsNotNone(sd.validate_token_file_permissions(pathlib.Path(self._tmp.name) / "missing_token"))

    def test_ig_container_polling_and_in_progress_not_consuming_attempt_and_published_media_id(self):
        """Item 6: Poll until FINISHED; IN_PROGRESS/9007 does not consume attempt; PUBLISHED resolves real media_id."""
        now = datetime.datetime(2026, 12, 8, 19, 1, 0, tzinfo=TW)
        slept = []

        # 6a-1: Newly created container returns IN_PROGRESS once, then FINISHED -> succeeds in same tick
        pid1 = self._insert_post(
            "IG輪詢成功", "文案1", "2026-12-08T19:00:00+08:00", [("main", "ig")],
            image_url="https://media.example.org/social/a.jpg",
        )
        client1 = FakeMetaClient()
        client1.container_status_seq["cnt_101"] = ["IN_PROGRESS", "FINISHED"]
        res1 = sd.run_dispatch(self.db_path, CHANNELS, client1, now, ig_poll_max_wait_s=10, ig_poll_interval_s=2, sleep_fn=slept.append)
        self.assertEqual(res1["results"][0]["status"], "published")
        self.assertEqual(slept, [2])

        # 6a-2: Still IN_PROGRESS after polling timeout -> returns to pending WITHOUT consuming attempt
        pid2 = self._insert_post(
            "IG處理中不扣次數", "文案2", "2026-12-08T19:00:00+08:00", [("main", "ig")],
            image_url="https://media.example.org/social/b.jpg",
        )
        client2 = FakeMetaClient()
        client2.container_statuses["cnt_101"] = "IN_PROGRESS"
        res2 = sd.run_dispatch(self.db_path, CHANNELS, client2, now, ig_poll_max_wait_s=4, ig_poll_interval_s=2, sleep_fn=lambda _: None)
        self.assertEqual(res2["results"][0]["status"], "pending")
        self.assertTrue(res2["results"][0].get("ig_not_ready"))
        conn = sd.open_db(self.db_path)
        try:
            row = conn.execute("SELECT target_status, attempt_count, remote_container_id FROM social_post_targets WHERE post_id = ?", (pid2,)).fetchone()
            self.assertEqual(row["target_status"], "pending")
            self.assertEqual(row["attempt_count"], 0, "IN_PROGRESS must not consume retry attempts")
            self.assertEqual(row["remote_container_id"], "cnt_101")
        finally:
            conn.close()

        # Next tick: container is FINISHED -> publishes using existing cnt_101 (no new create_ig_container)
        client2.calls.clear()
        client2.container_statuses["cnt_101"] = "FINISHED"
        res2b = sd.run_dispatch(self.db_path, CHANNELS, client2, now + datetime.timedelta(minutes=1), sleep_fn=lambda _: None)
        self.assertEqual(res2b["results"][0]["status"], "published")
        self.assertFalse(any(c[0] == "create_ig_container" for c in client2.calls))

        # 6b: Existing container status is PUBLISHED -> resolve real media_id from recent media (NOT cnt_old!)
        pid3 = self._insert_post(
            "IG已發布對回ID", "專屬IG文案內容", "2026-12-08T19:00:00+08:00", [("main", "ig")],
            image_url="https://media.example.org/social/c.jpg",
            remote_container_id="cnt_old_999",
        )
        client3 = FakeMetaClient()
        client3.container_statuses["cnt_old_999"] = "PUBLISHED"
        client3.recent_ig = [
            {"id": "17890000123456789", "caption": "專屬IG文案內容", "timestamp": "2026-12-08T18:50:00+08:00"}
        ]
        res3 = sd.run_dispatch(self.db_path, CHANNELS, client3, now, sleep_fn=lambda _: None)
        self.assertEqual(res3["results"][0]["status"], "published")
        self.assertEqual(res3["results"][0]["remote_post_id"], "17890000123456789")
        self.assertNotEqual(res3["results"][0]["remote_post_id"], "cnt_old_999")

        # 6b fallback: If recent media does not match caption, remote_post_id must be "" (never container_id!)
        pid4 = self._insert_post(
            "IG已發布未對回", "找不到對應的文案", "2026-12-08T19:00:00+08:00", [("main", "ig")],
            image_url="https://media.example.org/social/d.jpg",
            remote_container_id="cnt_old_888",
        )
        client4 = FakeMetaClient()
        client4.container_statuses["cnt_old_888"] = "PUBLISHED"
        client4.recent_ig = []
        res4 = sd.run_dispatch(self.db_path, CHANNELS, client4, now, sleep_fn=lambda _: None)
        self.assertEqual(res4["results"][0]["status"], "published")
        self.assertEqual(res4["results"][0]["remote_post_id"], "")

    def test_ig_container_reuse_and_retry_cap_and_token_masking(self):
        pid = self._insert_post(
            "FB與IG同步",
            "主文案內容",
            "2026-12-08T19:00:00+08:00",
            [("main", "fb"), ("main", "ig")],
            image_url="https://media.example.org/social/20261208-a1b2c3d4e5f6.jpg",
            ig_override="IG 精簡文案",
        )
        now = datetime.datetime(2026, 12, 8, 19, 1, 0, tzinfo=TW)
        client = FakeMetaClient()
        client.fail_next_ig_publish = sd.MetaGraphError("500", "Timeout calling graph with access_token=EAAGLEAKEDSECRETTOKEN123456789012")
        res1 = sd.run_dispatch(self.db_path, CHANNELS, client, now, sleep_fn=lambda _: None)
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

        client.calls.clear()
        client.container_statuses[saved_container] = "FINISHED"
        res2 = sd.run_dispatch(self.db_path, CHANNELS, client, now + datetime.timedelta(minutes=1), sleep_fn=lambda _: None)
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
        pid = self._insert_post(
            "部分失敗測試",
            "文案",
            "2026-12-08T19:00:00+08:00",
            [("main", "fb"), ("main", "ig")],
            image_url="https://media.example.org/social/20261208-a1b2c3d4e5f6.jpg",
        )
        now = datetime.datetime(2026, 12, 8, 19, 1, 0, tzinfo=TW)
        client = FakeMetaClient()
        client.fail_next_ig_publish = sd.MetaGraphError("500", "Transient Graph error EAAGSECRET9999999999999999")
        sd.run_dispatch(self.db_path, CHANNELS, client, now, sleep_fn=lambda _: None)

        client.fail_next_ig_publish = sd.MetaGraphError("500", "Transient Graph error again")
        sd.run_dispatch(self.db_path, CHANNELS, client, now + datetime.timedelta(minutes=1), sleep_fn=lambda _: None)

        conn = sd.open_db(self.db_path)
        try:
            post_row = conn.execute("SELECT status FROM social_posts WHERE id = ?", (pid,)).fetchone()
            self.assertEqual(post_row["status"], "partial_failed")
            audits = conn.execute("SELECT note FROM social_audit_logs WHERE post_id = ?", (pid,)).fetchall()
            for a in audits:
                self.assertNotIn("EAAGSECRET", a["note"], "Audit log must never store unmasked token")
        finally:
            conn.close()

    def test_backup_sqlite_captures_uncheckpointed_wal_and_avoids_same_second_overwrite(self):
        """Item 7 + Item 8: backup_sqlite.sh must capture uncheckpointed WAL rows & keep same-second runs distinct."""
        bash = shutil.which("bash")
        if os.name == "nt":
            git_bash = pathlib.Path(r"C:\Program Files\Git\bin\bash.exe")
            if git_bash.is_file():
                bash = str(git_bash)
        if not bash:
            self.skipTest("bash not available")

        state_dir = pathlib.Path(self._tmp.name) / "state_wal"
        backup_dir = pathlib.Path(self._tmp.name) / "backups_wal"
        state_dir.mkdir()
        db = state_dir / "social.sqlite"

        # Hold an open WAL writer with autocheckpoint disabled so rows remain uncheckpointed in -wal
        conn = sqlite3.connect(str(db))
        try:
            conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA wal_autocheckpoint = 0;")
            for i in range(120):
                conn.execute(
                    """
                    INSERT INTO social_posts (
                        title, body, status, scheduled_at, created_by, updated_by, created_at, updated_at
                    ) VALUES (?, ?, 'draft', '2026-12-08T19:00:00+08:00', 'u@e.org', 'u@e.org',
                              '2026-12-08T10:00:00+08:00', '2026-12-08T10:00:00+08:00')
                    """,
                    (f"WAL筆{i}", f"未checkpoint內容{i}"),
                )
            conn.commit()
            wal_file = state_dir / "social.sqlite-wal"
            self.assertTrue(wal_file.is_file() and wal_file.stat().st_size > 0, "Expected non-empty uncheckpointed WAL file")

            env = os.environ.copy()
            env["SOCIAL_STATE_DIR"] = str(state_dir)
            env["SOCIAL_BACKUP_DIR"] = str(backup_dir)
            env["SOCIAL_BACKUP_RETENTION"] = "5"

            r1 = subprocess.run([bash, str(ROOT / "tools" / "backup_sqlite.sh")], capture_output=True, text=True, env=env)
            self.assertEqual(r1.returncode, 0, f"backup_sqlite.sh failed: {r1.stderr}\n{r1.stdout}")
            r2 = subprocess.run([bash, str(ROOT / "tools" / "backup_sqlite.sh")], capture_output=True, text=True, env=env)
            self.assertEqual(r2.returncode, 0, f"second backup_sqlite.sh failed: {r2.stderr}\n{r2.stdout}")

            backups = sorted(backup_dir.glob("social-*.sqlite"))
            self.assertEqual(len(backups), 2, f"Expected 2 distinct backups without same-second overwrite, got {backups}")
            self.assertEqual(list(backup_dir.glob("*.tmp")), [], "No leftover .tmp files allowed")

            bconn = sqlite3.connect(str(backups[-1]))
            try:
                self.assertEqual(bconn.execute("PRAGMA integrity_check;").fetchone()[0], "ok")
                cnt = bconn.execute("SELECT COUNT(*) FROM social_posts").fetchone()[0]
                self.assertEqual(cnt, 120, "All 120 uncheckpointed WAL rows must be present in hot backup")
            finally:
                bconn.close()
        finally:
            conn.close()

    def test_meta_error_db_finalize_exception_marks_internal_and_releases_remaining_targets(self):
        """Re-review fix: DB failure inside except MetaGraphError or release_unprocessed_targets must never strand targets."""
        now_dt = datetime.datetime(2026, 12, 8, 19, 5, tzinfo=TW)
        p1 = self._insert_post("第一篇Graph500遇鎖庫", "內容一", "2026-12-08T19:00:00+08:00", [("main", "fb")])
        p2 = self._insert_post("第二篇不應卡住", "內容二", "2026-12-08T19:01:00+08:00", [("main", "fb")])

        client = FakeMetaClient()
        client.fail_fb_queue = [sd.MetaGraphError("500", "Transient Graph server error"), None]

        orig_finalize = sd.finalize_post_status
        fin_calls = {"n": 0}

        def fail_once_finalize(conn, post_id, now_iso):
            fin_calls["n"] += 1
            if fin_calls["n"] == 1:
                raise sqlite3.OperationalError("database is locked")
            return orig_finalize(conn, post_id, now_iso)

        stderr_buf = io.StringIO()
        sd.finalize_post_status = fail_once_finalize
        try:
            with redirect_stderr(stderr_buf):
                res = sd.run_dispatch(self.db_path, CHANNELS, client, now_dt)
        finally:
            sd.finalize_post_status = orig_finalize

        self.assertTrue(res["internal_error"], "DB failure during error recording must set internal_error=True")
        self.assertTrue(res["alerts"], "Must record alert on DB failure")
        self.assertIn("ALERT:", stderr_buf.getvalue())

        conn = sd.open_db(self.db_path)
        try:
            t1 = conn.execute("SELECT target_status, error_code FROM social_post_targets WHERE post_id = ?", (p1,)).fetchone()
            t2 = conn.execute("SELECT target_status, attempt_count FROM social_post_targets WHERE post_id = ?", (p2,)).fetchone()
            self.assertEqual(t1["target_status"], "failed")
            self.assertEqual(t1["error_code"], "INTERNAL")
            self.assertEqual(t2["target_status"], "pending", "Second target must NOT stay stuck in dispatching")
            self.assertEqual(t2["attempt_count"], 0, "Released second target must NOT consume attempt_count")
        finally:
            conn.close()

        # Next tick must claim and publish p2 cleanly
        res2 = sd.run_dispatch(self.db_path, CHANNELS, client, now_dt + datetime.timedelta(minutes=1))
        self.assertFalse(res2["internal_error"])
        self.assertEqual(res2["claimed_count"], 1)
        self.assertEqual(res2["results"][0]["post_id"], p2)
        self.assertEqual(res2["results"][0]["status"], "published")

        # Also verify fatal 190 path does not crash unhandled if release_unprocessed_targets raises OperationalError
        self._insert_post("190測試一", "190內容一", "2026-12-08T19:02:00+08:00", [("main", "fb")])
        self._insert_post("190測試二", "190內容二", "2026-12-08T19:03:00+08:00", [("main", "fb")])
        c190 = FakeMetaClient()
        c190.fail_next_fb = sd.MetaGraphError("190", "Invalid OAuth access token")
        orig_release = sd.release_unprocessed_targets

        def broken_release(*args, **kwargs):
            raise sqlite3.OperationalError("database is locked during release")

        stderr_buf2 = io.StringIO()
        sd.release_unprocessed_targets = broken_release
        try:
            with redirect_stderr(stderr_buf2):
                res190 = sd.run_dispatch(self.db_path, CHANNELS, c190, now_dt + datetime.timedelta(minutes=2))
        finally:
            sd.release_unprocessed_targets = orig_release

        self.assertTrue(res190["fatal_error"])
        self.assertTrue(res190["internal_error"])
        self.assertIn("ALERT:", stderr_buf2.getvalue())

    def test_post_publish_db_finalize_failure_preserves_remote_id(self):
        """Non-blocking suggestion: if publish succeeded before DB finalize failed, record remote_post_id."""
        now_dt = datetime.datetime(2026, 12, 8, 19, 5, tzinfo=TW)
        pid = self._insert_post("發出後鎖庫保留ID", "發出後鎖庫內容", "2026-12-08T19:00:00+08:00", [("main", "fb")])
        client = FakeMetaClient()
        orig_finalize = sd.finalize_post_status
        called = {"n": 0}

        def fail_once(conn, post_id, now_iso):
            called["n"] += 1
            if called["n"] == 1:
                raise sqlite3.OperationalError("database is locked")
            return orig_finalize(conn, post_id, now_iso)

        sd.finalize_post_status = fail_once
        try:
            res = sd.run_dispatch(self.db_path, CHANNELS, client, now_dt)
        finally:
            sd.finalize_post_status = orig_finalize

        self.assertEqual(res["results"][0]["status"], "failed")
        self.assertEqual(res["results"][0]["error_code"], "INTERNAL")
        conn = sd.open_db(self.db_path)
        try:
            row = conn.execute(
                "SELECT target_status, remote_post_id, error_code, error_message FROM social_post_targets WHERE post_id = ?",
                (pid,),
            ).fetchone()
            self.assertEqual(row["target_status"], "failed")
            self.assertEqual(row["error_code"], "INTERNAL")
            self.assertEqual(row["remote_post_id"], "fb_101")
            self.assertIn("fb_101", row["error_message"])
        finally:
            conn.close()

    def test_approval_recheck_missing_approved_by_only_and_main_exit_codes(self):
        """Cover isolated missing approved_by mutant and main() non-zero exit codes (3 on 190, 5 on internal DB error)."""
        now_dt = datetime.datetime(2026, 12, 8, 19, 5, tzinfo=TW)
        p_missing_by = self._insert_post(
            "只有approved_by為空",
            "有approval_type與approved_at但缺approved_by",
            "2026-12-08T19:00:00+08:00",
            [("main", "fb")],
            status="scheduled",
            is_routine=0,
            approval_type="approver",
            approved_by="",
            approved_at="2026-12-08T10:00:00+08:00",
        )
        client = FakeMetaClient()
        sd.run_dispatch(self.db_path, CHANNELS, client, now_dt)
        self.assertEqual(len(client.calls), 0, "Missing approved_by alone must block dispatch")
        conn = sd.open_db(self.db_path)
        try:
            row = conn.execute("SELECT target_status, error_code FROM social_post_targets WHERE post_id = ?", (p_missing_by,)).fetchone()
            self.assertEqual(row["target_status"], "failed")
            self.assertEqual(row["error_code"], "NOT_APPROVED")
        finally:
            conn.close()

        # Verify main() returns exit code 3 on fatal 190 and exit code 5 on internal_error
        tok_file = pathlib.Path(self._tmp.name) / "meta_token.txt"
        tok_file.write_text("EAAGFAKE_TOKEN_FOR_MAIN_EXIT_TEST", encoding="utf-8")
        try:
            os.chmod(tok_file, 0o600)
        except Exception:
            pass

        cfg_dir = pathlib.Path(self._tmp.name) / "cfg"
        cfg_dir.mkdir()
        (cfg_dir / "channels.json").write_text(
            (ROOT / "config" / "channels.example.json").read_text(encoding="utf-8"),
            encoding="utf-8",
        )

        orig_env = {k: os.environ.get(k) for k in ("SOCIAL_STATE_DIR", "SOCIAL_CONFIG_DIR", "META_SYSTEM_USER_TOKEN_FILE")}
        os.environ["SOCIAL_STATE_DIR"] = str(self._tmp.name)
        os.environ["SOCIAL_CONFIG_DIR"] = str(cfg_dir)
        os.environ["META_SYSTEM_USER_TOKEN_FILE"] = str(tok_file)

        orig_client_cls = sd.MetaGraphClient
        orig_perm = sd.validate_token_file_permissions
        try:
            sd.validate_token_file_permissions = lambda p, **kw: None

            # Case 1: 190 fatal auth -> exit 3
            self._insert_post("main190", "main190內容", "2026-12-08T19:00:00+08:00", [("main", "fb")])

            class Fake190Client(FakeMetaClient):
                def __init__(self, api_ver, token):
                    super().__init__()
                    self.fail_next_fb = sd.MetaGraphError("190", "Invalid OAuth access token")

            sd.MetaGraphClient = Fake190Client
            out1, err1 = io.StringIO(), io.StringIO()
            with redirect_stdout(out1), redirect_stderr(err1):
                rc1 = sd.main(["--now", now_dt.isoformat(timespec="seconds")])
            self.assertEqual(rc1, 3, f"Expected exit code 3 on 190, got {rc1}; out={out1.getvalue()}")

            # Case 2: DB error during MetaGraphError handling -> exit 5
            class Fake500Client(FakeMetaClient):
                def __init__(self, api_ver, token):
                    super().__init__()
                    self.fail_next_fb = sd.MetaGraphError("500", "Server error")

            sd.MetaGraphClient = Fake500Client
            orig_finalize = sd.finalize_post_status
            flag = {"n": 0}

            def lock_once(conn, post_id, now_iso):
                flag["n"] += 1
                if flag["n"] == 1:
                    raise sqlite3.OperationalError("database is locked")
                return orig_finalize(conn, post_id, now_iso)

            sd.finalize_post_status = lock_once
            out2, err2 = io.StringIO(), io.StringIO()
            try:
                with redirect_stdout(out2), redirect_stderr(err2):
                    rc2 = sd.main(["--now", (now_dt + datetime.timedelta(minutes=1)).isoformat(timespec="seconds")])
            finally:
                sd.finalize_post_status = orig_finalize
            self.assertEqual(rc2, 5, f"Expected exit code 5 on internal DB error, got {rc2}; out={out2.getvalue()}")
        finally:
            sd.MetaGraphClient = orig_client_cls
            sd.validate_token_file_permissions = orig_perm
            for k, v in orig_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_retry_after_5min_with_existing_remote_post_id_never_republishes(self):
        """Cora 2nd review required #1: target with recorded remote_post_id retried >5 min later must NOT call Graph API."""
        t0 = datetime.datetime(2026, 12, 8, 19, 5, tzinfo=TW)
        pid = self._insert_post("發出後寫入失敗隔30分重試", "不應重發第二次的內容", "2026-12-08T19:00:00+08:00", [("main", "fb")])

        # Step 1: publish succeeds remotely, DB finalize fails -> marks failed/INTERNAL WITH remote_post_id saved
        client1 = FakeMetaClient()
        orig_finalize = sd.finalize_post_status
        once = {"n": 0}

        def fail_once(conn, post_id, now_iso):
            once["n"] += 1
            if once["n"] == 1:
                raise sqlite3.OperationalError("database is locked")
            return orig_finalize(conn, post_id, now_iso)

        sd.finalize_post_status = fail_once
        try:
            sd.run_dispatch(self.db_path, CHANNELS, client1, t0)
        finally:
            sd.finalize_post_status = orig_finalize

        # Simulate manual reset to pending 30 minutes later (well past 5-min dedup window)
        conn = sd.open_db(self.db_path)
        try:
            conn.execute("UPDATE social_posts SET status = 'scheduled' WHERE id = ?", (pid,))
            conn.execute("UPDATE social_post_targets SET target_status = 'pending', attempt_count = 0 WHERE post_id = ?", (pid,))
            row_before = conn.execute("SELECT remote_post_id FROM social_post_targets WHERE post_id = ?", (pid,)).fetchone()
            self.assertEqual(row_before["remote_post_id"], "fb_101")
        finally:
            conn.close()

        client2 = FakeMetaClient()
        res = sd.run_dispatch(self.db_path, CHANNELS, client2, t0 + datetime.timedelta(minutes=30))
        self.assertEqual(len(client2.calls), 0, "Target with existing remote_post_id must NEVER call Graph API again")
        self.assertEqual(res["results"][0]["status"], "published")
        self.assertEqual(res["results"][0]["remote_post_id"], "fb_101")

        conn = sd.open_db(self.db_path)
        try:
            p = conn.execute("SELECT status FROM social_posts WHERE id = ?", (pid,)).fetchone()
            t = conn.execute("SELECT target_status, remote_post_id FROM social_post_targets WHERE post_id = ?", (pid,)).fetchone()
            self.assertEqual(p["status"], "published")
            self.assertEqual(t["target_status"], "published")
            self.assertEqual(t["remote_post_id"], "fb_101")
        finally:
            conn.close()

    def test_ig_container_update_db_locked_does_not_strand_batch(self):
        """Cora 2nd review should-fix #2: real DB lock during IG remote_container_id UPDATE must not leave open tx or strand batch."""
        now_dt = datetime.datetime(2026, 12, 8, 19, 5, tzinfo=TW)
        p1 = self._insert_post(
            "IG鎖庫測試",
            "IG內文",
            "2026-12-08T19:00:00+08:00",
            [("main", "ig")],
            image_url="https://media.example.org/ig_lock.jpg",
        )
        p2 = self._insert_post("後續FB不卡住", "FB內文", "2026-12-08T19:01:00+08:00", [("main", "fb")])

        # Hold a real SQLite write lock in a second connection during create_ig_container so UPDATE hits real 'database is locked',
        # then release lock right after OperationalError so fallback mark + release succeed on clean autocommit connection.
        blocker = sqlite3.connect(str(self.db_path), isolation_level=None)
        client = FakeMetaClient()
        orig_create = client.create_ig_container

        def create_and_lock(ig_id, image_url, caption):
            cid = orig_create(ig_id, image_url, caption)
            blocker.execute("BEGIN IMMEDIATE")
            return cid

        client.create_ig_container = create_and_lock

        orig_open = sd.open_db

        def fast_timeout_open(path):
            c = orig_open(path)
            c.execute("PRAGMA busy_timeout = 30;")
            return c

        orig_mark = sd._mark_target_internal_failed

        def release_blocker_then_mark(*args, **kwargs):
            if blocker.in_transaction:
                blocker.execute("ROLLBACK")
            return orig_mark(*args, **kwargs)

        stderr_buf = io.StringIO()
        sd.open_db = fast_timeout_open
        sd._mark_target_internal_failed = release_blocker_then_mark
        try:
            with redirect_stderr(stderr_buf):
                res = sd.run_dispatch(self.db_path, CHANNELS, client, now_dt)
        finally:
            if blocker.in_transaction:
                blocker.execute("ROLLBACK")
            blocker.close()
            sd.open_db = orig_open
            sd._mark_target_internal_failed = orig_mark

        self.assertEqual(res["results"][0]["status"], "failed")
        self.assertEqual(res["results"][0]["error_code"], "INTERNAL")
        conn = sd.open_db(self.db_path)
        try:
            t1 = conn.execute("SELECT target_status, error_code FROM social_post_targets WHERE post_id = ?", (p1,)).fetchone()
            t2 = conn.execute("SELECT target_status, attempt_count FROM social_post_targets WHERE post_id = ?", (p2,)).fetchone()
            self.assertEqual(t1["target_status"], "failed")
            self.assertEqual(t1["error_code"], "INTERNAL")
            # Second target must NOT be stranded in dispatching (either published cleanly or released back to pending)
            self.assertIn(t2["target_status"], ("published", "pending"), f"Second target stranded: {dict(t2)}")
        finally:
            conn.close()

    def test_dedup_checks_up_to_10_recent_posts_and_handles_meta_utc_offset(self):
        """Cora 2nd review should-fix #3 + Meta +0000 timestamp + mask_secrets diagnostic preservation."""
        self.assertEqual(sd.DUPLICATE_FETCH_LIMIT, 10)
        now_dt = datetime.datetime(2026, 12, 8, 19, 5, tzinfo=TW)  # 11:05:00+0000

        # Place matching post at position #6 (index 5) out of 10 with Meta's real +0000 offset format
        recent = [
            {"id": f"fb_other_{i}", "message": f"同班其他貼文 {i}", "created_time": "2026-12-08T11:04:00+0000"}
            for i in range(5)
        ]
        recent.append({"id": "fb_match_6", "message": "目標全文相同貼文", "created_time": "2026-12-08T11:02:00+0000"})
        for i in range(4):
            recent.append({"id": f"fb_tail_{i}", "message": f"更舊貼文 {i}", "created_time": "2026-12-08T11:01:00+0000"})

        dup = sd.find_recent_duplicate(recent, "目標全文相同貼文", now_dt, "fb")
        self.assertEqual(dup, "fb_match_6", "Dedup must scan up to 10 recent items and parse +0000 timestamps")

        # Verify MetaGraphClient sends limit=10 on GET /posts and /media
        c = sd.MetaGraphClient("v20.0", "EAAGFAKE_TOKEN_1234567890123456")
        c._page_tokens["10001"] = "EAAGPAGE_TOKEN_1234567890123456"
        seen_params = []

        def spy_request(method, path, params=None, token=None):
            seen_params.append((path, dict(params or {})))
            return {"data": []}

        c._request = spy_request
        c.get_recent_fb_posts("10001")
        c.get_recent_ig_media("20001")
        self.assertEqual(seen_params[0][1].get("limit"), "10")
        self.assertEqual(seen_params[1][1].get("limit"), "10")

        # Verify mask_secrets preserves human-readable 190 error message while still redacting real tokens
        diag = sd.mask_secrets("Error validating access token: Session has expired on Tuesday")
        self.assertIn("Session has expired", diag)
        redacted = sd.mask_secrets("access_token=EAAG1234567890abcdef123456 token: 0123456789abcdefghij1234")
        self.assertNotIn("EAAG1234567890", redacted)
        self.assertNotIn("0123456789abcdefghij1234", redacted)

    def test_load_channels_map_rejects_example_fallback_outside_dry_run(self):
        """Cora 2nd review should-fix #4: refuse channels.example.json outside --dry-run."""
        fake_repo = pathlib.Path(self._tmp.name) / "fake_repo"
        (fake_repo / "config").mkdir(parents=True)
        (fake_repo / "config" / "channels.example.json").write_text(
            (ROOT / "config" / "channels.example.json").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        orig_cfg = os.environ.pop("SOCIAL_CONFIG_DIR", None)
        try:
            with self.assertRaises(RuntimeError):
                sd.load_channels_map(fake_repo, {}, allow_example_fallback=False)
            ex = sd.load_channels_map(fake_repo, {}, allow_example_fallback=True)
            self.assertIn("main", ex)
        finally:
            if orig_cfg is not None:
                os.environ["SOCIAL_CONFIG_DIR"] = orig_cfg

    def test_backup_sqlite_validates_retention_and_cleans_tmp_on_failure(self):
        """Cora 2nd review should-fix #5 + retention guard."""
        bash = shutil.which("bash")
        if os.name == "nt":
            git_bash = pathlib.Path(r"C:\Program Files\Git\bin\bash.exe")
            if git_bash.is_file():
                bash = str(git_bash)
        if not bash:
            self.skipTest("bash not available")

        state_dir = pathlib.Path(self._tmp.name) / "state_ret"
        backup_dir = pathlib.Path(self._tmp.name) / "backups_ret"
        state_dir.mkdir()
        db = state_dir / "social.sqlite"
        conn = sqlite3.connect(str(db))
        conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        conn.close()

        env = os.environ.copy()
        env["SOCIAL_STATE_DIR"] = str(state_dir)
        env["SOCIAL_BACKUP_DIR"] = str(backup_dir)
        env["SOCIAL_BACKUP_RETENTION"] = "0"
        r_bad = subprocess.run([bash, str(ROOT / "tools" / "backup_sqlite.sh")], capture_output=True, text=True, env=env)
        self.assertNotEqual(r_bad.returncode, 0, "SOCIAL_BACKUP_RETENTION=0 must fail")

        # Corrupt DB -> integrity_check or backup fails; trap must leave ZERO .tmp files behind
        corrupt_dir = pathlib.Path(self._tmp.name) / "state_corrupt"
        corrupt_bak = pathlib.Path(self._tmp.name) / "backups_corrupt"
        corrupt_dir.mkdir()
        (corrupt_dir / "social.sqlite").write_bytes(b"NOT A VALID SQLITE FILE" * 100)
        env2 = os.environ.copy()
        env2["SOCIAL_STATE_DIR"] = str(corrupt_dir)
        env2["SOCIAL_BACKUP_DIR"] = str(corrupt_bak)
        env2["SOCIAL_BACKUP_RETENTION"] = "5"
        r_corrupt = subprocess.run([bash, str(ROOT / "tools" / "backup_sqlite.sh")], capture_output=True, text=True, env=env2)
        self.assertNotEqual(r_corrupt.returncode, 0, "Corrupt SQLite file must fail backup")
        if corrupt_bak.is_dir():
            self.assertEqual(list(corrupt_bak.glob("*.tmp")), [], "trap must remove leftover .tmp file on failure")

    def test_five_platforms_dispatch_and_url_readback(self):
        """All 5 platforms (FB/IG/Threads/Telegram/Discord) publish after approval and persist remote_post_url."""
        channels = {
            "main": {
                "key": "main",
                "name": "Main Org",
                "fb_page_id": "10001",
                "fb_enabled": True,
                "ig_enabled": True,
                "ig_business_id": "20001",
                "threads_enabled": True,
                "threads_user_id": "30001",
                "telegram_enabled": True,
                "telegram_chat_id": "@example_org",
                "telegram_public_username": "example_org",
                "discord_enabled": True,
                "discord_guild_id": "7770001",
                "discord_channel_id": "8880002",
            }
        }
        pid = self._insert_post(
            "Five-platform sync",
            "五家同步測試內文",
            "2027-01-03T10:00:00+08:00",
            [
                ("main", "fb"),
                ("main", "ig"),
                ("main", "threads"),
                ("main", "telegram"),
                ("main", "discord"),
            ],
            link_url="https://example.org/news/1",
            image_url="https://media.example.org/social/20270103-abcdef123456.jpg",
        )
        meta = FakeMetaClient()
        th = FakeThreadsClient()
        tg = FakeTelegramClient()
        dc = FakeDiscordClient()
        now = datetime.datetime(2027, 1, 3, 10, 5, tzinfo=TW)

        res = sd.run_dispatch(
            self.db_path,
            channels,
            meta,
            now,
            unpublished_test_mode=True,
            threads_client=th,
            telegram_client=tg,
            discord_client=dc,
            sleep_fn=lambda _: None,
        )
        self.assertFalse(res["fatal_error"])
        self.assertEqual(len(res["results"]), 5)
        self.assertTrue(all(r["status"] == "published" for r in res["results"]))

        conn = sd.open_db(self.db_path)
        try:
            rows = {
                r["platform"]: dict(r)
                for r in conn.execute("SELECT * FROM social_post_targets WHERE post_id = ?", (pid,)).fetchall()
            }
            self.assertTrue(rows["fb"]["remote_post_url"].startswith("https://www.facebook.com/10001/posts/"))
            self.assertTrue(rows["ig"]["remote_post_url"].startswith("https://www.instagram.com/p/"))
            self.assertTrue(rows["threads"]["remote_post_url"].startswith("https://www.threads.net/@example_org/post/"))
            self.assertTrue(rows["telegram"]["remote_post_url"].startswith("https://t.me/example_org/"))
            self.assertTrue(rows["discord"]["remote_post_url"].startswith("https://discord.com/channels/7770001/8880002/"))

            post_status = conn.execute("SELECT status FROM social_posts WHERE id = ?", (pid,)).fetchone()[0]
            self.assertEqual(post_status, "published")
            audits = [r[0] for r in conn.execute("SELECT note FROM social_audit_logs WHERE post_id = ?", (pid,)).fetchall()]
            self.assertTrue(any("https://t.me/example_org/" in n for n in audits))
            self.assertTrue(any("https://discord.com/channels/7770001/8880002/" in n for n in audits))
        finally:
            conn.close()

    def test_threads_tg_discord_guards_secret_masking_and_bearer_auth(self):
        """Verify Threads Bearer header, secret masking for Discord/Telegram/Threads, and rate-limit/auth errors."""
        th = sd.ThreadsGraphClient("THAASECRET_TOKEN_ABCDEF1234567890")
        req = th._build_request("GET", "30001/threads", {"fields": "id"})
        self.assertEqual(req.get_header("Authorization"), "Bearer THAASECRET_TOKEN_ABCDEF1234567890")
        self.assertNotIn("THAASECRET", req.full_url)

        # Secret masking for all new platforms
        raw_err = (
            "Failed POST https://discord.com/api/webhooks/1234567890/AbCdEfGhIjKlMnOpQrStUvWxYz123456 "
            "and https://api.telegram.org/bot987654321:AAHfakeTelegramSecretToken12345678/sendMessage "
            "with THAA1234567890abcdefghij123456"
        )
        masked = sd.mask_secrets(raw_err)
        self.assertNotIn("AbCdEfGhIjKlMnOpQrStUvWxYz123456", masked)
        self.assertNotIn("AAHfakeTelegramSecretToken", masked)
        self.assertNotIn("THAA1234567890", masked)
        self.assertIn("***REDACTED***", masked)

        # Telegram 429 rate-limit backoff does not consume retry attempt; Discord 404 is fatal auth abort
        channels = {
            "main": {
                "key": "main",
                "name": "Main Org",
                "fb_page_id": "10001",
                "fb_enabled": True,
                "ig_enabled": False,
                "telegram_enabled": True,
                "telegram_chat_id": "@example_org",
                "discord_enabled": True,
                "discord_guild_id": "7770001",
                "discord_channel_id": "8880002",
            }
        }
        pid = self._insert_post(
            "TG 429 and Discord 404",
            "限流與失敗防護測試",
            "2027-01-03T11:00:00+08:00",
            [("main", "telegram"), ("main", "discord")],
        )
        tg = FakeTelegramClient()
        tg.fail_next = sd.MetaGraphError("429", "Too Many Requests")
        dc = FakeDiscordClient()
        dc.fail_next = sd.MetaGraphError("DISCORD_WEBHOOK_NOT_FOUND", "Unknown Webhook")
        now = datetime.datetime(2027, 1, 3, 11, 5, tzinfo=TW)

        res = sd.run_dispatch(self.db_path, channels, FakeMetaClient(), now, telegram_client=tg, discord_client=dc)
        self.assertTrue(res["fatal_error"])
        by_plat = {r["target_id"]: r for r in res["results"]}
        self.assertTrue(any(r.get("rate_limited") for r in by_plat.values()))
        self.assertTrue(any(r.get("fatal_auth") for r in by_plat.values()))

    def test_legacy_v051_schema_auto_migrates_preserving_rows(self):
        """Opening a v0.5.1 DB (fb/ig only, no remote_post_url) auto-migrates cleanly without data loss."""
        legacy_db = pathlib.Path(self._tmp.name) / "legacy_v051.sqlite"
        conn = sqlite3.connect(str(legacy_db))
        conn.executescript(
            """
            CREATE TABLE social_posts (
                id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, body TEXT NOT NULL,
                ig_body_override TEXT NOT NULL DEFAULT '', link_url TEXT NOT NULL DEFAULT '',
                image_object_key TEXT NOT NULL DEFAULT '', image_public_url TEXT NOT NULL DEFAULT '',
                is_routine INTEGER NOT NULL DEFAULT 0, routine_category TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL, scheduled_at TEXT NOT NULL, created_by TEXT NOT NULL,
                updated_by TEXT NOT NULL, submitted_at TEXT NOT NULL DEFAULT '',
                approved_by TEXT NOT NULL DEFAULT '', approved_at TEXT NOT NULL DEFAULT '',
                approval_type TEXT NOT NULL DEFAULT '', rejected_reason TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE social_post_targets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                post_id INTEGER NOT NULL REFERENCES social_posts(id) ON DELETE CASCADE,
                channel_key TEXT NOT NULL,
                platform TEXT NOT NULL CHECK (platform IN ('fb', 'ig')),
                target_status TEXT NOT NULL CHECK (target_status IN ('pending', 'dispatching', 'published', 'failed', 'cancelled')),
                idempotency_key TEXT NOT NULL UNIQUE,
                attempt_count INTEGER NOT NULL DEFAULT 0,
                remote_container_id TEXT NOT NULL DEFAULT '',
                remote_post_id TEXT NOT NULL DEFAULT '',
                error_code TEXT NOT NULL DEFAULT '',
                error_message TEXT NOT NULL DEFAULT '',
                published_at TEXT NOT NULL DEFAULT '',
                last_attempt_at TEXT NOT NULL DEFAULT ''
            );
            INSERT INTO social_posts (title, body, status, scheduled_at, created_by, updated_by, created_at, updated_at)
            VALUES ('Legacy Post', 'Body', 'published', '2026-12-31T10:00:00+08:00', 'a@example.org', 'a@example.org', '2026-12-30T10:00:00+08:00', '2026-12-30T10:00:00+08:00');
            INSERT INTO social_post_targets (post_id, channel_key, platform, target_status, idempotency_key, remote_post_id)
            VALUES (1, 'main', 'fb', 'published', 'post_1_main_fb', 'fb_old_1');
            """
        )
        conn.close()

        migrated = sd.open_db(legacy_db)
        try:
            old_row = migrated.execute("SELECT remote_post_id, remote_post_url FROM social_post_targets WHERE id = 1").fetchone()
            self.assertEqual(old_row["remote_post_id"], "fb_old_1")
            self.assertEqual(old_row["remote_post_url"], "")
            # Now threads/telegram/discord inserts must succeed
            migrated.execute(
                "INSERT INTO social_post_targets (post_id, channel_key, platform, target_status, idempotency_key, remote_post_url) "
                "VALUES (1, 'main', 'threads', 'published', 'post_1_main_threads', 'https://www.threads.net/@ex/post/1')"
            )
            migrated.execute(
                "INSERT INTO social_post_targets (post_id, channel_key, platform, target_status, idempotency_key) "
                "VALUES (1, 'main', 'telegram', 'pending', 'post_1_main_telegram')"
            )
            migrated.execute(
                "INSERT INTO social_post_targets (post_id, channel_key, platform, target_status, idempotency_key) "
                "VALUES (1, 'main', 'discord', 'pending', 'post_1_main_discord')"
            )
        finally:
            migrated.close()

    def test_check_token_expiries_thresholds_and_never_expires(self):
        """Verify 14d/7d/3d/expired alerting thresholds and safe non-secret output."""
        meta_file = pathlib.Path(self._tmp.name) / "token_meta.json"
        meta_file.write_text(
            json.dumps(
                {
                    "tokens": [
                        {"platform": "fb", "label": "System User", "expires_at": None},
                        {"platform": "threads", "label": "Threads 60d", "expires_at": "2027-01-09T12:00:00+08:00"},
                        {"platform": "linkedin", "label": "LinkedIn Org", "expires_at": "2027-01-05T12:00:00+08:00"},
                        {"platform": "telegram", "label": "TG Bot", "expires_at": "2027-02-20T12:00:00+08:00"},
                        {"platform": "old", "label": "Expired Token", "expires_at": "2027-01-02T12:00:00+08:00"},
                    ]
                }
            ),
            encoding="utf-8",
        )
        now = datetime.datetime(2027, 1, 3, 12, 0, tzinfo=TW)
        rep = sd.check_token_expiries(meta_file, now)
        self.assertFalse(rep["ok"])
        statuses = {t["platform"]: t["status"] for t in rep["tokens"]}
        self.assertEqual(statuses["fb"], "never_expires")
        self.assertEqual(statuses["threads"], "warning")
        self.assertEqual(statuses["linkedin"], "critical")
        self.assertEqual(statuses["telegram"], "ok")
        self.assertEqual(statuses["old"], "expired")
        self.assertEqual(len(rep["alerts"]), 3)


if __name__ == "__main__":
    unittest.main()
