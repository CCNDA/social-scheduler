#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Automated test suite for Social Scheduler DM AI Customer Support module.

Covers:
1. Open-source config templates (config/dm_channels.example.json, config/dm_faq.example.json)
2. Webhook signature verification (Meta X-Hub-Signature-256 + challenge, LINE X-Line-Signature)
3. SQLite WAL schema coexistence with W1 db/schema.sql + append-only dm_audit_logs triggers
4. End-to-end routing across LINE / FB / IG:
   - 1 FAQ auto-reply + 1 human escalation per platform (6 end-to-end scenarios)
   - Strict pre-approved FAQ store enforcement (ignores model hallucinated reply_text)
   - Hard safety guards (PII, money amount, data modification, out-of-scope, low confidence,
     unknown/disabled faq_id, classifier crash/timeout, reply delivery failure)
   - Idempotency on duplicate webhook redelivery (no duplicate reply or TG escalation)
   - Spam isolation (no auto-reply, no TG escalation)
   - Disabled platform rejection (e.g., LINE disabled in phase 1)
   - Human reply recording & read-back verification
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import pathlib
import sqlite3
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import dm_support as dm


def _make_meta_sig(raw: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()


def _make_line_sig(raw: bytes, secret: str) -> str:
    return base64.b64encode(hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).digest()).decode("ascii")


def test_config_templates():
    ch = dm.load_channels_config(ROOT / "config/dm_channels.example.json")
    assert ch["schema_version"] == 1
    assert set(ch["platforms"].keys()) == {"fb", "ig", "line"}
    # Phase 1 default: FB + IG enabled, LINE disabled
    assert ch["platforms"]["fb"]["enabled"] is True
    assert ch["platforms"]["ig"]["enabled"] is True
    assert ch["platforms"]["line"]["enabled"] is False
    assert ch["escalation_channels"] == ["telegram", "discord"]

    faq_cfg, faq_map = dm.load_faq_config(ROOT / "config/dm_faq.example.json")
    assert faq_cfg["schema_version"] == 1
    assert set(faq_cfg["categories"]) == {
        "directory",
        "donation_receipt",
        "member_account",
        "points_redemption",
    }
    assert len(faq_map) >= 4


def test_pii_redaction_for_escalation_notices():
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

    # Negative control: normal text and dates must NOT be over-redacted
    benign = "請問 2026-12-16 奉獻收據預計什麼時候會寄發？共 3 本書。"
    assert dm.redact_pii_for_notice(benign) == benign
    assert "pii_landline" in dm.detect_force_human_reasons("教會電話改為 02-2345-6789")


def test_webhook_signatures():
    body = b'{"object":"page","entry":[{"id":"123"}]}'
    assert dm.verify_meta_signature(body, _make_meta_sig(body, "meta-sec"), "meta-sec") is True
    assert dm.verify_meta_signature(body, _make_meta_sig(body, "wrong"), "meta-sec") is False
    assert dm.verify_meta_signature(body, "sha1=deadbeef", "meta-sec") is False
    assert dm.verify_meta_signature(body, _make_meta_sig(body, ""), "") is False

    assert dm.verify_meta_challenge("subscribe", "tok123", "chal999", "tok123") == "chal999"
    assert dm.verify_meta_challenge("subscribe", "bad", "chal999", "tok123") is None
    assert dm.verify_meta_challenge("unsubscribe", "tok123", "chal999", "tok123") is None
    assert dm.verify_meta_challenge("subscribe", "", "chal999", "") is None

    line_body = b'{"events":[{"type":"message"}]}'
    assert dm.verify_line_signature(line_body, _make_line_sig(line_body, "line-sec"), "line-sec") is True
    assert dm.verify_line_signature(line_body, _make_line_sig(line_body, "wrong"), "line-sec") is False
    assert dm.verify_line_signature(line_body, "", "line-sec") is False
    assert dm.verify_line_signature(line_body, _make_line_sig(line_body, ""), "") is False


