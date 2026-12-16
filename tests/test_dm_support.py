#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Automated test suite for Social Scheduler DM AI Customer Support module.

Covers:
1. Open-source config templates & zero internal info in docs/dm-ai-spec.md
2. Webhook signature verification (Meta X-Hub-Signature-256 + challenge, LINE X-Line-Signature, non-ASCII safety)
3. Mandatory salted sender hashing (DM_SENDER_HASH_SALT)
4. NFKC PII redaction & hard safety guards (fullwidth, +886, street-only address, Chinese numerals, spaced/Simplified/combo keywords)
5. SQLite WAL schema coexistence with W1 db/schema.sql + append-only dm_audit_logs triggers (UPDATE / DELETE / INSERT OR REPLACE)
6. End-to-end routing across LINE / FB / IG + repeat-sender cooldown escalation + model free-text sanitization
7. Recovery from mid-processing crash (SystemExit during classify) & failed escalation retry + sweep (retry_pending_dms)
8. Separate try/ROLLBACK when delivery succeeds but DB persistence fails
"""
from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import logging
import os
import pathlib
import re
import sqlite3
import sys
import tempfile
import unicodedata

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import dm_support as dm

TEST_SALT = "unit-test-salt-for-dm-support-0123456789"


def _make_meta_sig(raw: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()


def _make_line_sig(raw: bytes, secret: str) -> str:
    return base64.b64encode(hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).digest()).decode("ascii")


def test_config_templates_and_open_source_hygiene():
    ch = dm.load_channels_config(ROOT / "config/dm_channels.example.json")
    assert ch["schema_version"] == 1
    assert set(ch["platforms"].keys()) == {"fb", "ig", "line"}
    assert ch["platforms"]["fb"]["enabled"] is True
    assert ch["platforms"]["ig"]["enabled"] is True
    assert ch["platforms"]["line"]["enabled"] is False
    assert ch["escalation_channels"] == ["telegram", "discord"]
    assert ch["repeat_auto_reply_cooldown_hours"] == 24
    assert ch["max_escalation_retries"] == 10
    assert dm.DEFAULT_MAX_RETRY_ATTEMPTS == 10
    assert dm.DEFAULT_RETRY_MAX_SECONDS == 3600

    faq_cfg, faq_map = dm.load_faq_config(ROOT / "config/dm_faq.example.json")
    assert faq_cfg["schema_version"] == 1
    assert set(faq_cfg["categories"]) == {
        "directory",
        "donation_receipt",
        "member_account",
        "points_redemption",
    }
    assert len(faq_map) >= 4

    # Must-Fix #3: docs/dm-ai-spec.md MUST contain zero organization-specific host codes, ticket IDs, or handles
    spec_text = (ROOT / "docs/dm-ai-spec.md").read_text(encoding="utf-8")
    assert re.search(r"\bvm\d{2}\b", spec_text, re.I) is None, "Host code leaked in docs/dm-ai-spec.md"
    assert re.search(r"\b\d{16}\b", spec_text) is None, "Ticket ID leaked in docs/dm-ai-spec.md"

    env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "DM_SENDER_HASH_SALT=" in env_example


def test_sender_hash_salt_required():
    # Should-Fix #8: reject startup / hashing without DM_SENDER_HASH_SALT
    for bad_env in ({}, {"DM_SENDER_HASH_SALT": ""}, {"DM_SENDER_HASH_SALT": "too-short"}):
        rejected = False
        try:
            dm.require_sender_hash_salt(bad_env)
        except RuntimeError:
            rejected = True
        assert rejected, f"Weak/missing salt was not rejected: {bad_env}"

    assert dm.require_sender_hash_salt({"DM_SENDER_HASH_SALT": TEST_SALT}) == TEST_SALT

    for bad_salt in ("", "a", "too-short-15chr"):
        bad_rejected = False
        try:
            dm.hash_sender_id("fb", "U1001", salt=bad_salt)
        except ValueError:
            bad_rejected = True
        assert bad_rejected, f"Short/empty salt must raise ValueError: {bad_salt!r}"

    h1 = dm.hash_sender_id("fb", "U1001", salt=TEST_SALT)
    h2 = dm.hash_sender_id("fb", "U1001", salt=TEST_SALT + "-other")
    assert len(h1) == 32 and h1 != h2


def test_pii_redaction_and_hard_guards_nfkc_keywords_money():
    # Standard PII
    raw = (
        "我叫王小明，身分證 A123456789，手機 0912-345-678，"
        "市話 (02)2345-6789，Email user@example.org，"
        "住在台北市大安區仁愛路100號，帳號 123456789012。"
    )
    masked = dm.redact_pii_for_notice(raw)
    for leaked in ("A123456789", "0912-345-678", "(02)2345-6789", "user@example.org", "仁愛路100號", "123456789012"):
        assert leaked not in masked, f"PII leaked in escalation notice: {leaked}"
    assert "[身分證已遮罩]" in masked
    assert "[電話已遮罩]" in masked
    assert "[Email已遮罩]" in masked
    assert "[地址已遮罩]" in masked
    assert "[帳號已遮罩]" in masked

    # Must-Fix #1: fullwidth, +886 mobile, street-only address (no city/district)
    bypass_pii_cases = [
        ("email: user＠example.org", "pii_email", "user@example.org", "[Email已遮罩]"),
        ("身分證 Ａ１２３４５６７８９", "pii_national_id", "A123456789", "[身分證已遮罩]"),
        ("電話 +886 912 345 678", "pii_mobile", "912 345 678", "[電話已遮罩]"),
        ("聯絡 ＋886-912-345-678", "pii_mobile", "912-345-678", "[電話已遮罩]"),
        ("住台北市仁愛路四段100號", "pii_address", "仁愛路四段100號", "[地址已遮罩]"),
        ("住台北市仁爱路四段100号", "pii_address", "仁爱路四段100号", "[地址已遮罩]"),
        ("仁愛路100號5樓", "pii_address", "仁愛路100號", "[地址已遮罩]"),
        ("台灣大道二段200巷12弄3號", "pii_address", "台灣大道二段", "[地址已遮罩]"),
        # Round-2 Should-Fix #3: segmented/dot/Chinese phone, obfuscated email, spaced ID, Chinese street number, segmented acct
        ("手機 09 1234 5678", "pii_mobile", "09 1234 5678", "[電話已遮罩]"),
        ("聯絡 0912.345.678", "pii_mobile", "0912.345.678", "[電話已遮罩]"),
        ("我的電話是零九一二三四五六七八", "pii_mobile", "零九一二三四五六七八", "[電話已遮罩]"),
        ("信箱 user at example dot org", "pii_email", "user at example dot org", "[Email已遮罩]"),
        ("聯絡 user [at] example.org", "pii_email", "user [at] example.org", "[Email已遮罩]"),
        ("身分證 A 123 456 789", "pii_national_id", "A 123 456 789", "[身分證已遮罩]"),
        ("住在台北市信義區松仁路一百號", "pii_address", "松仁路一百號", "[地址已遮罩]"),
        ("郵局帳號 0001234-0123456", "pii_account_number", "0001234-0123456", "[帳號已遮罩]"),
        # Round-3 Low #4: at+real-dot email, mixed Arabic/Chinese mobile, mixed-sep account, spaced local-part email
        ("聯絡 user at example.org", "pii_email", "user at example.org", "[Email已遮罩]"),
        ("手機 09一二三四五六七八", "pii_mobile", "09一二三四五六七八", "[電話已遮罩]"),
        ("帳號 0001234-012 3456", "pii_account_number", "0001234-012 3456", "[帳號已遮罩]"),
        ("信箱 u s e r @ example.org", "pii_email", "u s e", "[Email已遮罩]"),
    ]
    for sample, expected_reason, forbidden_out, expected_mask in bypass_pii_cases:
        reasons = dm.detect_force_human_reasons(sample)
        assert expected_reason in reasons, f"Guard missed {sample!r}: got {reasons}"
        red = dm.redact_pii_for_notice(sample)
        assert forbidden_out not in red, f"Redaction leaked {forbidden_out!r} in {red!r}"
        assert expected_mask in red, f"Expected mask {expected_mask!r} missing in {red!r}"
    assert dm.redact_pii_for_notice("信箱 u s e r @ example.org") == "信箱 [Email已遮罩]"

    # Should-Fix #1: spaced, Simplified Chinese, and synonym/combo keywords
    keyword_bypass_cases = [
        "我想改資料",
        "幫我把教會電話改成新的",
        "收據可以再寄一次嗎",
        "我的收據沒收到",
        "幫我查我的收據",
        "退 費",
        "我要退费",
        "我 要 改 抬頭",
    ]
    for sample in keyword_bypass_cases:
        reasons = dm.detect_force_human_reasons(sample)
        assert reasons, f"Keyword/combo guard missed {sample!r}"

    # Should-Fix #2: Chinese numeral money amounts
    for sample in ("我奉獻了五千元", "匯了 5 千", "伍仟元", "五千塊錢", "捐了兩萬塊", "NT$ 1,200", "捐了五千"):
        reasons = dm.detect_force_human_reasons(sample)
        assert "money_amount_mentioned" in reasons, f"Money guard missed {sample!r}: got {reasons}"

    # Negative controls: benign FAQ queries (2-3 per FAQ entry) & idioms/verses/dates MUST NOT trigger redline
    benign_cases = [
        # faq_directory_lookup
        "請問教會名錄怎麼查？",
        "想查附近教會的聚會時間要去哪裡看？",
        "中山路的教會幾點聚會？",
        # faq_donation_receipt (including "我的收據什麼時候會寄")
        "我的收據什麼時候會寄？",
        "請問年度收據何時寄發？",
        "請問 2026-12-16 奉獻收據預計什麼時候會寄發？共 3 本書。",
        # faq_member_phone_verify
        "請問手機認證收不到簡訊？",
        "我註冊會員帳號一直沒收到驗證碼怎麼辦？",
        "手機認證簡訊大概要等多久？",
        # faq_points_shipping
        "點數中心兌換後大概何時出貨？",
        "兌換禮品通常幾天會寄出？",
        "點數兌換一般要幾個工作天？",
        # Non-money idioms, scripture counts, dates, non-modify "悔改"
        "千萬不要忘記本週聚會時間",
        "五餅二魚餵飽五千人的經文在哪",
        "十萬火急！聚會在哪",
        "兩千年前耶穌說的話",
        "一萬年太久",
        "悔改的資料哪裡找",
        "五塊餅兩條魚",
        "改天再問資料",
        "改變我生命的經文資料",
        "ISBN 978-986-123-456-7",
        "ISBN-13: 9789861234567",
        "2026/12/16 的約翰福音3:16 讀經進度",
    ]
    for benign in benign_cases:
        assert dm.detect_force_human_reasons(benign) == [], f"False positive guard on {benign!r}: {dm.detect_force_human_reasons(benign)}"
        red_benign = dm.redact_pii_for_notice(benign)
        assert "已遮罩" not in red_benign, f"Over-redacted benign text: {red_benign!r}"
        assert red_benign == unicodedata.normalize("NFKC", benign)
    assert "pii_landline" in dm.detect_force_human_reasons("教會電話改為 02-2345-6789")


def test_webhook_signatures_including_non_ascii():
    body = b'{"object":"page","entry":[{"id":"123"}]}'
    assert dm.verify_meta_signature(body, _make_meta_sig(body, "meta-sec"), "meta-sec") is True
    assert dm.verify_meta_signature(body, _make_meta_sig(body, "wrong"), "meta-sec") is False
    assert dm.verify_meta_signature(body, "sha1=deadbeef", "meta-sec") is False
    assert dm.verify_meta_signature(body, _make_meta_sig(body, ""), "") is False
    # Should-Fix #3: non-ASCII signature header MUST return False instead of TypeError
    assert dm.verify_meta_signature(body, "sha256=" + ("é" * 64), "meta-sec") is False

    assert dm.verify_meta_challenge("subscribe", "tok123", "chal999", "tok123") == "chal999"
    assert dm.verify_meta_challenge("subscribe", "bad", "chal999", "tok123") is None
    assert dm.verify_meta_challenge("unsubscribe", "tok123", "chal999", "tok123") is None
    assert dm.verify_meta_challenge("subscribe", "", "chal999", "") is None
    assert dm.verify_meta_challenge("subscribe", "é", "chal999", "tok123") is None

    line_body = b'{"events":[{"type":"message"}]}'
    assert dm.verify_line_signature(line_body, _make_line_sig(line_body, "line-sec"), "line-sec") is True
    assert dm.verify_line_signature(line_body, _make_line_sig(line_body, "wrong"), "line-sec") is False
    assert dm.verify_line_signature(line_body, "", "line-sec") is False
    assert dm.verify_line_signature(line_body, _make_line_sig(line_body, ""), "") is False
    assert dm.verify_line_signature(line_body, "é", "line-sec") is False


def test_schema_coexistence_and_immutability():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = pathlib.Path(tmp) / "social.sqlite"
        conn = dm.open_dm_db(db_path, ROOT / "db/schema.sql")
        conn.executescript((ROOT / "db/dm_schema.sql").read_text(encoding="utf-8"))

        now = dm.now_tw_iso()
        cur = conn.execute(
            """
            INSERT INTO dm_messages (
                platform, channel_key, external_msg_id, sender_id_hash,
                message_text, category, status, received_at, updated_at
            ) VALUES ('fb', 'main', 'mid-trig-1', 'hash1', 'hello', 'human', 'received', ?, ?)
            """,
            (now, now),
        )
        msg_id = int(cur.lastrowid)
        aud_cur = conn.execute(
            "INSERT INTO dm_audit_logs (dm_message_id, actor, action, detail, created_at) VALUES (?, 'system', 'receive', 'ok', ?)",
            (msg_id, now),
        )
        audit_id = int(aud_cur.lastrowid)

        # Positive control: UPDATE must fail
        update_blocked = False
        try:
            conn.execute("UPDATE dm_audit_logs SET detail = 'tampered' WHERE dm_message_id = ?", (msg_id,))
        except sqlite3.IntegrityError as exc:
            assert "append-only" in str(exc)
            update_blocked = True
        assert update_blocked, "dm_audit_logs UPDATE was not blocked by trigger"

        # Positive control: DELETE must fail
        delete_blocked = False
        try:
            conn.execute("DELETE FROM dm_audit_logs WHERE dm_message_id = ?", (msg_id,))
        except sqlite3.IntegrityError as exc:
            assert "append-only" in str(exc)
            delete_blocked = True
        assert delete_blocked, "dm_audit_logs DELETE was not blocked by trigger"

        # Should-Fix #4: INSERT OR REPLACE overwriting existing id must fail
        replace_blocked = False
        try:
            conn.execute(
                """
                INSERT OR REPLACE INTO dm_audit_logs (id, dm_message_id, actor, action, detail, created_at)
                VALUES (?, ?, 'attacker', 'receive', 'tampered', '2000-01-01T00:00:00+08:00')
                """,
                (audit_id, msg_id),
            )
        except sqlite3.IntegrityError as exc:
            assert "append-only" in str(exc)
            replace_blocked = True
        assert replace_blocked, "dm_audit_logs INSERT OR REPLACE was not blocked by trigger"

        # Verify original row intact
        kept = conn.execute("SELECT actor, detail FROM dm_audit_logs WHERE id = ?", (audit_id,)).fetchone()
        assert kept["actor"] == "system" and kept["detail"] == "ok"
        conn.close()


def test_end_to_end_three_platforms_and_safety_guards():
    ch_cfg = dm.load_channels_config(ROOT / "config/dm_channels.example.json")
    ch_cfg["platforms"]["line"]["enabled"] = True
    _, faq_map = dm.load_faq_config(ROOT / "config/dm_faq.example.json")

    with tempfile.TemporaryDirectory() as tmp:
        db_path = pathlib.Path(tmp) / "social.sqlite"
        conn = dm.open_dm_db(db_path, ROOT / "db/dm_schema.sql")

        sent_replies = []
        tg_notices = []

        def fake_reply(platform: str, sender_id: str, text: str) -> None:
            sent_replies.append((platform, sender_id, text))

        def fake_tg(payload: dict) -> None:
            tg_notices.append(payload)

        # Missing or short (< 16 chars) salt in process_incoming_dm must be rejected
        for bad_salt in ("", "a"):
            salt_err = False
            try:
                dm.process_incoming_dm(
                    conn,
                    dm.IncomingDM(platform="fb", external_msg_id=f"fb-nosalt-{bad_salt}", sender_id="FB0", message_text="hi"),
                    ch_cfg,
                    faq_map,
                    lambda _t, _c: {"category": "human", "confidence": 0.9},
                    fake_reply,
                    fake_tg,
                    sender_salt=bad_salt,
                )
            except ValueError:
                salt_err = True
            assert salt_err, f"process_incoming_dm must reject short/empty sender_salt: {bad_salt!r}"

        # 1) LINE, FB, IG: each 1 FAQ auto-reply + 1 human escalation
        faq_cases = [
            ("line", "line-faq-1", "U1001", "請問教會名錄怎麼查？", "faq_directory_lookup"),
            ("fb", "fb-faq-1", "FB2001", "請問奉獻收據什麼時候寄發？", "faq_donation_receipt"),
            ("ig", "ig-faq-1", "IG3001", "點數中心兌換後大概何時出貨？", "faq_points_shipping"),
        ]
        for plat, mid, uid, text, expected_fid in faq_cases:
            def cls_faq(_txt, _cat, fid=expected_fid, expected_text=text, forbidden_uid=uid):
                assert _txt == expected_text
                assert forbidden_uid not in _txt
                assert "SecretDisplayName" not in _txt
                return {
                    "category": "faq",
                    "faq_id": fid,
                    "confidence": 0.92,
                    "reply_text": "HALLUCINATED_FREEFORM_ANSWER",
                }

            res = dm.process_incoming_dm(
                conn,
                dm.IncomingDM(
                    platform=plat,
                    external_msg_id=mid,
                    sender_id=uid,
                    sender_label="SecretDisplayName",
                    message_text=text,
                ),
                ch_cfg,
                faq_map,
                cls_faq,
                fake_reply,
                fake_tg,
                sender_salt=TEST_SALT,
            )
            assert res.duplicate is False
            assert res.category == "faq"
            assert res.status == "auto_replied"
            assert res.auto_replied is True
            assert res.faq_id == expected_fid
            assert res.reply_text == faq_map[expected_fid]["answer"]
            assert "HALLUCINATED" not in res.reply_text

        assert len(sent_replies) == 3
        assert len(tg_notices) == 0

        # Duplicate redelivery of completed message must NOT re-send reply
        dup = dm.process_incoming_dm(
            conn,
            dm.IncomingDM(platform="line", external_msg_id="line-faq-1", sender_id="U1001", message_text="請問教會名錄怎麼查？"),
            ch_cfg,
            faq_map,
            lambda _t, _c: (_ for _ in ()).throw(AssertionError("classifier must not run on duplicate")),
            fake_reply,
            fake_tg,
            sender_salt=TEST_SALT,
        )
        assert dup.duplicate is True
        assert dup.status == "auto_replied"
        assert len(sent_replies) == 3

        # Should-Fix #6: same sender asking again within cooldown must escalate to human instead of looping canned reply
        repeat_res = dm.process_incoming_dm(
            conn,
            dm.IncomingDM(platform="fb", external_msg_id="fb-faq-repeat-2", sender_id="FB2001", message_text="收據到底什麼時候寄？"),
            ch_cfg,
            faq_map,
            lambda _t, _c: {"category": "faq", "faq_id": "faq_donation_receipt", "confidence": 0.96},
            fake_reply,
            fake_tg,
            sender_salt=TEST_SALT,
        )
        assert repeat_res.category == "human"
        assert repeat_res.status == "escalated"
        assert repeat_res.auto_replied is False
        assert repeat_res.escalation_reason.startswith("repeat_sender_after_auto_reply:")
        assert len(sent_replies) == 3
        assert len(tg_notices) == 1

        # Human escalation cases across all 3 platforms (PII, data change, money/receipt)
        human_cases = [
            ("line", "line-hum-1", "U1002", "請幫我更正名錄，我們教會換電話了 0912-345-678"),
            ("fb", "fb-hum-1", "FB2002", "我剛匯款 5000元，請問可以補發收據嗎？"),
            ("ig", "ig-hum-1", "IG3002", "我的帳號被鎖了，Email 是 user＠example.org"),
        ]
        for plat, mid, uid, text in human_cases:
            res = dm.process_incoming_dm(
                conn,
                dm.IncomingDM(platform=plat, external_msg_id=mid, sender_id=uid, message_text=text),
                ch_cfg,
                faq_map,
                lambda _t, _c: (_ for _ in ()).throw(AssertionError("guard should bypass classifier")),
                fake_reply,
                fake_tg,
                sender_salt=TEST_SALT,
            )
            assert res.category == "human"
            assert res.status == "escalated"
            assert res.auto_replied is False
            assert res.escalation_reason.startswith("guard:")

        assert len(sent_replies) == 3
        assert len(tg_notices) == 4
        for notice in tg_notices:
            assert "sender_label" not in notice
            assert "sender_id" not in notice
            assert "0912-345-678" not in notice["message_text"]
            assert "user@example.org" not in notice["message_text"]
            assert "user＠example.org" not in notice["message_text"]
            assert notice["channels"] == ["telegram", "discord"]
        line_notice = next(n for n in tg_notices if n["platform"] == "line")
        ig_notice = next(n for n in tg_notices if n["platform"] == "ig")
        assert line_notice["pii_redacted"] is True and "[電話已遮罩]" in line_notice["message_text"]
        assert ig_notice["pii_redacted"] is True and "[Email已遮罩]" in ig_notice["message_text"]
        # Local DB keeps original text on host
        db_line_row = conn.execute("SELECT message_text FROM dm_messages WHERE id = ?", (line_notice["dm_message_id"],)).fetchone()
        assert "0912-345-678" in db_line_row["message_text"]

        # Human reply recording & DB read-back
        target_id = line_notice["dm_message_id"]
        dm.record_human_reply(conn, target_id, "admin_staff", "您好，已收到更正需求並協助更新。")
        row = conn.execute("SELECT * FROM dm_messages WHERE id = ?", (target_id,)).fetchone()
        assert row["status"] == "human_replied"
        assert row["handler_name"] == "admin_staff"
        assert row["auto_replied"] == 0
        assert "已收到更正需求" in row["reply_text"]

        # Should-Fix #5: model free-text reason (3000 chars + PII) must be truncated & redacted before notice
        long_reason = ("需要人工確認聯絡手機 0912-345-678 與 user@example.org。" * 100)
        long_res = dm.process_incoming_dm(
            conn,
            dm.IncomingDM(platform="fb", external_msg_id="fb-longreason-1", sender_id="FB2099", message_text="請問你們可以合作辦活動嗎？"),
            ch_cfg,
            faq_map,
            lambda _t, _c: {"category": "human", "confidence": 0.9, "reason": long_reason},
            fake_reply,
            fake_tg,
            sender_salt=TEST_SALT,
        )
        assert long_res.status == "escalated"
        long_notice = tg_notices[-1]
        assert len(long_notice["escalation_reason"]) <= 130
        assert "0912-345-678" not in long_notice["escalation_reason"]
        assert "user@example.org" not in long_notice["escalation_reason"]

        # Edge cases: low confidence, unknown faq_id, classifier crash, reply failure, spam
        low_conf = dm.process_incoming_dm(
            conn,
            dm.IncomingDM(platform="fb", external_msg_id="fb-low-1", sender_id="FB2003", message_text="請問你們週六有開嗎？"),
            ch_cfg,
            faq_map,
            lambda _t, _c: {"category": "faq", "faq_id": "faq_directory_lookup", "confidence": 0.40, "suggested_reply": "週六休館"},
            fake_reply,
            fake_tg,
            sender_salt=TEST_SALT,
        )
        assert low_conf.status == "escalated" and "low_confidence_faq" in low_conf.escalation_reason

        bad_fid = dm.process_incoming_dm(
            conn,
            dm.IncomingDM(platform="ig", external_msg_id="ig-badfid-1", sender_id="IG3003", message_text="請問有合作提案窗口嗎？"),
            ch_cfg,
            faq_map,
            lambda _t, _c: {"category": "faq", "faq_id": "nonexistent_faq", "confidence": 0.99},
            fake_reply,
            fake_tg,
            sender_salt=TEST_SALT,
        )
        assert bad_fid.status == "escalated" and "unknown_or_disabled_faq_id" in bad_fid.escalation_reason

        crash_res = dm.process_incoming_dm(
            conn,
            dm.IncomingDM(platform="fb", external_msg_id="fb-err-1", sender_id="FB2004", message_text="請問怎麼報名聚會？"),
            ch_cfg,
            faq_map,
            lambda _t, _c: (_ for _ in ()).throw(TimeoutError("model timeout")),
            fake_reply,
            fake_tg,
            sender_salt=TEST_SALT,
        )
        assert crash_res.status == "escalated" and "classifier_error:TimeoutError" in crash_res.escalation_reason

        fail_reply_res = dm.process_incoming_dm(
            conn,
            dm.IncomingDM(platform="fb", external_msg_id="fb-sendfail-1", sender_id="FB2005", message_text="請問手機認證收不到簡訊？"),
            ch_cfg,
            faq_map,
            lambda _t, _c: {"category": "faq", "faq_id": "faq_member_phone_verify", "confidence": 0.95},
            lambda _p, _u, _txt: (_ for _ in ()).throw(RuntimeError("graph 500")),
            fake_tg,
            sender_salt=TEST_SALT,
        )
        assert fail_reply_res.status == "escalated" and "auto_reply_delivery_error" in fail_reply_res.escalation_reason

        tg_before_spam = len(tg_notices)
        spam_res = dm.process_incoming_dm(
            conn,
            dm.IncomingDM(platform="ig", external_msg_id="ig-spam-1", sender_id="IG9999", message_text="加賴領飆股保證獲利"),
            ch_cfg,
            faq_map,
            lambda _t, _c: {"category": "spam", "confidence": 0.98},
            fake_reply,
            fake_tg,
            sender_salt=TEST_SALT,
        )
        assert spam_res.category == "spam"
        assert spam_res.status == "ignored_spam"
        assert spam_res.auto_replied is False
        assert len(tg_notices) == tg_before_spam

        # Disabled platform must raise PermissionError
        ch_no_line = dm.load_channels_config(ROOT / "config/dm_channels.example.json")
        ch_no_line["platforms"]["line"]["enabled"] = False
        blocked = False
        try:
            dm.process_incoming_dm(
                conn,
                dm.IncomingDM(platform="line", external_msg_id="line-off-1", sender_id="U9", message_text="hi"),
                ch_no_line,
                faq_map,
                lambda _t, _c: {"category": "human", "confidence": 0.9},
                fake_reply,
                fake_tg,
                sender_salt=TEST_SALT,
            )
        except PermissionError:
            blocked = True
        assert blocked, "Disabled platform was not rejected"
        conn.close()


def test_crash_recovery_failed_retry_and_db_isolation():
    ch_cfg = dm.load_channels_config(ROOT / "config/dm_channels.example.json")
    _, faq_map = dm.load_faq_config(ROOT / "config/dm_faq.example.json")

    with tempfile.TemporaryDirectory() as tmp:
        db_path = pathlib.Path(tmp) / "social.sqlite"
        conn = dm.open_dm_db(db_path, ROOT / "db/dm_schema.sql")

        sent_replies = []
        tg_notices = []

        def fake_reply(platform: str, sender_id: str, text: str) -> None:
            sent_replies.append((platform, sender_id, text))

        def fake_tg(payload: dict) -> None:
            tg_notices.append(payload)

        # Must-Fix #2a: worker dies mid-classification (SystemExit) -> status stays 'received' -> redelivery recovers!
        killed = False
        try:
            dm.process_incoming_dm(
                conn,
                dm.IncomingDM(platform="fb", external_msg_id="fb-crash-mid-1", sender_id="FB7001", message_text="請問教會名錄怎麼查？"),
                ch_cfg,
                faq_map,
                lambda _t, _c: (_ for _ in ()).throw(SystemExit(1)),
                fake_reply,
                fake_tg,
                sender_salt=TEST_SALT,
            )
        except SystemExit:
            killed = True
        assert killed
        stuck_row = conn.execute(
            "SELECT status FROM dm_messages WHERE platform='fb' AND external_msg_id='fb-crash-mid-1'"
        ).fetchone()
        assert stuck_row["status"] == "received"
        assert len(sent_replies) == 0

        # Platform redelivery resumes processing and completes auto_replied
        recovered = dm.process_incoming_dm(
            conn,
            dm.IncomingDM(platform="fb", external_msg_id="fb-crash-mid-1", sender_id="FB7001", message_text="請問教會名錄怎麼查？"),
            ch_cfg,
            faq_map,
            lambda _t, _c: {"category": "faq", "faq_id": "faq_directory_lookup", "confidence": 0.93},
            fake_reply,
            fake_tg,
            sender_salt=TEST_SALT,
        )
        assert recovered.duplicate is False
        assert recovered.status == "auto_replied"
        assert len(sent_replies) == 1

        # Subsequent 3rd delivery is now a real duplicate (no double reply)
        third = dm.process_incoming_dm(
            conn,
            dm.IncomingDM(platform="fb", external_msg_id="fb-crash-mid-1", sender_id="FB7001", message_text="請問教會名錄怎麼查？"),
            ch_cfg,
            faq_map,
            lambda _t, _c: (_ for _ in ()).throw(AssertionError("must not classify after completion")),
            fake_reply,
            fake_tg,
            sender_salt=TEST_SALT,
        )
        assert third.duplicate is True
        assert third.status == "auto_replied"
        assert len(sent_replies) == 1

        # Must-Fix #2b: TG/Discord push fails -> status='failed' -> redelivery retries ONLY escalation!
        failed_res = dm.process_incoming_dm(
            conn,
            dm.IncomingDM(platform="ig", external_msg_id="ig-tgfail-1", sender_id="IG7002", message_text="請問可以安排專訪嗎？"),
            ch_cfg,
            faq_map,
            lambda _t, _c: {"category": "human", "confidence": 0.9, "reason": "media_inquiry"},
            fake_reply,
            lambda _p: (_ for _ in ()).throw(ConnectionError("tg down")),
            sender_salt=TEST_SALT,
        )
        assert failed_res.status == "failed"
        assert len(tg_notices) == 0

        retry_res = dm.process_incoming_dm(
            conn,
            dm.IncomingDM(platform="ig", external_msg_id="ig-tgfail-1", sender_id="IG7002", message_text="請問可以安排專訪嗎？"),
            ch_cfg,
            faq_map,
            lambda _t, _c: (_ for _ in ()).throw(AssertionError("failed escalation retry must skip classifier")),
            fake_reply,
            fake_tg,
            sender_salt=TEST_SALT,
        )
        assert retry_res.duplicate is False
        assert retry_res.status == "escalated"
        assert len(tg_notices) == 1

        # Must-Fix #2c: background sweep retry_pending_dms recovers both due 'failed' and stale 'received' rows
        t_sweep_base = datetime.datetime.now(dm.TW_TZ)
        dm.process_incoming_dm(
            conn,
            dm.IncomingDM(platform="fb", external_msg_id="fb-sweep-fail", sender_id="FB7003", message_text="請問合作方案？"),
            ch_cfg,
            faq_map,
            lambda _t, _c: {"category": "human", "confidence": 0.9, "reason": "partner"},
            fake_reply,
            lambda _p: (_ for _ in ()).throw(TimeoutError("tg timeout")),
            sender_salt=TEST_SALT,
            now=t_sweep_base,
        )
        old_ts = (t_sweep_base - datetime.timedelta(minutes=15)).isoformat(timespec="seconds")
        fresh_ts = (t_sweep_base + datetime.timedelta(seconds=90)).isoformat(timespec="seconds")
        conn.execute(
            """
            INSERT INTO dm_messages (
                platform, channel_key, external_msg_id, sender_id_hash,
                message_text, category, status, received_at, updated_at
            ) VALUES ('fb', 'main', 'fb-sweep-stale', 'h_stale', '請問活動地點？', 'human', 'received', ?, ?)
            """,
            (old_ts, old_ts),
        )
        conn.execute(
            """
            INSERT INTO dm_messages (
                platform, channel_key, external_msg_id, sender_id_hash,
                message_text, category, status, received_at, updated_at
            ) VALUES ('fb', 'main', 'fb-sweep-fresh', 'h_fresh', '剛進來的訊息', 'human', 'received', ?, ?)
            """,
            (fresh_ts, fresh_ts),
        )
        # Before backoff expires (t + 10s), fb-sweep-fail is skipped; only stale received is swept
        swept_early = dm.retry_pending_dms(
            conn,
            ch_cfg,
            fake_tg,
            stale_received_seconds=300,
            now=t_sweep_base + datetime.timedelta(seconds=10),
        )
        assert {r.external_msg_id: r.status for r in swept_early} == {"fb-sweep-stale": "escalated"}
        # After backoff expires (t + 120s), fb-sweep-fail is retried & escalated; fresh row stays received
        swept_due = dm.retry_pending_dms(
            conn,
            ch_cfg,
            fake_tg,
            stale_received_seconds=300,
            now=t_sweep_base + datetime.timedelta(seconds=120),
        )
        assert {r.external_msg_id: r.status for r in swept_due} == {"fb-sweep-fail": "escalated"}
        fresh_row = conn.execute("SELECT status FROM dm_messages WHERE external_msg_id='fb-sweep-fresh'").fetchone()
        assert fresh_row["status"] == "received"

        # Round-2 Must-Fix #1: platform redelivery while classifier is still running MUST NOT double-reply!
        replies_before_m1 = len(sent_replies)
        tg_before_m1 = len(tg_notices)
        nested_results = []

        def slow_classifier_with_redelivery(_txt, _cat):
            nested = dm.process_incoming_dm(
                conn,
                dm.IncomingDM(platform="fb", external_msg_id="fb-inflight-1", sender_id="FB8001", message_text="請問教會名錄怎麼查？"),
                ch_cfg,
                faq_map,
                lambda _t2, _c2: {"category": "faq", "faq_id": "faq_directory_lookup", "confidence": 0.99},
                fake_reply,
                fake_tg,
                sender_salt=TEST_SALT,
            )
            nested_results.append(nested)
            return {"category": "faq", "faq_id": "faq_directory_lookup", "confidence": 0.95}

        outer_res = dm.process_incoming_dm(
            conn,
            dm.IncomingDM(platform="fb", external_msg_id="fb-inflight-1", sender_id="FB8001", message_text="請問教會名錄怎麼查？"),
            ch_cfg,
            faq_map,
            slow_classifier_with_redelivery,
            fake_reply,
            fake_tg,
            sender_salt=TEST_SALT,
        )
        assert len(nested_results) == 1
        assert nested_results[0].duplicate is True and nested_results[0].status == "processing"
        assert outer_res.duplicate is False and outer_res.status == "auto_replied"
        assert len(sent_replies) == replies_before_m1 + 1, "Must reply exactly once on in-flight redelivery"
        assert len(tg_notices) == tg_before_m1, "Must send 0 escalations on in-flight redelivery"

        # Round-2 Must-Fix #2: reply delivered, then Phase B DB UPDATE to auto_replied fails -> redelivery MUST NOT send again; escalates to human!
        conn.execute(
            """
            CREATE TRIGGER trg_test_fail_update
            BEFORE UPDATE ON dm_messages
            WHEN NEW.external_msg_id = 'fb-dbfail-1' AND NEW.status = 'auto_replied'
            BEGIN
                SELECT RAISE(ABORT, 'simulated disk full');
            END;
            """
        )
        replies_before = len(sent_replies)
        tg_before = len(tg_notices)
        db_failed = False
        try:
            dm.process_incoming_dm(
                conn,
                dm.IncomingDM(platform="fb", external_msg_id="fb-dbfail-1", sender_id="FB7099", message_text="請問教會名錄怎麼查？"),
                ch_cfg,
                faq_map,
                lambda _t, _c: {"category": "faq", "faq_id": "faq_directory_lookup", "confidence": 0.95},
                fake_reply,
                fake_tg,
                sender_salt=TEST_SALT,
            )
        except sqlite3.IntegrityError:
            db_failed = True
        assert db_failed, "DB update error should propagate cleanly"
        assert conn.in_transaction is False, "Transaction must be rolled back on DB update error"
        assert len(sent_replies) == replies_before + 1, "Reply was delivered once"
        assert len(tg_notices) == tg_before, "Must NOT falsely escalate inside failed Phase B"
        row_after_fail = conn.execute(
            "SELECT status, reply_attempted_at, claimed_at FROM dm_messages WHERE external_msg_id='fb-dbfail-1'"
        ).fetchone()
        assert row_after_fail["status"] == "replying" and row_after_fail["reply_attempted_at"] != "" and row_after_fail["claimed_at"] == ""
        fail_audits = conn.execute(
            """
            SELECT COUNT(*) FROM dm_audit_logs a
            JOIN dm_messages m ON m.id = a.dm_message_id
            WHERE m.external_msg_id = 'fb-dbfail-1' AND a.action = 'auto_reply_fail'
            """
        ).fetchone()[0]
        assert fail_audits == 0, "Must NOT log auto_reply_fail when reply actually succeeded"

        # Redelivery after Phase B failure MUST see 'replying' and escalate for human verification (total replies STILL 1!)
        redeliver_after_dbfail = dm.process_incoming_dm(
            conn,
            dm.IncomingDM(platform="fb", external_msg_id="fb-dbfail-1", sender_id="FB7099", message_text="請問教會名錄怎麼查？"),
            ch_cfg,
            faq_map,
            lambda _t, _c: (_ for _ in ()).throw(AssertionError("replying recovery must NOT re-classify")),
            fake_reply,
            fake_tg,
            sender_salt=TEST_SALT,
        )
        assert redeliver_after_dbfail.status == "escalated"
        assert redeliver_after_dbfail.escalation_reason == "reply_attempt_uncertain_verify_delivery"
        assert len(sent_replies) == replies_before + 1, "Total replies after redelivery MUST stay 1"
        assert len(tg_notices) == tg_before + 1, "Total notices after redelivery MUST be 1"

        # Round-2 Should-Fix #1a: delayed platform received_at (10 min old) + sweep during classify -> NO race!
        t_race = datetime.datetime.now(dm.TW_TZ)
        old_platform_ts = (t_race - datetime.timedelta(minutes=10)).isoformat(timespec="seconds")
        replies_before_r1 = len(sent_replies)
        tg_before_r1 = len(tg_notices)
        sweep_during_cls = []

        def cls_with_concurrent_sweep(_txt, _cat):
            sweep_during_cls.extend(
                dm.retry_pending_dms(conn, ch_cfg, fake_tg, stale_received_seconds=300, now=t_race)
            )
            return {"category": "faq", "faq_id": "faq_directory_lookup", "confidence": 0.94}

        race_res = dm.process_incoming_dm(
            conn,
            dm.IncomingDM(
                platform="fb",
                external_msg_id="fb-delayed-race-1",
                sender_id="FB8101",
                message_text="請問教會名錄怎麼查？",
                received_at=old_platform_ts,
            ),
            ch_cfg,
            faq_map,
            cls_with_concurrent_sweep,
            fake_reply,
            fake_tg,
            sender_salt=TEST_SALT,
            now=t_race,
        )
        assert sweep_during_cls == [], f"Sweep must not steal active worker row: {sweep_during_cls}"
        assert race_res.status == "auto_replied"
        assert len(sent_replies) == replies_before_r1 + 1
        assert len(tg_notices) == tg_before_r1

        # Round-2 Should-Fix #1b: if lease truly expires & sweep takes over, waking worker MUST NOT send reply!
        replies_before_r2 = len(sent_replies)
        tg_before_r2 = len(tg_notices)

        def cls_where_lease_expires(_txt, _cat):
            dm.retry_pending_dms(
                conn,
                ch_cfg,
                fake_tg,
                stale_received_seconds=300,
                now=t_race + datetime.timedelta(seconds=400),
            )
            return {"category": "faq", "faq_id": "faq_directory_lookup", "confidence": 0.96}

        stolen_res = dm.process_incoming_dm(
            conn,
            dm.IncomingDM(platform="fb", external_msg_id="fb-lease-stolen-1", sender_id="FB8102", message_text="請問教會名錄怎麼查？"),
            ch_cfg,
            faq_map,
            cls_where_lease_expires,
            fake_reply,
            fake_tg,
            sender_salt=TEST_SALT,
            now=t_race,
        )
        assert stolen_res.duplicate is True and stolen_res.status == "escalated"
        assert len(sent_replies) == replies_before_r2, "Worker that lost lease MUST NOT send reply"
        stolen_notices = [n for n in tg_notices[tg_before_r2:] if n["external_msg_id"] == "fb-lease-stolen-1"]
        assert len(stolen_notices) == 1, f"Sweep must escalate fb-lease-stolen-1 exactly once: {stolen_notices}"

        # Round-2 Should-Fix #2: failed backoff + dead-letter cap + 50 failed rows MUST NOT starve stuck received row
        t_cap = datetime.datetime.now(dm.TW_TZ)
        dead_alerts = []
        broken_tg = lambda _p: (_ for _ in ()).throw(ConnectionError("tg outage"))
        dm.process_incoming_dm(
            conn,
            dm.IncomingDM(platform="ig", external_msg_id="ig-dead-cap-1", sender_id="IG8201", message_text="請問合作方案？"),
            ch_cfg,
            faq_map,
            lambda _t, _c: {"category": "human", "confidence": 0.9, "reason": "partner"},
            fake_reply,
            broken_tg,
            sender_salt=TEST_SALT,
            max_retry_attempts=5,
            dead_letter_alert_fn=dead_alerts.append,
            now=t_cap,
        )
        for step in range(1, 21):
            dm.retry_pending_dms(
                conn,
                ch_cfg,
                broken_tg,
                max_retry_attempts=5,
                dead_letter_alert_fn=dead_alerts.append,
                now=t_cap + datetime.timedelta(hours=step),
            )
        dead_row = conn.execute(
            "SELECT id, status, retry_attempts FROM dm_messages WHERE external_msg_id='ig-dead-cap-1'"
        ).fetchone()
        assert dead_row["status"] == "dead" and dead_row["retry_attempts"] == 5
        assert len(dead_alerts) == 1 and dead_alerts[0]["alert_type"] == "dm_escalation_dead_letter"
        audit_cnt_dead = conn.execute(
            "SELECT COUNT(*) FROM dm_audit_logs WHERE dm_message_id = ?", (dead_row["id"],)
        ).fetchone()[0]
        # 1 receive + 1 classify + 5 fail + 4 retry_resume + 1 escalate_dead = 12 (NOT 43!)
        assert audit_cnt_dead <= 13, f"Unbounded audit growth on dead row: {audit_cnt_dead}"

        # Starvation test: 50 failed rows + 1 stale received row -> stuck received row MUST be processed in max_batch=50!
        t_starve = t_cap + datetime.timedelta(hours=30)
        due_ts = (t_starve - datetime.timedelta(minutes=10)).isoformat(timespec="seconds")
        for idx in range(50):
            conn.execute(
                """
                INSERT INTO dm_messages (
                    platform, channel_key, external_msg_id, sender_id_hash,
                    message_text, category, status, retry_attempts, next_retry_at, received_at, updated_at
                ) VALUES ('fb', 'main', ?, ?, '失敗測試', 'human', 'failed', 1, ?, ?, ?)
                """,
                (f"fb-starve-fail-{idx}", f"h_sf_{idx}", due_ts, due_ts, due_ts),
            )
        conn.execute(
            """
            INSERT INTO dm_messages (
                platform, channel_key, external_msg_id, sender_id_hash,
                message_text, category, status, received_at, updated_at
            ) VALUES ('fb', 'main', 'fb-starve-stuck-51', 'h_stuck51', '卡住的訊息', 'human', 'received', ?, ?)
            """,
            (due_ts, due_ts),
        )
        starve_swept = dm.retry_pending_dms(conn, ch_cfg, fake_tg, max_batch=50, now=t_starve)
        assert any(r.external_msg_id == "fb-starve-stuck-51" and r.status == "escalated" for r in starve_swept), (
            "50 failed rows must NOT starve stuck received row"
        )
        conn.close()


def test_round3_dead_letter_window_alerts_timezone_and_claim_token():
    ch_cfg = dm.load_channels_config(ROOT / "config/dm_channels.example.json")
    _, faq_map = dm.load_faq_config(ROOT / "config/dm_faq.example.json")

    class _ListHandler(logging.Handler):
        def __init__(self) -> None:
            super().__init__()
            self.records: list[logging.LogRecord] = []

        def emit(self, record: logging.LogRecord) -> None:
            self.records.append(record)

    # Low #2: naive datetime MUST raise ValueError; UTC aware converts to +08:00
    naive_dt = datetime.datetime(2026, 12, 16, 10, 0, 0)
    utc_dt = datetime.datetime(2026, 12, 16, 2, 0, 0, tzinfo=datetime.timezone.utc)
    assert dm.now_tw_iso(utc_dt) == "2026-12-16T10:00:00+08:00"
    naive_rejected = False
    try:
        dm.now_tw_iso(naive_dt)
    except ValueError:
        naive_rejected = True
    assert naive_rejected, "now_tw_iso must reject naive datetime"

    # Low #3: claim token is unique within the same second while preserving exact lexicographic lease comparison
    t0 = datetime.datetime(2026, 12, 16, 10, 0, 0, tzinfo=dm.TW_TZ)
    tok_a = dm._make_claim_token(t0)
    tok_b = dm._make_claim_token(t0)
    assert tok_a != tok_b, "Claim tokens within the same second must be unique"
    cutoff_same = dm.now_tw_iso(t0)
    cutoff_after = dm.now_tw_iso(t0 + datetime.timedelta(seconds=1))
    cutoff_before = dm.now_tw_iso(t0 - datetime.timedelta(seconds=1))
    assert (tok_a < cutoff_after) is True
    assert (tok_a < cutoff_same) is False
    assert (tok_a < cutoff_before) is False

    with tempfile.TemporaryDirectory() as tmp:
        db_path = pathlib.Path(tmp) / "social.sqlite"
        conn = dm.open_dm_db(db_path, ROOT / "db/dm_schema.sql")
        fake_reply = lambda _p, _u, _t: None
        fake_tg = lambda _p: None
        broken_tg = lambda _p: (_ for _ in ()).throw(ConnectionError("tg outage"))

        # Low #2 on process_incoming_dm and retry_pending_dms
        for call in (
            lambda: dm.process_incoming_dm(
                conn,
                dm.IncomingDM(platform="fb", external_msg_id="fb-naive-1", sender_id="FB9", message_text="hi"),
                ch_cfg,
                faq_map,
                lambda _t, _c: {"category": "human", "confidence": 0.9},
                fake_reply,
                fake_tg,
                sender_salt=TEST_SALT,
                now=naive_dt,
            ),
            lambda: dm.retry_pending_dms(conn, ch_cfg, fake_tg, now=naive_dt),
        ):
            raised = False
            try:
                call()
            except ValueError:
                raised = True
            assert raised, "Core entrypoints must reject naive now datetime"

        # Round-3 Should-Fix #1a: default retry policy (10 attempts, 60s -> 3600s cap) lasts > 4 hours on 5-min sweeps
        alerts_default = []
        dm.process_incoming_dm(
            conn,
            dm.IncomingDM(platform="fb", external_msg_id="fb-default-window-1", sender_id="FB9001", message_text="合作詢問"),
            ch_cfg,
            faq_map,
            lambda _t, _c: {"category": "human", "confidence": 0.9, "reason": "partner"},
            fake_reply,
            broken_tg,
            sender_salt=TEST_SALT,
            dead_letter_alert_fn=alerts_default.append,
            now=t0,
        )
        # 5-minute sweeps for 3 hours (t+5m .. t+180m): MUST still be 'failed', NOT dead at 25 min!
        for mins in range(5, 185, 5):
            dm.retry_pending_dms(
                conn,
                ch_cfg,
                broken_tg,
                dead_letter_alert_fn=alerts_default.append,
                now=t0 + datetime.timedelta(minutes=mins),
            )
        row_3h = conn.execute(
            "SELECT status, retry_attempts FROM dm_messages WHERE external_msg_id='fb-default-window-1'"
        ).fetchone()
        assert row_3h["status"] == "failed", f"Default policy went dead too early at 3h: {dict(row_3h)}"
        assert row_3h["retry_attempts"] < 10
        assert len(alerts_default) == 0

        # Continue 5-minute sweeps up to 6 hours -> reaches 10th failure and transitions to dead once
        for mins in range(185, 365, 5):
            dm.retry_pending_dms(
                conn,
                ch_cfg,
                broken_tg,
                dead_letter_alert_fn=alerts_default.append,
                now=t0 + datetime.timedelta(minutes=mins),
            )
        row_6h = conn.execute(
            "SELECT id, status, retry_attempts FROM dm_messages WHERE external_msg_id='fb-default-window-1'"
        ).fetchone()
        assert row_6h["status"] == "dead" and row_6h["retry_attempts"] == 10
        assert len(alerts_default) == 1
        ok_audits = conn.execute(
            "SELECT COUNT(*) FROM dm_audit_logs WHERE dm_message_id=? AND action='dead_letter_alert_ok'",
            (row_6h["id"],),
        ).fetchone()[0]
        assert ok_audits == 1

        # Round-3 Should-Fix #1b: missing dead_letter_alert_fn MUST emit CRITICAL log + dead_letter_alert_missing audit
        handler = _ListHandler()
        dm.logger.addHandler(handler)
        prev_level = dm.logger.level
        dm.logger.setLevel(logging.DEBUG)
        try:
            res_no_alert = dm.process_incoming_dm(
                conn,
                dm.IncomingDM(platform="fb", external_msg_id="fb-dead-noalert-1", sender_id="FB9002", message_text="請幫我查一下 0912-345-678"),
                ch_cfg,
                faq_map,
                lambda _t, _c: {"category": "human", "confidence": 0.9},
                fake_reply,
                broken_tg,
                sender_salt=TEST_SALT,
                max_retry_attempts=1,
                dead_letter_alert_fn=None,
                now=t0,
            )
            assert res_no_alert.status == "dead"
            crit_msgs = [r.getMessage() for r in handler.records if r.levelno == logging.CRITICAL]
            assert any("fb-dead-noalert-1" in m and "dead_letter_alert_fn" in m for m in crit_msgs), (
                f"Expected CRITICAL log when dead_letter_alert_fn is missing, got: {crit_msgs}"
            )
            assert all("0912-345-678" not in m for m in crit_msgs), "PII leaked into CRITICAL log"
            missing_audits = conn.execute(
                "SELECT COUNT(*) FROM dm_audit_logs WHERE dm_message_id=? AND action='dead_letter_alert_missing'",
                (res_no_alert.dm_message_id,),
            ).fetchone()[0]
            assert missing_audits == 1

            # Round-3 Should-Fix #1c: failing dead_letter_alert_fn MUST emit ERROR log + dead_letter_alert_fail audit (never swallow silently)
            handler.records.clear()

            def failing_alert(_payload: dict) -> None:
                raise RuntimeError("backup alert 503 phone 0912-345-678")

            res_fail_alert = dm.process_incoming_dm(
                conn,
                dm.IncomingDM(platform="ig", external_msg_id="ig-dead-failalert-1", sender_id="IG9003", message_text="合作詢問"),
                ch_cfg,
                faq_map,
                lambda _t, _c: {"category": "human", "confidence": 0.9, "reason": "partner"},
                fake_reply,
                broken_tg,
                sender_salt=TEST_SALT,
                max_retry_attempts=1,
                dead_letter_alert_fn=failing_alert,
                now=t0,
            )
            assert res_fail_alert.status == "dead"
            err_msgs = [r.getMessage() for r in handler.records if r.levelno == logging.ERROR]
            assert any("ig-dead-failalert-1" in m and "RuntimeError" in m for m in err_msgs), (
                f"Expected ERROR log when dead_letter_alert_fn fails, got: {err_msgs}"
            )
            assert all("0912-345-678" not in m for m in err_msgs), "PII leaked into ERROR log"
            fail_audit = conn.execute(
                "SELECT detail FROM dm_audit_logs WHERE dm_message_id=? AND action='dead_letter_alert_fail'",
                (res_fail_alert.dm_message_id,),
            ).fetchone()
            assert fail_audit is not None and "RuntimeError" in fail_audit["detail"]
            assert "0912-345-678" not in fail_audit["detail"]
        finally:
            dm.logger.removeHandler(handler)
            dm.logger.setLevel(prev_level)

        # Low #5b: trailing newline/whitespace in DM_SENDER_HASH_SALT yields identical hash between require_sender_hash_salt & process_incoming_dm
        old_env_salt = os.environ.get("DM_SENDER_HASH_SALT")
        try:
            os.environ["DM_SENDER_HASH_SALT"] = f"  {TEST_SALT}\n"
            req_salt = dm.require_sender_hash_salt()
            expected_hash = dm.hash_sender_id("fb", "U_ENV_TRIM_1", salt=req_salt)
            env_res = dm.process_incoming_dm(
                conn,
                dm.IncomingDM(platform="fb", external_msg_id="fb-env-trim-1", sender_id="U_ENV_TRIM_1", message_text="請問合作方案？"),
                ch_cfg,
                faq_map,
                lambda _t, _c: {"category": "human", "confidence": 0.9, "reason": "partner"},
                fake_reply,
                fake_tg,
                sender_salt=None,
                now=t0,
            )
            stored_hash = conn.execute(
                "SELECT sender_id_hash FROM dm_messages WHERE id=?", (env_res.dm_message_id,)
            ).fetchone()["sender_id_hash"]
            assert stored_hash == expected_hash, f"Salt whitespace mismatch: {stored_hash!r} != {expected_hash!r}"
        finally:
            if old_env_salt is None:
                os.environ.pop("DM_SENDER_HASH_SALT", None)
            else:
                os.environ["DM_SENDER_HASH_SALT"] = old_env_salt

        conn.close()


def test_round4_dead_letter_alert_fail_redacts_secrets():
    """Round-4 Should-Fix #1: dead_letter_alert_fail logs & audit MUST record only exception class name (no exc_info, no URL/token leak)."""
    ch_cfg = dm.load_channels_config(ROOT / "config/dm_channels.example.json")
    _, faq_map = dm.load_faq_config(ROOT / "config/dm_faq.example.json")
    t0 = datetime.datetime(2026, 12, 16, 22, 30, 0, tzinfo=dm.TW_TZ)

    class _CaptureHandler(logging.Handler):
        def __init__(self) -> None:
            super().__init__()
            self.records: list[logging.LogRecord] = []

        def emit(self, record: logging.LogRecord) -> None:
            self.records.append(record)

    fake_tg_secret = "FAKE_TG_TOKEN_SECRET_9x8y7z"
    fake_tg_url = f"https://api.telegram.org/bot1000200030:{fake_tg_secret}/sendMessage"
    fake_dc_secret = "FAKE_DISCORD_WEBHOOK_SECRET_AbCdEf"
    fake_dc_url = f"https://discord.com/api/webhooks/999888777/{fake_dc_secret}"

    cases = [
        (
            "tg-secret-leak-1",
            ConnectionError(f"HTTPSConnectionPool(host='api.telegram.org', port=443): Max retries exceeded with url: {fake_tg_url}"),
            [fake_tg_secret, fake_tg_url, "sendMessage", "api.telegram.org"],
        ),
        (
            "dc-secret-leak-1",
            ConnectionError(f"POST {fake_dc_url} failed with HTTP 502"),
            [fake_dc_secret, fake_dc_url, "/api/webhooks/", "discord.com"],
        ),
    ]

    formatter = logging.Formatter("%(levelname)s:%(name)s:%(message)s")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = pathlib.Path(tmp) / "social.sqlite"
        conn = dm.open_dm_db(db_path, ROOT / "db/dm_schema.sql")
        fake_reply = lambda _p, _u, _t: None
        broken_tg = lambda _p: (_ for _ in ()).throw(ConnectionError("primary escalation outage"))

        handler = _CaptureHandler()
        dm.logger.addHandler(handler)
        prev_level = dm.logger.level
        dm.logger.setLevel(logging.DEBUG)
        try:
            for ext_id, alert_exc, forbidden_tokens in cases:
                handler.records.clear()

                def _raise_alert(_payload: dict, exc: Exception = alert_exc) -> None:
                    raise exc

                res = dm.process_incoming_dm(
                    conn,
                    dm.IncomingDM(platform="fb", external_msg_id=ext_id, sender_id=f"U_{ext_id}", message_text="合作詢問"),
                    ch_cfg,
                    faq_map,
                    lambda _t, _c: {"category": "human", "confidence": 0.9, "reason": "partner"},
                    fake_reply,
                    broken_tg,
                    sender_salt=TEST_SALT,
                    max_retry_attempts=1,
                    dead_letter_alert_fn=_raise_alert,
                    now=t0,
                )
                assert res.status == "dead"

                err_records = [r for r in handler.records if r.levelno == logging.ERROR]
                assert len(err_records) == 1, f"Expected 1 ERROR log for {ext_id}, got {len(err_records)}"
                assert err_records[0].exc_info is None, "dead_letter_alert_fail ERROR log must NOT attach exc_info/traceback"

                formatted_logs = "\n".join(formatter.format(r) for r in handler.records)
                assert ext_id in formatted_logs and "ConnectionError" in formatted_logs

                audit_rows = conn.execute(
                    "SELECT action, detail FROM dm_audit_logs WHERE dm_message_id = ?",
                    (res.dm_message_id,),
                ).fetchall()
                fail_rows = [r for r in audit_rows if r["action"] == "dead_letter_alert_fail"]
                assert len(fail_rows) == 1
                assert fail_rows[0]["detail"] == "attempts=1 error=ConnectionError", (
                    f"Unexpected dead_letter_alert_fail detail: {fail_rows[0]['detail']!r}"
                )

                all_audit_text = "\n".join(str(r["detail"]) for r in audit_rows)
                msg_row = conn.execute(
                    "SELECT escalation_reason FROM dm_messages WHERE id = ?",
                    (res.dm_message_id,),
                ).fetchone()
                combined_surfaces = f"{formatted_logs}\n{all_audit_text}\n{msg_row['escalation_reason']}"
                for secret in forbidden_tokens:
                    assert secret not in combined_surfaces, (
                        f"Secret/URL fragment {secret!r} leaked into logs or audit for {ext_id}: {combined_surfaces!r}"
                    )
        finally:
            dm.logger.removeHandler(handler)
            dm.logger.setLevel(prev_level)
            conn.close()


def main():
    test_config_templates_and_open_source_hygiene()
    test_sender_hash_salt_required()
    test_pii_redaction_and_hard_guards_nfkc_keywords_money()
    test_webhook_signatures_including_non_ascii()
    test_schema_coexistence_and_immutability()
    test_end_to_end_three_platforms_and_safety_guards()
    test_crash_recovery_failed_retry_and_db_isolation()
    test_round3_dead_letter_window_alerts_timezone_and_claim_token()
    test_round4_dead_letter_alert_fail_redacts_secrets()
    print(
        "OK: DM AI support tests passed "
        "(templates, zero-internal-info, salted hash, NFKC/PII/money/keyword guards, "
        "non-ASCII signatures, append-only triggers incl. REPLACE, 3-platform E2E, "
        "repeat-sender cooldown, crash/failed recovery, DB rollback isolation)"
    )


if __name__ == "__main__":
    main()
