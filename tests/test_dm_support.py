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

    empty_rejected = False
    try:
        dm.hash_sender_id("fb", "U1001", salt="")
    except ValueError:
        empty_rejected = True
    assert empty_rejected, "Empty salt must raise ValueError"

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
    ]
    for sample, expected_reason, forbidden_out, expected_mask in bypass_pii_cases:
        reasons = dm.detect_force_human_reasons(sample)
        assert expected_reason in reasons, f"Guard missed {sample!r}: got {reasons}"
        red = dm.redact_pii_for_notice(sample)
        assert forbidden_out not in red, f"Redaction leaked {forbidden_out!r} in {red!r}"
        assert expected_mask in red, f"Expected mask {expected_mask!r} missing in {red!r}"

    # Should-Fix #1: spaced, Simplified Chinese, and synonym/combo keywords
    keyword_bypass_cases = [
        "我想改資料",
        "幫我把教會電話改成新的",
        "收據可以再寄一次嗎",
        "退 費",
        "我要退费",
        "我 要 改 抬頭",
    ]
    for sample in keyword_bypass_cases:
        reasons = dm.detect_force_human_reasons(sample)
        assert reasons, f"Keyword/combo guard missed {sample!r}"

    # Should-Fix #2: Chinese numeral money amounts
    for sample in ("我奉獻了五千元", "匯了 5 千", "捐了兩萬塊", "NT$ 1,200"):
        reasons = dm.detect_force_human_reasons(sample)
        assert "money_amount_mentioned" in reasons, f"Money guard missed {sample!r}: got {reasons}"

    # Negative controls: benign FAQ queries and idioms must NOT be falsely flagged or over-redacted
    benign_cases = [
        "請問 2026-12-16 奉獻收據預計什麼時候會寄發？共 3 本書。",
        "請問教會名錄怎麼查？",
        "點數中心兌換後大概何時出貨？",
        "請問手機認證收不到簡訊？",
        "千萬不要忘記本週聚會時間",
    ]
    for benign in benign_cases:
        assert dm.detect_force_human_reasons(benign) == [], f"False positive guard on {benign!r}"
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

        # Missing salt in process_incoming_dm must be rejected
        salt_err = False
        try:
            dm.process_incoming_dm(
                conn,
                dm.IncomingDM(platform="fb", external_msg_id="fb-nosalt", sender_id="FB0", message_text="hi"),
                ch_cfg,
                faq_map,
                lambda _t, _c: {"category": "human", "confidence": 0.9},
                fake_reply,
                fake_tg,
                sender_salt="",
            )
        except ValueError:
            salt_err = True
        assert salt_err, "process_incoming_dm must reject empty sender_salt"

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

        # Must-Fix #2c: background sweep retry_pending_dms recovers both 'failed' and stale 'received' rows
        dm.process_incoming_dm(
            conn,
            dm.IncomingDM(platform="fb", external_msg_id="fb-sweep-fail", sender_id="FB7003", message_text="請問合作方案？"),
            ch_cfg,
            faq_map,
            lambda _t, _c: {"category": "human", "confidence": 0.9, "reason": "partner"},
            fake_reply,
            lambda _p: (_ for _ in ()).throw(TimeoutError("tg timeout")),
            sender_salt=TEST_SALT,
        )
        old_ts = (datetime.datetime.now(dm.TW_TZ) - datetime.timedelta(minutes=15)).isoformat(timespec="seconds")
        fresh_ts = datetime.datetime.now(dm.TW_TZ).isoformat(timespec="seconds")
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
        swept = dm.retry_pending_dms(conn, ch_cfg, fake_tg, stale_received_seconds=300)
        swept_ids = {r.external_msg_id: r.status for r in swept}
        assert swept_ids == {"fb-sweep-fail": "escalated", "fb-sweep-stale": "escalated"}
        fresh_row = conn.execute("SELECT status FROM dm_messages WHERE external_msg_id='fb-sweep-fresh'").fetchone()
        assert fresh_row["status"] == "received"

        # Should-Fix #7: delivery succeeds, then DB UPDATE fails -> ROLLBACK cleanly, NO auto_reply_fail, NO false escalation
        conn.execute(
            """
            CREATE TRIGGER trg_test_fail_update
            BEFORE UPDATE ON dm_messages
            WHEN NEW.external_msg_id = 'fb-dbfail-1'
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
        assert len(tg_notices) == tg_before, "Must NOT falsely escalate after reply succeeded"
        fail_audits = conn.execute(
            """
            SELECT COUNT(*) FROM dm_audit_logs a
            JOIN dm_messages m ON m.id = a.dm_message_id
            WHERE m.external_msg_id = 'fb-dbfail-1' AND a.action = 'auto_reply_fail'
            """
        ).fetchone()[0]
        assert fail_audits == 0, "Must NOT log auto_reply_fail when reply actually succeeded"
        conn.close()


def main():
    test_config_templates_and_open_source_hygiene()
    test_sender_hash_salt_required()
    test_pii_redaction_and_hard_guards_nfkc_keywords_money()
    test_webhook_signatures_including_non_ascii()
    test_schema_coexistence_and_immutability()
    test_end_to_end_three_platforms_and_safety_guards()
    test_crash_recovery_failed_retry_and_db_isolation()
    print(
        "OK: DM AI support tests passed "
        "(templates, zero-internal-info, salted hash, NFKC/PII/money/keyword guards, "
        "non-ASCII signatures, append-only triggers incl. REPLACE, 3-platform E2E, "
        "repeat-sender cooldown, crash/failed recovery, DB rollback isolation)"
    )


if __name__ == "__main__":
    main()