def test_schema_coexistence_and_immutability():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = pathlib.Path(tmp) / "social.sqlite"
        conn = dm.open_dm_db(db_path, ROOT / "db/schema.sql")
        conn.executescript((ROOT / "db/dm_schema.sql").read_text(encoding="utf-8"))

        # Insert one message and one audit row, then verify UPDATE/DELETE triggers abort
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
        conn.execute(
            "INSERT INTO dm_audit_logs (dm_message_id, actor, action, detail, created_at) VALUES (?, 'system', 'receive', 'ok', ?)",
            (msg_id, now),
        )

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
        conn.close()


def test_end_to_end_three_platforms_and_safety_guards():
    ch_cfg = dm.load_channels_config(ROOT / "config/dm_channels.example.json")
    # Enable LINE explicitly in-memory to exercise 3-platform capability (default template keeps LINE false for phase 1)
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

        # 1) LINE, FB, IG: each 1 FAQ auto-reply + 1 human escalation
        faq_cases = [
            ("line", "line-faq-1", "U1001", "請問教會名錄怎麼查？", "faq_directory_lookup"),
            ("fb", "fb-faq-1", "FB2001", "請問奉獻收據什麼時候寄發？", "faq_donation_receipt"),
            ("ig", "ig-faq-1", "IG3001", "點數中心兌換後大概何時出貨？", "faq_points_shipping"),
        ]
        for plat, mid, uid, text, expected_fid in faq_cases:
            # Classifier tries to inject a hallucinated reply_text; engine MUST ignore it and use FAQ store text
            # Also verify classifier receives ONLY message_text + catalog (never sender_id or sender_label)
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

        # Duplicate redelivery must NOT re-send reply
        dup = dm.process_incoming_dm(
            conn,
            dm.IncomingDM(platform="line", external_msg_id="line-faq-1", sender_id="U1001", message_text="請問教會名錄怎麼查？"),
            ch_cfg,
            faq_map,
            lambda _t, _c: (_ for _ in ()).throw(AssertionError("classifier must not run on duplicate")),
            fake_reply,
            fake_tg,
        )
        assert dup.duplicate is True
        assert dup.status == "auto_replied"
        assert len(sent_replies) == 3

        # Human escalation cases across all 3 platforms (PII, data change, money/receipt)
        human_cases = [
            ("line", "line-hum-1", "U1002", "請幫我更正名錄，我們教會換電話了 0912-345-678"),
            ("fb", "fb-hum-1", "FB2002", "我剛匯款 5000元，請問可以補發收據嗎？"),
            ("ig", "ig-hum-1", "IG3002", "我的帳號被鎖了，Email 是 user@example.org"),
        ]
        for plat, mid, uid, text in human_cases:
            # Even if classifier were never called (guard blocks first), must escalate to TG
            res = dm.process_incoming_dm(
                conn,
                dm.IncomingDM(platform=plat, external_msg_id=mid, sender_id=uid, message_text=text),
                ch_cfg,
                faq_map,
                lambda _t, _c: (_ for _ in ()).throw(AssertionError("guard should bypass classifier")),
                fake_reply,
                fake_tg,
            )
            assert res.category == "human"
            assert res.status == "escalated"
            assert res.auto_replied is False
            assert res.escalation_reason.startswith("guard:")

        assert len(sent_replies) == 3  # no auto-reply sent for human cases
        assert len(tg_notices) == 3
        assert {n["platform"] for n in tg_notices} == {"line", "fb", "ig"}
        # Verify escalation notices redact PII (phone/email) and omit raw sender_label/sender_id,
        # while local SQLite dm_messages retains original text on association host
        for notice in tg_notices:
            assert "sender_label" not in notice
            assert "sender_id" not in notice
            assert "0912-345-678" not in notice["message_text"]
            assert "user@example.org" not in notice["message_text"]
            assert notice["channels"] == ["telegram", "discord"]
        line_notice = next(n for n in tg_notices if n["platform"] == "line")
        ig_notice = next(n for n in tg_notices if n["platform"] == "ig")
        assert line_notice["pii_redacted"] is True and "[電話已遮罩]" in line_notice["message_text"]
        assert ig_notice["pii_redacted"] is True and "[Email已遮罩]" in ig_notice["message_text"]
        # Local DB keeps original text on host
        db_line_row = conn.execute("SELECT message_text FROM dm_messages WHERE id = ?", (line_notice["dm_message_id"],)).fetchone()
        assert "0912-345-678" in db_line_row["message_text"]

        # Human reply recording & DB read-back
        target_id = tg_notices[0]["dm_message_id"]
        dm.record_human_reply(conn, target_id, "admin_staff", "您好，已收到更正需求並協助更新。")
        row = conn.execute("SELECT * FROM dm_messages WHERE id = ?", (target_id,)).fetchone()
        assert row["status"] == "human_replied"
        assert row["handler_name"] == "admin_staff"
        assert row["auto_replied"] == 0
        assert "已收到更正需求" in row["reply_text"]

        # Edge cases: low confidence, unknown faq_id, classifier crash, reply failure, spam
        low_conf = dm.process_incoming_dm(
            conn,
            dm.IncomingDM(platform="fb", external_msg_id="fb-low-1", sender_id="FB2003", message_text="請問你們週六有開嗎？"),
            ch_cfg,
            faq_map,
            lambda _t, _c: {"category": "faq", "faq_id": "faq_directory_lookup", "confidence": 0.40, "suggested_reply": "週六休館"},
            fake_reply,
            fake_tg,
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
        )
        assert crash_res.status == "escalated" and "classifier_error:TimeoutError" in crash_res.escalation_reason

        # Auto-reply delivery failure must escalate to human
        fail_reply_res = dm.process_incoming_dm(
            conn,
            dm.IncomingDM(platform="fb", external_msg_id="fb-sendfail-1", sender_id="FB2005", message_text="請問手機認證收不到簡訊？"),
            ch_cfg,
            faq_map,
            lambda _t, _c: {"category": "faq", "faq_id": "faq_member_phone_verify", "confidence": 0.95},
            lambda _p, _u, _txt: (_ for _ in ()).throw(RuntimeError("graph 500")),
            fake_tg,
        )
        assert fail_reply_res.status == "escalated" and "auto_reply_delivery_error" in fail_reply_res.escalation_reason

        # Spam must be recorded without auto-reply or TG escalation
        tg_before_spam = len(tg_notices)
        spam_res = dm.process_incoming_dm(
            conn,
            dm.IncomingDM(platform="ig", external_msg_id="ig-spam-1", sender_id="IG9999", message_text="加賴領飆股保證獲利"),
            ch_cfg,
            faq_map,
            lambda _t, _c: {"category": "spam", "confidence": 0.98},
            fake_reply,
            fake_tg,
        )
        assert spam_res.category == "spam"
        assert spam_res.status == "ignored_spam"
        assert spam_res.auto_replied is False
        assert len(tg_notices) == tg_before_spam

        # Disabled platform (e.g., LINE disabled in phase 1) must raise PermissionError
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
            )
        except PermissionError:
            blocked = True
        assert blocked, "Disabled platform was not rejected"

        # Read-back verification of total recorded rows & audit trail
        total_msgs = conn.execute("SELECT COUNT(*) FROM dm_messages").fetchone()[0]
        total_audits = conn.execute("SELECT COUNT(*) FROM dm_audit_logs").fetchone()[0]
        assert total_msgs == 11
        assert total_audits >= 22
        conn.close()


def main():
    test_config_templates()
    test_pii_redaction_for_escalation_notices()
    test_webhook_signatures()
    test_schema_coexistence_and_immutability()
    test_end_to_end_three_platforms_and_safety_guards()
    print("OK: DM AI support tests passed (templates, PII redaction, signatures, triggers, 3-platform E2E & safety guards)")


if __name__ == "__main__":
    main()
