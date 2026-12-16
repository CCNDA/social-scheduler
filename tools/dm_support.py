#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Social Scheduler Phase 2: 私訊 AI 客服核心模組（LINE / FB / IG）。

設計原則：
1. 零第三方外部依賴（純 Python 3 標準庫），與 W1 共用本機 SQLite WAL。
2. 所有私訊與稽核僅存組織自管本機 SQLite，絕不外送第三方記錄服務。
3. 自動回覆嚴格受限於外部預審 FAQ 答案庫（dm_faq.json），禁止模型自由編造對外回覆。
4. 涉及個資、金額、改資料、庫外問題、低信心度或模型異常／逾時，一律 fail-safe 強制轉真人。
5. 冪等保護：以 (platform, external_msg_id) UNIQUE 防止 Webhook 重送導致重複回覆或重複推播。
"""
from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import json
import pathlib
import re
import sqlite3
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

TW_TZ = datetime.timezone(datetime.timedelta(hours=8))
VALID_PLATFORMS = ("line", "fb", "ig")
VALID_CATEGORIES = ("faq", "human", "spam")

# 安全紅線硬規則：命中任一條一律強制轉真人（禁止自動回覆）
_RE_TW_NATIONAL_ID = re.compile(r"(?<![A-Za-z0-9])[A-Za-z][1289]\d{8}(?!\d)")
_RE_TW_MOBILE = re.compile(r"(?<!\d)09\d{2}[-\s]?\d{3}[-\s]?\d{3}(?!\d)")
_RE_TW_LANDLINE = re.compile(r"(?<!\d)\(?0[2-8]\)?[-\s]?\d{3,4}[-\s]?\d{4}(?!\d)")
_RE_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_RE_LONG_ACCT_NUM = re.compile(r"(?<!\d)\d{10,16}(?!\d)")
_RE_TW_ADDRESS = re.compile(r"[縣市][^，。\s]{1,6}[區鄉鎮市][^，。\s]{1,12}[路街道巷弄]\d+號")
_RE_MONEY_AMOUNT = re.compile(r"(?:NT\$?|NTD|\$|新台幣|台幣)?\s*\d[\d,]*(?:\.\d+)?\s*(?:元|塊|萬元|美元|USD)", re.I)

_FORCE_HUMAN_KEYWORDS = (
    # 修改資料／名錄／帳號
    "幫我改", "我要改", "修改名錄", "更正名錄", "更正資料", "修改資料",
    "更改抬頭", "改抬頭", "變更抬頭", "修改電話", "修改地址", "更改手機",
    "帳號被鎖", "解鎖帳號", "無法登入", "刪除帳號", "幫我查我的",
    # 奉獻金額／匯款／補發收據／退費
    "補發收據", "補寄收據", "重開收據", "收據遺失", "查我的收據",
    "已匯款", "剛匯款", "已轉帳", "後五碼", "帳號後五碼", "扣款失敗",
    "重複扣款", "退費", "退款", "取消定期定額", "終止定期定額",
    # 點數單號個人查詢
    "我的單號", "兌換單號", "還沒收到貨", "寄錯了", "破損",
    # 明確要求真人
    "轉真人", "找真人", "真人客服", "專人聯繫", "請同工回電",
)


@dataclass
class IncomingDM:
    platform: str
    external_msg_id: str
    sender_id: str
    message_text: str
    channel_key: str = ""
    sender_label: str = ""
    received_at: str = ""


@dataclass
class DMProcessResult:
    dm_message_id: int
    duplicate: bool
    platform: str
    external_msg_id: str
    category: str
    status: str
    auto_replied: bool
    faq_id: str
    reply_text: str
    escalation_reason: str
    suggested_reply: str


def now_tw_iso() -> str:
    return datetime.datetime.now(TW_TZ).isoformat(timespec="seconds")


def verify_meta_challenge(mode: str, token: str, challenge: str, expected_token: str) -> Optional[str]:
    """驗證 Meta (FB/IG) Webhook GET 訂閱挑戰。"""
    if not expected_token or mode != "subscribe":
        return None
    if hmac.compare_digest(token or "", expected_token):
        return challenge
    return None


def verify_meta_signature(raw_body: bytes, header_sig: str, app_secret: str) -> bool:
    """驗證 Meta (FB/IG) X-Hub-Signature-256（sha256=<hex>）。"""
    if not app_secret or not header_sig or not header_sig.startswith("sha256="):
        return False
    provided = header_sig[7:].strip().lower()
    if len(provided) != 64:
        return False
    expected = hmac.new(app_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest().lower()
    return hmac.compare_digest(provided, expected)


def verify_line_signature(raw_body: bytes, header_sig: str, channel_secret: str) -> bool:
    """驗證 LINE Messaging API X-Line-Signature（base64 HMAC-SHA256）。"""
    if not channel_secret or not header_sig:
        return False
    digest = hmac.new(channel_secret.encode("utf-8"), raw_body, hashlib.sha256).digest()
    expected = base64.b64encode(digest).decode("ascii")
    return hmac.compare_digest(header_sig.strip(), expected)


def hash_sender_id(platform: str, sender_id: str, salt: str = "") -> str:
    """將平台發送者識別碼做單向 SHA-256 雜湊，避免日誌或報表外露原始平台 UID。"""
    raw = f"{platform}:{salt}:{sender_id}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:32]


def redact_pii_for_notice(text: str) -> str:
    """轉真人外部通知（TG／Discord）去個資遮罩：絕不外送電話、Email、身分證、地址、帳號全文。

    完整原文僅留存於協會自管主機本機 SQLite（dm_messages.message_text）。
    """
    if not text:
        return ""
    s = text
    s = _RE_EMAIL.sub("[Email已遮罩]", s)
    s = _RE_TW_NATIONAL_ID.sub("[身分證已遮罩]", s)
    s = _RE_TW_MOBILE.sub("[電話已遮罩]", s)
    s = _RE_TW_LANDLINE.sub("[電話已遮罩]", s)
    s = _RE_TW_ADDRESS.sub("[地址已遮罩]", s)
    s = _RE_LONG_ACCT_NUM.sub("[帳號已遮罩]", s)
    return s


def detect_force_human_reasons(text: str) -> List[str]:
    """安全紅線預檢：偵測個資、金額、改資料或明確轉真人請求。"""
    s = (text or "").strip()
    if not s:
        return ["empty_message"]
    reasons: List[str] = []
    if _RE_TW_NATIONAL_ID.search(s):
        reasons.append("pii_national_id")
    if _RE_TW_MOBILE.search(s):
        reasons.append("pii_mobile")
    if _RE_TW_LANDLINE.search(s):
        reasons.append("pii_landline")
    if _RE_EMAIL.search(s):
        reasons.append("pii_email")
    if _RE_TW_ADDRESS.search(s):
        reasons.append("pii_address")
    if _RE_LONG_ACCT_NUM.search(s):
        reasons.append("pii_account_number")
    if _RE_MONEY_AMOUNT.search(s):
        reasons.append("money_amount_mentioned")
    for kw in _FORCE_HUMAN_KEYWORDS:
        if kw in s:
            reasons.append(f"sensitive_keyword:{kw}")
            break
    return reasons


def load_channels_config(path: pathlib.Path) -> Dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema_version") != 1:
        raise ValueError("dm_channels config must set schema_version=1")
    platforms = data.get("platforms")
    if not isinstance(platforms, dict):
        raise ValueError("dm_channels config missing platforms object")
    for p in VALID_PLATFORMS:
        if p not in platforms or not isinstance(platforms[p].get("enabled"), bool):
            raise ValueError(f"dm_channels config missing boolean enabled for platform {p}")
    min_conf = float(data.get("min_confidence", 0.75))
    if not (0.0 <= min_conf <= 1.0):
        raise ValueError("min_confidence must be in [0.0, 1.0]")
    return data


def load_faq_config(path: pathlib.Path) -> Tuple[Dict[str, Any], Dict[str, Dict[str, Any]]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema_version") != 1:
        raise ValueError("dm_faq config must set schema_version=1")
    entries = data.get("entries")
    if not isinstance(entries, list) or not entries:
        raise ValueError("dm_faq config must provide non-empty entries list")
    by_id: Dict[str, Dict[str, Any]] = {}
    for item in entries:
        fid = (item.get("id") or "").strip()
        ans = (item.get("answer") or "").strip()
        if not fid or not ans:
            raise ValueError("every FAQ entry requires non-empty id and answer")
        if fid in by_id:
            raise ValueError(f"duplicate FAQ entry id: {fid}")
        if not isinstance(item.get("enabled"), bool):
            raise ValueError(f"FAQ entry {fid} missing boolean enabled")
        by_id[fid] = item
    return data, by_id


def open_dm_db(db_path: pathlib.Path, schema_path: Optional[pathlib.Path] = None) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.execute("PRAGMA foreign_keys = ON;")
    if schema_path is not None:
        conn.executescript(schema_path.read_text(encoding="utf-8"))
    return conn


def _audit(conn: sqlite3.Connection, dm_id: int, actor: str, action: str, detail: str, ts: str) -> None:
    conn.execute(
        "INSERT INTO dm_audit_logs (dm_message_id, actor, action, detail, created_at) VALUES (?, ?, ?, ?, ?)",
        (dm_id, actor, action, detail[:500], ts),
    )


def process_incoming_dm(
    conn: sqlite3.Connection,
    dm: IncomingDM,
    channels_cfg: Dict[str, Any],
    faq_by_id: Dict[str, Dict[str, Any]],
    classifier_fn: Callable[[str, List[Dict[str, Any]]], Dict[str, Any]],
    reply_sender_fn: Callable[[str, str, str], None],
    tg_escalator_fn: Callable[[Dict[str, Any]], None],
    *,
    sender_salt: str = "",
) -> DMProcessResult:
    """處理單則私訊完整生命週期（驗啟用 → 冪等寫入 → 硬規則預檢 → 分類路由 → 自動回／轉真人 → 稽核）。"""
    if dm.platform not in VALID_PLATFORMS:
        raise ValueError(f"Unsupported platform: {dm.platform!r}")
    if not dm.external_msg_id.strip():
        raise ValueError("external_msg_id must be non-empty")
    if not dm.sender_id.strip():
        raise ValueError("sender_id must be non-empty")

    plat_cfg = channels_cfg["platforms"][dm.platform]
    if not plat_cfg.get("enabled", False):
        raise PermissionError(f"Platform {dm.platform} is disabled in dm_channels config")

    channel_key = dm.channel_key or plat_cfg.get("channel_key", "")
    ts = dm.received_at or now_tw_iso()
    sender_hash = hash_sender_id(dm.platform, dm.sender_id, salt=sender_salt)
    min_conf = float(channels_cfg.get("min_confidence", 0.75))

    # Step 1: Idempotent insert inside BEGIN IMMEDIATE transaction
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = conn.execute(
            "SELECT * FROM dm_messages WHERE platform = ? AND external_msg_id = ?",
            (dm.platform, dm.external_msg_id),
        ).fetchone()
        if existing is not None:
            conn.execute("COMMIT")
            return DMProcessResult(
                dm_message_id=int(existing["id"]),
                duplicate=True,
                platform=str(existing["platform"]),
                external_msg_id=str(existing["external_msg_id"]),
                category=str(existing["category"]),
                status=str(existing["status"]),
                auto_replied=bool(existing["auto_replied"]),
                faq_id=str(existing["faq_id"]),
                reply_text=str(existing["reply_text"]),
                escalation_reason=str(existing["escalation_reason"]),
                suggested_reply=str(existing["suggested_reply"]),
            )
        cur = conn.execute(
            """
            INSERT INTO dm_messages (
                platform, channel_key, external_msg_id, sender_id_hash, sender_label,
                message_text, category, faq_id, confidence, auto_replied,
                reply_text, suggested_reply, escalation_reason, handler_name,
                status, received_at, replied_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'human', '', 0.0, 0, '', '', '', '', 'received', ?, '', ?)
            """,
            (
                dm.platform,
                channel_key,
                dm.external_msg_id,
                sender_hash,
                dm.sender_label[:80],
                dm.message_text,
                ts,
                ts,
            ),
        )
        dm_id = int(cur.lastrowid)
        _audit(conn, dm_id, "system", "receive", f"platform={dm.platform} channel={channel_key}", ts)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    # Step 2: Hard safety guard (cannot be overridden by model)
    guard_reasons = detect_force_human_reasons(dm.message_text)
    category = "human"
    faq_id = ""
    confidence = 0.0
    suggested_reply = ""
    escalation_reason = ""

    if guard_reasons:
        category = "human"
        escalation_reason = "guard:" + ",".join(guard_reasons)
        conn.execute("BEGIN IMMEDIATE")
        _audit(conn, dm_id, "guard", "force_human_guard", escalation_reason, now_tw_iso())
        conn.execute("COMMIT")
    else:
        # Step 3: Classify with injected low-cost model (fail-safe to human on any error)
        enabled_catalog = [
            {"id": e["id"], "category": e.get("category", ""), "title": e.get("title", "")}
            for e in faq_by_id.values()
            if e.get("enabled")
        ]
        try:
            raw_cls = classifier_fn(dm.message_text, enabled_catalog)
            if not isinstance(raw_cls, dict):
                raise ValueError("classifier returned non-dict")
            cand_cat = str(raw_cls.get("category") or "").strip().lower()
            cand_faq = str(raw_cls.get("faq_id") or "").strip()
            cand_conf = float(raw_cls.get("confidence", 0.0))
            if not (0.0 <= cand_conf <= 1.0):
                raise ValueError(f"confidence out of bounds: {cand_conf}")
            suggested_reply = str(raw_cls.get("suggested_reply") or "").strip()[:1000]
            confidence = cand_conf

            if cand_cat not in VALID_CATEGORIES:
                category = "human"
                escalation_reason = f"invalid_category:{cand_cat}"
            elif cand_cat == "spam":
                if cand_conf >= min_conf:
                    category = "spam"
                else:
                    category = "human"
                    escalation_reason = f"low_confidence_spam:{cand_conf:.2f}"
            elif cand_cat == "faq":
                entry = faq_by_id.get(cand_faq)
                if entry is None or not entry.get("enabled"):
                    category = "human"
                    escalation_reason = f"unknown_or_disabled_faq_id:{cand_faq}"
                elif cand_conf < min_conf:
                    category = "human"
                    escalation_reason = f"low_confidence_faq:{cand_conf:.2f}<{min_conf:.2f}"
                else:
                    category = "faq"
                    faq_id = cand_faq
            else:
                category = "human"
                escalation_reason = str(raw_cls.get("reason") or "classifier_routed_human")
        except Exception as exc:
            category = "human"
            escalation_reason = f"classifier_error:{type(exc).__name__}"

        conn.execute("BEGIN IMMEDIATE")
        _audit(
            conn,
            dm_id,
            "classifier",
            "classify",
            f"category={category} faq_id={faq_id} conf={confidence:.2f} reason={escalation_reason}",
            now_tw_iso(),
        )
        conn.execute("COMMIT")

    # Step 4: Execute route (strictly from FAQ store for auto-reply; escalate to TG for human; ignore spam)
    status = "received"
    auto_replied = 0
    reply_text = ""
    replied_at = ""

    if category == "spam":
        status = "ignored_spam"
        conn.execute("BEGIN IMMEDIATE")
        now_s = now_tw_iso()
        conn.execute(
            """
            UPDATE dm_messages
               SET category = 'spam', confidence = ?, status = 'ignored_spam', updated_at = ?
             WHERE id = ?
            """,
            (confidence, now_s, dm_id),
        )
        _audit(conn, dm_id, "system", "ignore_spam", f"conf={confidence:.2f}", now_s)
        conn.execute("COMMIT")

    elif category == "faq":
        # Strictly pull pre-approved text from FAQ store (never model-generated reply)
        canned_answer = faq_by_id[faq_id]["answer"]
        try:
            reply_sender_fn(dm.platform, dm.sender_id, canned_answer)
            now_s = now_tw_iso()
            status = "auto_replied"
            auto_replied = 1
            reply_text = canned_answer
            replied_at = now_s
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                UPDATE dm_messages
                   SET category = 'faq', faq_id = ?, confidence = ?, auto_replied = 1,
                       reply_text = ?, status = 'auto_replied', replied_at = ?, updated_at = ?
                 WHERE id = ?
                """,
                (faq_id, confidence, reply_text, replied_at, now_s, dm_id),
            )
            _audit(conn, dm_id, "system", "auto_reply_ok", f"faq_id={faq_id}", now_s)
            conn.execute("COMMIT")
        except Exception as exc:
            # Fail-safe: auto-reply delivery failed -> escalate to human so user is not dropped
            now_s = now_tw_iso()
            category = "human"
            escalation_reason = f"auto_reply_delivery_error:{type(exc).__name__}"
            conn.execute("BEGIN IMMEDIATE")
            _audit(conn, dm_id, "system", "auto_reply_fail", escalation_reason, now_s)
            conn.execute("COMMIT")

    if category == "human":
        redacted_msg = redact_pii_for_notice(dm.message_text)
        redacted_suggested = redact_pii_for_notice(suggested_reply)
        tg_payload = {
            "dm_message_id": dm_id,
            "platform": dm.platform,
            "channel_key": channel_key,
            "external_msg_id": dm.external_msg_id,
            "sender_id_hash": sender_hash,
            "message_text": redacted_msg,
            "pii_redacted": (redacted_msg != dm.message_text) or (redacted_suggested != suggested_reply),
            "escalation_reason": escalation_reason,
            "suggested_reply": redacted_suggested,
            "target": channels_cfg.get("default_escalation_target", "support_desk"),
            "channels": list(channels_cfg.get("escalation_channels", ["telegram", "discord"])),
        }
        try:
            tg_escalator_fn(tg_payload)
            now_s = now_tw_iso()
            status = "escalated"
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                UPDATE dm_messages
                   SET category = 'human', faq_id = '', confidence = ?, auto_replied = 0,
                       suggested_reply = ?, escalation_reason = ?, status = 'escalated', updated_at = ?
                 WHERE id = ?
                """,
                (confidence, suggested_reply, escalation_reason, now_s, dm_id),
            )
            _audit(conn, dm_id, "system", "escalate_tg_ok", f"reason={escalation_reason}", now_s)
            conn.execute("COMMIT")
        except Exception as exc:
            now_s = now_tw_iso()
            status = "failed"
            err_detail = f"tg_escalate_error:{type(exc).__name__}"
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                UPDATE dm_messages
                   SET category = 'human', faq_id = '', confidence = ?, auto_replied = 0,
                       suggested_reply = ?, escalation_reason = ?, status = 'failed', updated_at = ?
                 WHERE id = ?
                """,
                (confidence, suggested_reply, escalation_reason + ";" + err_detail, now_s, dm_id),
            )
            _audit(conn, dm_id, "system", "escalate_tg_fail", err_detail, now_s)
            conn.execute("COMMIT")

    return DMProcessResult(
        dm_message_id=dm_id,
        duplicate=False,
        platform=dm.platform,
        external_msg_id=dm.external_msg_id,
        category=category,
        status=status,
        auto_replied=bool(auto_replied),
        faq_id=faq_id if auto_replied else "",
        reply_text=reply_text,
        escalation_reason=escalation_reason,
        suggested_reply=suggested_reply,
    )


def record_human_reply(
    conn: sqlite3.Connection,
    dm_message_id: int,
    handler_name: str,
    reply_text: str,
) -> None:
    """同工人工回覆後回寫紀錄與不可變稽核。"""
    if not handler_name.strip():
        raise ValueError("handler_name must be non-empty")
    if not reply_text.strip():
        raise ValueError("reply_text must be non-empty")
    now_s = now_tw_iso()
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT id, status FROM dm_messages WHERE id = ?", (dm_message_id,)).fetchone()
        if row is None:
            raise KeyError(f"dm_message_id not found: {dm_message_id}")
        conn.execute(
            """
            UPDATE dm_messages
               SET handler_name = ?, reply_text = ?, status = 'human_replied',
                   replied_at = ?, updated_at = ?
             WHERE id = ?
            """,
            (handler_name.strip(), reply_text.strip(), now_s, now_s, dm_message_id),
        )
        _audit(conn, dm_message_id, handler_name.strip(), "human_reply", f"len={len(reply_text.strip())}", now_s)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
