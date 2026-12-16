#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Social Scheduler Phase 2: 私訊 AI 客服核心模組（LINE / FB / IG）。

設計原則：
1. 零第三方外部依賴（純 Python 3 標準庫），與 W1 共用本機 SQLite WAL。
2. 所有私訊與稽核僅存組織自管本機 SQLite，絕不外送第三方記錄服務。
3. 自動回覆嚴格受限於外部預審 FAQ 答案庫（dm_faq.json），禁止模型自由編造對外回覆。
4. 涉及個資、金額、改資料、重複提問、庫外問題、低信心度或模型異常／逾時，一律 fail-safe 強制轉真人。
5. 可回復冪等保護：以 (platform, external_msg_id) UNIQUE 防止重複回覆／重推；
   若前次於分類中途異常中斷（received）或通知推播失敗（failed），重送或補掃可接續復原，不丟失訊息。
"""
from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import json
import os
import pathlib
import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

TW_TZ = datetime.timezone(datetime.timedelta(hours=8))
VALID_PLATFORMS = ("line", "fb", "ig")
VALID_CATEGORIES = ("faq", "human", "spam")
TERMINAL_STATUSES = ("auto_replied", "escalated", "human_replied", "ignored_spam")
MIN_SENDER_HASH_SALT_LEN = 16
DEFAULT_REPEAT_COOLDOWN_HOURS = 24.0

# 常見簡體轉繁體對照（供紅線關鍵字與金額比對前正規化使用，零外部依賴）
_SIMP_TO_TRAD = str.maketrans({
    "费": "費", "据": "據", "单": "單", "号": "號", "帐": "帳", "账": "帳",
    "户": "戶", "资": "資", "录": "錄", "电": "電", "话": "話", "邮": "郵",
    "换": "換", "头": "頭", "补": "補", "发": "發", "开": "開", "遗": "遺",
    "汇": "匯", "转": "轉", "码": "碼", "复": "複", "终": "終", "额": "額",
    "兑": "兌", "货": "貨", "错": "錯", "损": "損", "专": "專", "联": "聯",
    "系": "繫", "锁": "鎖", "删": "刪", "会": "會", "机": "機", "构": "構",
    "个": "個", "证": "證", "块": "塊", "万": "萬", "两": "兩", "币": "幣",
    "湾": "灣", "请": "請", "帮": "幫", "给": "給", "记": "記", "进": "進",
    "认": "認", "验": "驗", "网": "網", "页": "頁", "线": "線", "门": "門",
    "问": "問", "题": "題", "经": "經", "历": "歷", "区": "區", "县": "縣",
    "乡": "鄉", "镇": "鎮", "楼": "樓", "街": "街", "钱": "錢", "款": "款",
})

# 安全紅線硬規則（套用於 NFKC 正規化後文字；命中任一條一律強制轉真人）
_RE_TW_NATIONAL_ID = re.compile(r"(?<![A-Za-z0-9])[A-Za-z][1289]\d{8}(?!\d)")
_RE_TW_MOBILE = re.compile(r"(?<!\d)(?:\+?886[-\s]?0?|0)9\d{2}[-\s]?\d{3}[-\s]?\d{3}(?!\d)")
_RE_TW_LANDLINE = re.compile(r"(?<!\d)(?:\+?886[-\s]?0?|\(?0)[2-8]\)?[-\s]?\d{3,4}[-\s]?\d{4}(?!\d)")
_RE_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_RE_LONG_ACCT_NUM = re.compile(r"(?<!\d)\d{10,16}(?!\d)")
_RE_TW_ADDRESS = re.compile(
    r"(?:[\u4e00-\u9fff]{2,3}[縣县市])?"
    r"(?:[\u4e00-\u9fff]{1,4}[區区鄉乡鎮镇市])?"
    r"[\u4e00-\u9fff]{1,10}(?:大道|[路街])"
    r"(?:\s*[一二三四五六七八九十\d]{1,2}\s*段)?"
    r"(?:\s*\d{1,4}\s*巷)?"
    r"(?:\s*\d{1,4}\s*弄)?"
    r"\s*\d{1,5}(?:之\d{1,3})?\s*[號号]"
    r"(?:\s*[之-]?\d{1,3}\s*[樓楼](?:之\d{1,3})?)?"
)
_RE_MONEY_AMOUNT = re.compile(
    r"(?:(?:NT\$?|NTD|\$|新台幣|台幣)\s*\d[\d,]*(?:\.\d+)?(?:\s*(?:元|塊|萬|千|美元|USD))?)"
    r"|(?:(?<!\d)\d[\d,]*(?:\.\d+)?\s*(?:元|塊|萬元|萬|千元|千|美元|USD))"
    r"|(?:[一二三四五六七八九十百兩壹貳參肆伍陸柒捌玖拾佰]"
    r"[一二三四五六七八九十百千萬兩零壹貳參肆伍陸柒捌玖拾佰仟]*\s*(?:元|塊|萬元|萬|千元|千))",
    re.I,
)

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

# 組合規則（套用於 NFKC＋簡轉繁＋去空白文字，防止同義語序或插字繞過）
_FORCE_HUMAN_COMBO_RULES: Tuple[Tuple[str, re.Pattern[str], re.Pattern[str]], ...] = (
    (
        "combo_modify_data",
        re.compile(r"(?:改|更正|修改|變更|更換|更新)"),
        re.compile(r"(?:資料|電話|手機|地址|抬頭|名錄|信箱|email|帳號|姓名)", re.I),
    ),
    (
        "combo_receipt_action",
        re.compile(r"收據"),
        re.compile(r"(?:補|再寄|重寄|重開|遺失|沒收到|改|更正|修改|變更|查我|我的)"),
    ),
    (
        "combo_payment_billing",
        re.compile(r"(?:匯款|轉帳|刷卡|扣款|定期定額)"),
        re.compile(r"(?:已|剛|完成|失敗|重複|取消|終止|退|後五碼|查)"),
    ),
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


def _normalize_text(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "")


def _simp_to_trad(text: str) -> str:
    return text.translate(_SIMP_TO_TRAD)


def _safe_compare_digest(a: Any, b: Any) -> bool:
    """常數時間比對字串（先轉 UTF-8 bytes，避免非 ASCII 字元觸發 TypeError）。"""
    if not isinstance(a, str) or not isinstance(b, str):
        return False
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def verify_meta_challenge(mode: str, token: str, challenge: str, expected_token: str) -> Optional[str]:
    """驗證 Meta (FB/IG) Webhook GET 訂閱挑戰。"""
    if not expected_token or mode != "subscribe" or not isinstance(token, str):
        return None
    if _safe_compare_digest(token, expected_token):
        return challenge
    return None


def verify_meta_signature(raw_body: bytes, header_sig: str, app_secret: str) -> bool:
    """驗證 Meta (FB/IG) X-Hub-Signature-256（sha256=<hex>）。"""
    if not app_secret or not isinstance(header_sig, str) or not header_sig.startswith("sha256="):
        return False
    provided = header_sig[7:].strip().lower()
    if len(provided) != 64:
        return False
    expected = hmac.new(app_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest().lower()
    return _safe_compare_digest(provided, expected)


def verify_line_signature(raw_body: bytes, header_sig: str, channel_secret: str) -> bool:
    """驗證 LINE Messaging API X-Line-Signature（base64 HMAC-SHA256）。"""
    if not channel_secret or not isinstance(header_sig, str) or not header_sig:
        return False
    digest = hmac.new(channel_secret.encode("utf-8"), raw_body, hashlib.sha256).digest()
    expected = base64.b64encode(digest).decode("ascii")
    return _safe_compare_digest(header_sig.strip(), expected)


def require_sender_hash_salt(
    env: Optional[Dict[str, str]] = None,
    min_len: int = MIN_SENDER_HASH_SALT_LEN,
) -> str:
    """啟動檢查：必須設定足夠長度的 DM_SENDER_HASH_SALT，未設定或過短時拒絕啟動。"""
    source = os.environ if env is None else env
    salt = str(source.get("DM_SENDER_HASH_SALT") or "").strip()
    if len(salt) < min_len:
        raise RuntimeError(
            f"DM_SENDER_HASH_SALT must be set and at least {min_len} characters before starting DM support"
        )
    return salt


def hash_sender_id(platform: str, sender_id: str, salt: str) -> str:
    """將平台發送者識別碼加鹽做單向 SHA-256 雜湊，避免日誌或報表外露原始平台 UID。"""
    if not isinstance(salt, str) or not salt.strip():
        raise ValueError("sender_salt must be non-empty (set DM_SENDER_HASH_SALT)")
    raw = f"{platform}:{salt}:{sender_id}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:32]


def redact_pii_for_notice(text: str) -> str:
    """轉真人外部通知（TG／Discord）去個資遮罩：先做 NFKC 正規化，再遮罩電話、Email、身分證、地址、帳號。

    完整原文僅留存於組織自管主機本機 SQLite（dm_messages.message_text）。
    """
    if not text:
        return ""
    s = _normalize_text(text)
    s = _RE_EMAIL.sub("[Email已遮罩]", s)
    s = _RE_TW_NATIONAL_ID.sub("[身分證已遮罩]", s)
    s = _RE_TW_MOBILE.sub("[電話已遮罩]", s)
    s = _RE_TW_LANDLINE.sub("[電話已遮罩]", s)
    s = _RE_TW_ADDRESS.sub("[地址已遮罩]", s)
    s = _RE_LONG_ACCT_NUM.sub("[帳號已遮罩]", s)
    return s


def _sanitize_model_text(text: Any, max_len: int = 100) -> str:
    """限制模型自由輸出長度並先過個資遮罩，避免未受控長文或個資進入通知與稽核。"""
    s = re.sub(r"[\r\n\t]+", " ", str(text or "")).strip()
    if not s:
        return ""
    s = redact_pii_for_notice(s)
    if len(s) > max_len:
        return s[:max_len] + "…"
    return s


def detect_force_human_reasons(text: str) -> List[str]:
    """安全紅線預檢：先做 NFKC 正規化，偵測個資、金額（含中文數字）、改資料或明確轉真人請求。"""
    s = _normalize_text(text).strip()
    if not s:
        return ["empty_message"]
    trad = _simp_to_trad(s)
    compact = re.sub(r"\s+", "", trad)

    reasons: List[str] = []
    if _RE_TW_NATIONAL_ID.search(s):
        reasons.append("pii_national_id")
    if _RE_TW_MOBILE.search(s):
        reasons.append("pii_mobile")
    if _RE_TW_LANDLINE.search(s):
        reasons.append("pii_landline")
    if _RE_EMAIL.search(s):
        reasons.append("pii_email")
    if _RE_TW_ADDRESS.search(trad):
        reasons.append("pii_address")
    if _RE_LONG_ACCT_NUM.search(s):
        reasons.append("pii_account_number")
    if _RE_MONEY_AMOUNT.search(trad):
        reasons.append("money_amount_mentioned")

    kw_hit = False
    for kw in _FORCE_HUMAN_KEYWORDS:
        if kw in compact:
            reasons.append(f"sensitive_keyword:{kw}")
            kw_hit = True
            break
    if not kw_hit:
        for rule_code, pat_a, pat_b in _FORCE_HUMAN_COMBO_RULES:
            if pat_a.search(compact) and pat_b.search(compact):
                reasons.append(f"sensitive_rule:{rule_code}")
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
    cooldown = float(data.get("repeat_auto_reply_cooldown_hours", DEFAULT_REPEAT_COOLDOWN_HOURS))
    if cooldown < 0.0:
        raise ValueError("repeat_auto_reply_cooldown_hours must be >= 0")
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


def _tx_audit(conn: sqlite3.Connection, dm_id: int, actor: str, action: str, detail: str, ts: str) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        _audit(conn, dm_id, actor, action, detail, ts)
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _parse_iso(ts_str: str) -> Optional[datetime.datetime]:
    if not ts_str:
        return None
    try:
        dt = datetime.datetime.fromisoformat(ts_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TW_TZ)
        return dt
    except ValueError:
        return None


def _has_recent_auto_reply(
    conn: sqlite3.Connection,
    platform: str,
    sender_hash: str,
    current_dm_id: int,
    ref_iso: str,
    cooldown_hours: float,
) -> bool:
    """檢查同一發送者在冷卻視窗內是否已收過自動回覆，避免反覆收到同一則罐頭訊息。"""
    if cooldown_hours <= 0:
        return False
    ref_dt = _parse_iso(ref_iso) or datetime.datetime.now(TW_TZ)
    rows = conn.execute(
        """
        SELECT replied_at, received_at
          FROM dm_messages
         WHERE platform = ? AND sender_id_hash = ? AND auto_replied = 1 AND id != ?
         ORDER BY id DESC
         LIMIT 5
        """,
        (platform, sender_hash, current_dm_id),
    ).fetchall()
    window_sec = cooldown_hours * 3600.0
    for row in rows:
        prev_dt = _parse_iso(str(row["replied_at"] or row["received_at"] or ""))
        if prev_dt is None:
            continue
        delta = (ref_dt - prev_dt).total_seconds()
        if delta < window_sec:
            return True
    return False


def _strip_tg_err_suffix(reason: str) -> str:
    parts = [p for p in (reason or "").split(";") if p and not p.startswith("tg_escalate_error:")]
    return ";".join(parts) if parts else "escalate_retry"


def _deliver_human_escalation(
    conn: sqlite3.Connection,
    *,
    dm_id: int,
    platform: str,
    channel_key: str,
    external_msg_id: str,
    sender_hash: str,
    message_text: str,
    confidence: float,
    suggested_reply: str,
    escalation_reason: str,
    channels_cfg: Dict[str, Any],
    tg_escalator_fn: Callable[[Dict[str, Any]], None],
) -> Tuple[str, str]:
    """送出轉真人通知並更新 SQLite（送出與寫庫分離 try，寫庫失敗時先 ROLLBACK）。"""
    norm_msg = _normalize_text(message_text)
    norm_sug = _normalize_text(suggested_reply)
    redacted_msg = redact_pii_for_notice(message_text)
    redacted_suggested = _sanitize_model_text(suggested_reply, max_len=500)
    safe_reason = _sanitize_model_text(escalation_reason, max_len=200) or "escalated_to_human"

    tg_payload = {
        "dm_message_id": dm_id,
        "platform": platform,
        "channel_key": channel_key,
        "external_msg_id": external_msg_id,
        "sender_id_hash": sender_hash,
        "message_text": redacted_msg,
        "pii_redacted": (redacted_msg != norm_msg) or (redact_pii_for_notice(suggested_reply) != norm_sug),
        "escalation_reason": safe_reason,
        "suggested_reply": redacted_suggested,
        "target": channels_cfg.get("default_escalation_target", "support_desk"),
        "channels": list(channels_cfg.get("escalation_channels", ["telegram", "discord"])),
    }

    # Phase A: Deliver escalation notification
    escalate_delivered = False
    escalate_err_type = ""
    try:
        tg_escalator_fn(tg_payload)
        escalate_delivered = True
    except Exception as exc:
        escalate_err_type = type(exc).__name__

    # Phase B: Persist status in a separate transaction (ROLLBACK on DB failure)
    now_s = now_tw_iso()
    if escalate_delivered:
        status = "escalated"
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                """
                UPDATE dm_messages
                   SET category = 'human', faq_id = '', confidence = ?, auto_replied = 0,
                       suggested_reply = ?, escalation_reason = ?, status = 'escalated', updated_at = ?
                 WHERE id = ?
                """,
                (confidence, suggested_reply, safe_reason, now_s, dm_id),
            )
            _audit(conn, dm_id, "system", "escalate_tg_ok", f"reason={safe_reason}", now_s)
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        return status, safe_reason

    status = "failed"
    err_detail = f"tg_escalate_error:{escalate_err_type}"
    stored_reason = f"{safe_reason};{err_detail}" if safe_reason else err_detail
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            """
            UPDATE dm_messages
               SET category = 'human', faq_id = '', confidence = ?, auto_replied = 0,
                   suggested_reply = ?, escalation_reason = ?, status = 'failed', updated_at = ?
             WHERE id = ?
            """,
            (confidence, suggested_reply, stored_reason, now_s, dm_id),
        )
        _audit(conn, dm_id, "system", "escalate_tg_fail", err_detail, now_s)
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return status, stored_reason


def process_incoming_dm(
    conn: sqlite3.Connection,
    dm: IncomingDM,
    channels_cfg: Dict[str, Any],
    faq_by_id: Dict[str, Dict[str, Any]],
    classifier_fn: Callable[[str, List[Dict[str, Any]]], Dict[str, Any]],
    reply_sender_fn: Callable[[str, str, str], None],
    tg_escalator_fn: Callable[[Dict[str, Any]], None],
    *,
    sender_salt: Optional[str] = None,
) -> DMProcessResult:
    """處理單則私訊完整生命週期（驗啟用 → 可回復冪等寫入 → 硬規則預檢 → 分類路由 → 自動回／轉真人 → 稽核）。"""
    if dm.platform not in VALID_PLATFORMS:
        raise ValueError(f"Unsupported platform: {dm.platform!r}")
    if not dm.external_msg_id.strip():
        raise ValueError("external_msg_id must be non-empty")
    if not dm.sender_id.strip():
        raise ValueError("sender_id must be non-empty")

    plat_cfg = channels_cfg["platforms"][dm.platform]
    if not plat_cfg.get("enabled", False):
        raise PermissionError(f"Platform {dm.platform} is disabled in dm_channels config")

    resolved_salt = sender_salt if sender_salt is not None else os.environ.get("DM_SENDER_HASH_SALT", "")
    sender_hash = hash_sender_id(dm.platform, dm.sender_id, salt=resolved_salt)

    channel_key = dm.channel_key or plat_cfg.get("channel_key", "")
    ts = dm.received_at or now_tw_iso()
    min_conf = float(channels_cfg.get("min_confidence", 0.75))
    cooldown_hours = float(channels_cfg.get("repeat_auto_reply_cooldown_hours", DEFAULT_REPEAT_COOLDOWN_HOURS))

    # Step 1: Idempotent insert / recovery inside BEGIN IMMEDIATE transaction
    resume_mode = ""
    prior_row: Optional[sqlite3.Row] = None

    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = conn.execute(
            "SELECT * FROM dm_messages WHERE platform = ? AND external_msg_id = ?",
            (dm.platform, dm.external_msg_id),
        ).fetchone()
        if existing is not None:
            existing_status = str(existing["status"])
            if existing_status in TERMINAL_STATUSES:
                conn.execute("COMMIT")
                return DMProcessResult(
                    dm_message_id=int(existing["id"]),
                    duplicate=True,
                    platform=str(existing["platform"]),
                    external_msg_id=str(existing["external_msg_id"]),
                    category=str(existing["category"]),
                    status=existing_status,
                    auto_replied=bool(existing["auto_replied"]),
                    faq_id=str(existing["faq_id"]),
                    reply_text=str(existing["reply_text"]),
                    escalation_reason=str(existing["escalation_reason"]),
                    suggested_reply=str(existing["suggested_reply"]),
                )
            # Non-terminal (received / failed): resume unfinished step instead of dropping the message
            dm_id = int(existing["id"])
            resume_mode = existing_status
            prior_row = existing
            _audit(conn, dm_id, "system", "retry_resume", f"resume_from={existing_status}", now_tw_iso())
            conn.execute("COMMIT")
        else:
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
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise

    # Recovery fast-path for previously failed escalation push: retry ONLY escalation notification
    if resume_mode == "failed" and prior_row is not None:
        confidence = float(prior_row["confidence"])
        suggested_reply = str(prior_row["suggested_reply"])
        base_reason = _strip_tg_err_suffix(str(prior_row["escalation_reason"]))
        status, final_reason = _deliver_human_escalation(
            conn,
            dm_id=dm_id,
            platform=str(prior_row["platform"]),
            channel_key=str(prior_row["channel_key"]),
            external_msg_id=str(prior_row["external_msg_id"]),
            sender_hash=str(prior_row["sender_id_hash"]),
            message_text=str(prior_row["message_text"]),
            confidence=confidence,
            suggested_reply=suggested_reply,
            escalation_reason=base_reason,
            channels_cfg=channels_cfg,
            tg_escalator_fn=tg_escalator_fn,
        )
        return DMProcessResult(
            dm_message_id=dm_id,
            duplicate=False,
            platform=dm.platform,
            external_msg_id=dm.external_msg_id,
            category="human",
            status=status,
            auto_replied=False,
            faq_id="",
            reply_text="",
            escalation_reason=final_reason,
            suggested_reply=suggested_reply,
        )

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
        _tx_audit(conn, dm_id, "guard", "force_human_guard", escalation_reason, now_tw_iso())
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
                escalation_reason = f"invalid_category:{_sanitize_model_text(cand_cat, 40)}"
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
                    escalation_reason = f"unknown_or_disabled_faq_id:{_sanitize_model_text(cand_faq, 64)}"
                elif cand_conf < min_conf:
                    category = "human"
                    escalation_reason = f"low_confidence_faq:{cand_conf:.2f}<{min_conf:.2f}"
                else:
                    category = "faq"
                    faq_id = cand_faq
            else:
                category = "human"
                clean_reason = _sanitize_model_text(raw_cls.get("reason"), 100)
                escalation_reason = f"classifier_human:{clean_reason}" if clean_reason else "classifier_routed_human"
        except Exception as exc:
            category = "human"
            escalation_reason = f"classifier_error:{type(exc).__name__}"

        _tx_audit(
            conn,
            dm_id,
            "classifier",
            "classify",
            f"category={category} faq_id={faq_id} conf={confidence:.2f} reason={escalation_reason}",
            now_tw_iso(),
        )

    # Anti-loop guard: if the same sender already received an auto-reply within cooldown, escalate to human
    if category == "faq" and _has_recent_auto_reply(conn, dm.platform, sender_hash, dm_id, ts, cooldown_hours):
        category = "human"
        escalation_reason = f"repeat_sender_after_auto_reply:{faq_id}"
        faq_id = ""
        _tx_audit(conn, dm_id, "guard", "force_human_guard", escalation_reason, now_tw_iso())

    # Step 4: Execute route (strictly from FAQ store for auto-reply; escalate to TG for human; ignore spam)
    status = "received"
    auto_replied = 0
    reply_text = ""
    replied_at = ""

    if category == "spam":
        status = "ignored_spam"
        now_s = now_tw_iso()
        conn.execute("BEGIN IMMEDIATE")
        try:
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
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    elif category == "faq":
        # Strictly pull pre-approved text from FAQ store (never model-generated reply)
        canned_answer = faq_by_id[faq_id]["answer"]

        # Phase A: Deliver auto-reply (isolated from DB transaction so DB errors never falsely escalate)
        reply_delivered = False
        try:
            reply_sender_fn(dm.platform, dm.sender_id, canned_answer)
            reply_delivered = True
        except Exception as exc:
            # Fail-safe: auto-reply delivery failed -> escalate to human so user is not dropped
            now_s = now_tw_iso()
            category = "human"
            escalation_reason = f"auto_reply_delivery_error:{type(exc).__name__}"
            _tx_audit(conn, dm_id, "system", "auto_reply_fail", escalation_reason, now_s)

        # Phase B: Persist auto_replied state (ROLLBACK on DB error; do NOT trigger auto_reply_fail)
        if reply_delivered:
            now_s = now_tw_iso()
            status = "auto_replied"
            auto_replied = 1
            reply_text = canned_answer
            replied_at = now_s
            conn.execute("BEGIN IMMEDIATE")
            try:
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
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    if category == "human":
        status, escalation_reason = _deliver_human_escalation(
            conn,
            dm_id=dm_id,
            platform=dm.platform,
            channel_key=channel_key,
            external_msg_id=dm.external_msg_id,
            sender_hash=sender_hash,
            message_text=dm.message_text,
            confidence=confidence,
            suggested_reply=suggested_reply,
            escalation_reason=escalation_reason,
            channels_cfg=channels_cfg,
            tg_escalator_fn=tg_escalator_fn,
        )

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


def retry_pending_dms(
    conn: sqlite3.Connection,
    channels_cfg: Dict[str, Any],
    tg_escalator_fn: Callable[[Dict[str, Any]], None],
    *,
    stale_received_seconds: int = 300,
    max_batch: int = 50,
    now: Optional[datetime.datetime] = None,
) -> List[DMProcessResult]:
    """補掃排程：重試通知失敗（failed）以及逾時卡在 received 的私訊，一律安全轉真人通知。"""
    ref_dt = now or datetime.datetime.now(TW_TZ)
    rows = conn.execute(
        """
        SELECT * FROM dm_messages
         WHERE status IN ('failed', 'received')
         ORDER BY id ASC
         LIMIT ?
        """,
        (max_batch,),
    ).fetchall()

    results: List[DMProcessResult] = []
    for row in rows:
        dm_id = int(row["id"])
        row_status = str(row["status"])
        if row_status == "received":
            upd_dt = _parse_iso(str(row["updated_at"] or row["received_at"] or ""))
            if upd_dt is not None and (ref_dt - upd_dt).total_seconds() < stale_received_seconds:
                continue
            base_reason = "stale_received_sweep_fail_safe"
        else:
            base_reason = _strip_tg_err_suffix(str(row["escalation_reason"]))

        _tx_audit(conn, dm_id, "system", "retry_resume", f"sweep_from={row_status}", now_tw_iso())
        status, final_reason = _deliver_human_escalation(
            conn,
            dm_id=dm_id,
            platform=str(row["platform"]),
            channel_key=str(row["channel_key"]),
            external_msg_id=str(row["external_msg_id"]),
            sender_hash=str(row["sender_id_hash"]),
            message_text=str(row["message_text"]),
            confidence=float(row["confidence"]),
            suggested_reply=str(row["suggested_reply"]),
            escalation_reason=base_reason,
            channels_cfg=channels_cfg,
            tg_escalator_fn=tg_escalator_fn,
        )
        results.append(
            DMProcessResult(
                dm_message_id=dm_id,
                duplicate=False,
                platform=str(row["platform"]),
                external_msg_id=str(row["external_msg_id"]),
                category="human",
                status=status,
                auto_replied=False,
                faq_id="",
                reply_text="",
                escalation_reason=final_reason,
                suggested_reply=str(row["suggested_reply"]),
            )
        )
    return results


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
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
