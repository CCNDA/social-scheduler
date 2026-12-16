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
import logging
import os
import pathlib
import re
import sqlite3
import unicodedata
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("social_scheduler.dm_support")

TW_TZ = datetime.timezone(datetime.timedelta(hours=8))
VALID_PLATFORMS = ("line", "fb", "ig")
VALID_CATEGORIES = ("faq", "human", "spam")
TERMINAL_STATUSES = ("auto_replied", "escalated", "human_replied", "ignored_spam", "dead")
MIN_SENDER_HASH_SALT_LEN = 16
DEFAULT_REPEAT_COOLDOWN_HOURS = 24.0
DEFAULT_LEASE_SECONDS = 300
DEFAULT_MAX_RETRY_ATTEMPTS = 10
DEFAULT_RETRY_BASE_SECONDS = 60
DEFAULT_RETRY_MAX_SECONDS = 3600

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
_D_ANY = r"[0-9零〇一二三四五六七八九壹貳參肆伍陸柒捌玖贰叁陆]"
_RE_TW_NATIONAL_ID = re.compile(r"(?<![A-Za-z0-9])[A-Za-z][\s.-]?[1289](?:[\s.-]?\d){8}(?!\d)")
_RE_TW_MOBILE = re.compile(r"(?<!\d)(?:\+?886[\s.-]?0?|0)9(?:[\s.-]?\d){8}(?!\d)")
_RE_MIXED_MOBILE = re.compile(
    r"(?<!\d)(?:\+?886[\s.-]?[0零〇]?|[0零〇])[9九玖](?:[\s.-]?" + _D_ANY + r"){8}(?!\d)"
)
_RE_CN_MOBILE = re.compile(r"[零〇]九(?:[\s.-]?" + _D_ANY + r"){8}")
_RE_CN_LANDLINE = re.compile(r"[零〇][二三四五六七八](?:[\s.-]?" + _D_ANY + r"){7,8}")
_RE_TW_LANDLINE = re.compile(r"(?<!\d)(?:\+?886[\s.-]?0?|\(?0)[2-8]\)?[\s.-]?(?:\d[\s.-]?){6,7}\d(?!\d)")
_RE_MIXED_LANDLINE = re.compile(
    r"(?<!\d)(?:\+?886[\s.-]?[0零〇]?|\(?[0零〇])[2-8二三四五六七八]\)?[\s.-]?(?:" + _D_ANY + r"[\s.-]?){6,7}" + _D_ANY + r"(?!\d)"
)
_RE_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_EMAIL_LOCAL = r"(?:(?:[A-Za-z0-9._%+-]\s+){1,30}[A-Za-z0-9._%+-]|[A-Za-z0-9._%+-]+)"
_RE_EMAIL_OBFUSCATED = re.compile(
    r"(?<![A-Za-z0-9._%+-])" + _EMAIL_LOCAL +
    r"(?:"
    r"\s*(?:[\[\(\{]\s*at\s*[\]\)\}]|@)\s*[A-Za-z0-9-]+"
    r"(?:\s*(?:\.|[\[\(\{]\s*dot\s*[\]\)\}]|\bdot\b)\s*[A-Za-z0-9-]+)*"
    r"\s*(?:\.|[\[\(\{]\s*dot\s*[\]\)\}]|\bdot\b)\s*[A-Za-z]{2,}"
    r"|"
    r"\s+at\s+[A-Za-z0-9-]+"
    r"(?:\s*(?:\.|[\[\(\{]\s*dot\s*[\]\)\}]|\s+dot\s+)\s*[A-Za-z0-9-]+)*"
    r"\s*(?:\.|[\[\(\{]\s*dot\s*[\]\)\}]|\s+dot\s+)\s*[A-Za-z]{2,}"
    r")(?![A-Za-z0-9])",
    re.I,
)
_RE_LONG_ACCT_NUM = re.compile(r"(?<!\d)\d{10,16}(?!\d)")
_RE_SEG_ACCT_CANDIDATE = re.compile(r"(?<!\d)\d{2,8}(?:[-\s.]\d{2,8}){1,4}(?!\d)")
_RE_DATE_PREFIX = re.compile(r"^(?:19|20)\d{2}[-.]\d{1,2}[-.]\d{1,2}(?:\s|$)")
_RE_ISBN_PREFIX = re.compile(r"\bISBN(?:-(?:10|13))?[\s:：-]*$", re.I)
_ADDR_NUM = r"(?:\d{1,5}|[零〇一二三四五六七八九十百千兩壹貳參肆伍陸柒捌玖拾佰仟]{1,6})"
_RE_TW_ADDRESS = re.compile(
    r"(?:[\u4e00-\u9fff]{2,3}[縣县市])?"
    r"(?:[\u4e00-\u9fff]{1,4}[區区鄉乡鎮镇市])?"
    r"[\u4e00-\u9fff]{1,10}(?:大道|[路街])"
    r"(?:\s*[一二三四五六七八九十\d]{1,2}\s*段)?"
    r"(?:\s*(?:\d{1,4}|[一二三四五六七八九十百]{1,4})\s*巷)?"
    r"(?:\s*(?:\d{1,4}|[一二三四五六七八九十百]{1,4})\s*弄)?"
    r"\s*" + _ADDR_NUM + r"(?:之" + _ADDR_NUM + r")?\s*[號号]"
    r"(?:\s*[之-]?(?:\d{1,3}|[一二三四五六七八九十]{1,3})\s*[樓楼](?:之\d{1,3})?)?"
)
_MONEY_VERB = r"(?:奉獻了?|匯款|匯了?|轉帳|轉了?|捐款|捐了?|付了?|繳了?|刷了?|扣了?|退了?)"
_NON_MONEY_KUAI_NOUN = r"(?!\s*(?:餅|麵包|磚|石|木|肉|地|田|布|蛋糕|肥皂|牌|板|玻璃|皮|鐵|銅|玉|冰|糖|巧克力|土|雲))"
_RE_MONEY_AMOUNT = re.compile(
    r"(?:(?:NT\$?|NTD|\$|新台幣|台幣)\s*\d[\d,]*(?:\.\d+)?(?:\s*(?:元|塊" + _NON_MONEY_KUAI_NOUN + r"|萬|千|美元|USD))?)"
    r"|(?:(?<!\d)\d[\d,]*(?:\.\d+)?\s*(?:萬元|千元|萬塊|千塊|元|塊" + _NON_MONEY_KUAI_NOUN + r"|美元|USD))"
    r"|(?:" + _MONEY_VERB + r"\s*\d[\d,]*(?:\.\d+)?\s*(?:萬|千))"
    r"|(?:[一二三四五六七八九十百兩壹貳參肆伍陸柒捌玖拾佰]"
    r"[一二三四五六七八九十百千萬兩零壹貳參肆伍陸柒捌玖拾佰仟]*\s*(?:萬元|千元|萬塊|千塊|元|塊" + _NON_MONEY_KUAI_NOUN + r"))"
    r"|(?:" + _MONEY_VERB + r"\s*[一二三四五六七八九十百兩壹貳參肆伍陸柒捌玖拾佰]"
    r"[一二三四五六七八九十百千萬兩零壹貳參肆伍陸柒捌玖拾佰仟]*\s*(?:萬|千))",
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
        re.compile(r"(?:(?<!悔)改(?!天|變|善|進|過|邪|編|寫|觀|口|嫁|朝|良|造|建|革|裝)|更正|修改|變更|更換|更新)"),
        re.compile(r"(?:資料|電話|手機|地址|抬頭|名錄|信箱|email|帳號|姓名)", re.I),
    ),
    (
        "combo_receipt_action",
        re.compile(r"收據"),
        re.compile(r"(?:補|再寄|重寄|重開|遺失|沒收到|還沒收到|改|更正|修改|變更|查我|查詢進度)"),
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


def _to_tw_iso(dt: datetime.datetime) -> str:
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware (naive datetime is not allowed)")
    return dt.astimezone(TW_TZ).isoformat(timespec="seconds")


def _make_claim_token(ref_dt: datetime.datetime) -> str:
    """產生兼具時間順序比較與唯一性的認領憑證（<+08:00秒級時間>#<16位隨機hex>）。"""
    return f"{_to_tw_iso(ref_dt)}#{uuid.uuid4().hex[:16]}"


def now_tw_iso(now: Optional[datetime.datetime] = None) -> str:
    return _to_tw_iso(now if now is not None else datetime.datetime.now(TW_TZ))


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
    if not isinstance(salt, str):
        raise ValueError(
            f"sender_salt must be at least {MIN_SENDER_HASH_SALT_LEN} characters (set DM_SENDER_HASH_SALT)"
        )
    clean_salt = salt.strip()
    if len(clean_salt) < MIN_SENDER_HASH_SALT_LEN:
        raise ValueError(
            f"sender_salt must be at least {MIN_SENDER_HASH_SALT_LEN} characters (set DM_SENDER_HASH_SALT)"
        )
    raw = f"{platform}:{clean_salt}:{sender_id}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:32]


def _is_preceded_by_isbn(text: str, start: int) -> bool:
    prefix = text[max(0, start - 20):start]
    return _RE_ISBN_PREFIX.search(prefix) is not None


def _is_segmented_account_token(token: str) -> bool:
    if _RE_DATE_PREFIX.match(token):
        return False
    seps = set(re.findall(r"[-\s.]", token))
    if len(seps) > 1 and not seps.issubset({"-", " "}):
        return False
    digits = re.sub(r"\D", "", token)
    return 10 <= len(digits) <= 16


def _replace_long_accounts(text: str, repl: str) -> str:
    def _sub(match: re.Match[str]) -> str:
        if _is_preceded_by_isbn(text, match.start()):
            return match.group(0)
        return repl
    return _RE_LONG_ACCT_NUM.sub(_sub, text)


def _has_long_account(text: str) -> bool:
    for match in _RE_LONG_ACCT_NUM.finditer(text):
        if not _is_preceded_by_isbn(text, match.start()):
            return True
    return False


def _replace_segmented_accounts(text: str, repl: str) -> str:
    def _sub(match: re.Match[str]) -> str:
        tok = match.group(0)
        if _is_preceded_by_isbn(text, match.start()):
            return tok
        return repl if _is_segmented_account_token(tok) else tok
    return _RE_SEG_ACCT_CANDIDATE.sub(_sub, text)


def _has_segmented_account(text: str) -> bool:
    for match in _RE_SEG_ACCT_CANDIDATE.finditer(text):
        if not _is_preceded_by_isbn(text, match.start()) and _is_segmented_account_token(match.group(0)):
            return True
    return False


def redact_pii_for_notice(text: str) -> str:
    """轉真人外部通知（TG／Discord）去個資遮罩：先做 NFKC 正規化，再遮罩電話、Email、身分證、地址、帳號。

    完整原文僅留存於組織自管主機本機 SQLite（dm_messages.message_text）。
    """
    if not text:
        return ""
    s = _normalize_text(text)
    s = _RE_EMAIL_OBFUSCATED.sub("[Email已遮罩]", s)
    s = _RE_EMAIL.sub("[Email已遮罩]", s)
    s = _RE_TW_NATIONAL_ID.sub("[身分證已遮罩]", s)
    s = _RE_MIXED_MOBILE.sub("[電話已遮罩]", s)
    s = _RE_TW_MOBILE.sub("[電話已遮罩]", s)
    s = _RE_CN_MOBILE.sub("[電話已遮罩]", s)
    s = _RE_MIXED_LANDLINE.sub("[電話已遮罩]", s)
    s = _RE_TW_LANDLINE.sub("[電話已遮罩]", s)
    s = _RE_CN_LANDLINE.sub("[電話已遮罩]", s)
    s = _RE_TW_ADDRESS.sub("[地址已遮罩]", s)
    s = _replace_long_accounts(s, "[帳號已遮罩]")
    s = _replace_segmented_accounts(s, "[帳號已遮罩]")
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
    if _RE_MIXED_MOBILE.search(trad) or _RE_TW_MOBILE.search(s) or _RE_CN_MOBILE.search(trad):
        reasons.append("pii_mobile")
    if _RE_MIXED_LANDLINE.search(trad) or _RE_TW_LANDLINE.search(s) or _RE_CN_LANDLINE.search(trad):
        reasons.append("pii_landline")
    if _RE_EMAIL_OBFUSCATED.search(s) or _RE_EMAIL.search(s):
        reasons.append("pii_email")
    if _RE_TW_ADDRESS.search(trad):
        reasons.append("pii_address")
    # 帳號檢查先排除已比對到的電話號碼，避免電話誤報成帳號（ISBN 於帳號比對內排除）
    s_no_phone = _RE_TW_LANDLINE.sub(" ", _RE_TW_MOBILE.sub(" ", s))
    if _has_long_account(s_no_phone) or _has_segmented_account(s_no_phone):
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
    max_retries = int(data.get("max_escalation_retries", DEFAULT_MAX_RETRY_ATTEMPTS))
    if max_retries < 1:
        raise ValueError("max_escalation_retries must be >= 1")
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


def _result_from_row(row: sqlite3.Row, *, duplicate: bool) -> DMProcessResult:
    return DMProcessResult(
        dm_message_id=int(row["id"]),
        duplicate=duplicate,
        platform=str(row["platform"]),
        external_msg_id=str(row["external_msg_id"]),
        category=str(row["category"]),
        status=str(row["status"]),
        auto_replied=bool(row["auto_replied"]),
        faq_id=str(row["faq_id"]),
        reply_text=str(row["reply_text"]),
        escalation_reason=str(row["escalation_reason"]),
        suggested_reply=str(row["suggested_reply"]),
    )


def _best_effort_release_claim(
    conn: sqlite3.Connection,
    dm_id: int,
    active_status: str,
    claim_token: str,
    ref_dt: datetime.datetime,
) -> None:
    """異常中斷時釋放租約：processing 退回 received 供重試；replying 嚴禁退回，僅清 claimed_at 供轉真人確認。"""
    try:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        now_s = _to_tw_iso(ref_dt)
        conn.execute("BEGIN IMMEDIATE")
        try:
            if active_status == "replying":
                conn.execute(
                    """
                    UPDATE dm_messages
                       SET claimed_at = '', updated_at = ?
                     WHERE id = ? AND status = 'replying' AND claimed_at = ?
                    """,
                    (now_s, dm_id, claim_token),
                )
            elif active_status == "processing":
                conn.execute(
                    """
                    UPDATE dm_messages
                       SET status = 'received', claimed_at = '', updated_at = ?
                     WHERE id = ? AND status = 'processing' AND claimed_at = ?
                    """,
                    (now_s, dm_id, claim_token),
                )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
    except Exception:
        pass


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
    expected_status: str,
    expected_claimed_at: str,
    max_retry_attempts: int = DEFAULT_MAX_RETRY_ATTEMPTS,
    retry_base_seconds: int = DEFAULT_RETRY_BASE_SECONDS,
    dead_letter_alert_fn: Optional[Callable[[Dict[str, Any]], None]] = None,
    ref_dt: Optional[datetime.datetime] = None,
) -> Tuple[str, str, bool]:
    """送出轉真人通知並以舊狀態條件更新 SQLite（送出與寫庫分離；失敗退避重試，達上限標 dead 並發備援告警）。

    Returns: (final_status, final_reason, updated_by_us)
    """
    cur_row = conn.execute(
        "SELECT status, claimed_at, retry_attempts, escalation_reason FROM dm_messages WHERE id = ?",
        (dm_id,),
    ).fetchone()
    if (
        cur_row is None
        or str(cur_row["status"]) != expected_status
        or str(cur_row["claimed_at"]) != expected_claimed_at
    ):
        if cur_row is None:
            return "unknown", "row_missing", False
        return str(cur_row["status"]), str(cur_row["escalation_reason"]), False

    prior_attempts = int(cur_row["retry_attempts"])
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

    # Phase B: Persist status with old-status + claim guard (ROLLBACK on DB failure)
    eff_dt = ref_dt or datetime.datetime.now(TW_TZ)
    now_s = _to_tw_iso(eff_dt)
    if escalate_delivered:
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                """
                UPDATE dm_messages
                   SET category = 'human', faq_id = '', confidence = ?, auto_replied = 0,
                       suggested_reply = ?, escalation_reason = ?, status = 'escalated',
                       claimed_at = '', next_retry_at = '', updated_at = ?
                 WHERE id = ? AND status = ? AND claimed_at = ?
                """,
                (confidence, suggested_reply, safe_reason, now_s, dm_id, expected_status, expected_claimed_at),
            )
            if cur.rowcount != 1:
                latest = conn.execute("SELECT status, escalation_reason FROM dm_messages WHERE id = ?", (dm_id,)).fetchone()
                conn.execute("COMMIT")
                if latest is None:
                    return "unknown", "row_missing", False
                return str(latest["status"]), str(latest["escalation_reason"]), False
            _audit(conn, dm_id, "system", "escalate_tg_ok", f"reason={safe_reason}", now_s)
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        return "escalated", safe_reason, True

    new_attempts = prior_attempts + 1
    err_detail = f"tg_escalate_error:{escalate_err_type}"
    stored_reason = f"{safe_reason};{err_detail}" if safe_reason else err_detail
    is_dead = new_attempts >= max(1, int(max_retry_attempts))
    next_status = "dead" if is_dead else "failed"
    if is_dead:
        next_retry_s = ""
    else:
        delay_sec = min(DEFAULT_RETRY_MAX_SECONDS, max(1, int(retry_base_seconds)) * (2 ** (new_attempts - 1)))
        next_retry_s = _to_tw_iso(eff_dt + datetime.timedelta(seconds=delay_sec))

    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(
            """
            UPDATE dm_messages
               SET category = 'human', faq_id = '', confidence = ?, auto_replied = 0,
                   suggested_reply = ?, escalation_reason = ?, status = ?,
                   claimed_at = '', retry_attempts = ?, next_retry_at = ?, updated_at = ?
             WHERE id = ? AND status = ? AND claimed_at = ?
            """,
            (
                confidence,
                suggested_reply,
                stored_reason,
                next_status,
                new_attempts,
                next_retry_s,
                now_s,
                dm_id,
                expected_status,
                expected_claimed_at,
            ),
        )
        if cur.rowcount != 1:
            latest = conn.execute("SELECT status, escalation_reason FROM dm_messages WHERE id = ?", (dm_id,)).fetchone()
            conn.execute("COMMIT")
            if latest is None:
                return "unknown", "row_missing", False
            return str(latest["status"]), str(latest["escalation_reason"]), False
        _audit(
            conn,
            dm_id,
            "system",
            "escalate_tg_fail",
            f"attempt={new_attempts}/{max_retry_attempts} next={next_retry_s or 'dead'} {err_detail}",
            now_s,
        )
        if is_dead:
            _audit(
                conn,
                dm_id,
                "system",
                "escalate_dead",
                f"attempts={new_attempts} reason={stored_reason}",
                now_s,
            )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise

    if is_dead:
        if dead_letter_alert_fn is None:
            logger.critical(
                "DM escalation entered dead-letter without dead_letter_alert_fn configured "
                "(dm_id=%s platform=%s external_msg_id=%s attempts=%s reason=%s)",
                dm_id,
                platform,
                external_msg_id,
                new_attempts,
                stored_reason,
            )
            try:
                _tx_audit(
                    conn,
                    dm_id,
                    "system",
                    "dead_letter_alert_missing",
                    f"no dead_letter_alert_fn configured attempts={new_attempts}",
                    now_s,
                )
            except Exception:
                logger.exception("Failed to write dead_letter_alert_missing audit (dm_id=%s)", dm_id)
        else:
            alert_payload = dict(tg_payload)
            alert_payload["alert_type"] = "dm_escalation_dead_letter"
            alert_payload["retry_attempts"] = new_attempts
            alert_payload["escalation_reason"] = stored_reason
            alert_err_type = ""
            try:
                dead_letter_alert_fn(alert_payload)
            except Exception as exc:
                alert_err_type = type(exc).__name__

            if alert_err_type:
                logger.error(
                    "DM dead_letter_alert_fn failed (dm_id=%s platform=%s external_msg_id=%s attempts=%s error_type=%s)",
                    dm_id,
                    platform,
                    external_msg_id,
                    new_attempts,
                    alert_err_type,
                )
                try:
                    _tx_audit(
                        conn,
                        dm_id,
                        "system",
                        "dead_letter_alert_fail",
                        f"attempts={new_attempts} error={alert_err_type}",
                        now_s,
                    )
                except Exception as audit_exc:
                    logger.error(
                        "Failed to write dead_letter_alert_fail audit (dm_id=%s error_type=%s)",
                        dm_id,
                        type(audit_exc).__name__,
                    )
            else:
                try:
                    _tx_audit(
                        conn,
                        dm_id,
                        "system",
                        "dead_letter_alert_ok",
                        f"attempts={new_attempts}",
                        now_s,
                    )
                except Exception:
                    logger.exception("Failed to write dead_letter_alert_ok audit (dm_id=%s)", dm_id)

    return next_status, stored_reason, True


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
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
    max_retry_attempts: Optional[int] = None,
    retry_base_seconds: int = DEFAULT_RETRY_BASE_SECONDS,
    dead_letter_alert_fn: Optional[Callable[[Dict[str, Any]], None]] = None,
    now: Optional[datetime.datetime] = None,
) -> DMProcessResult:
    """處理單則私訊完整生命週期（驗啟用 → 原子認領寫入 → 硬規則預檢 → 分類路由 → 預先標 replying 再送出 → 稽核）。

    注意：
    - 傳入之 now 必須為帶時區（timezone-aware）的 datetime，否則拋出 ValueError。
    - 三個外部呼叫（classifier_fn、reply_sender_fn、tg_escalator_fn）皆須於呼叫端設定遠小於 lease_seconds 的逾時。
    """
    if dm.platform not in VALID_PLATFORMS:
        raise ValueError(f"Unsupported platform: {dm.platform!r}")
    if not dm.external_msg_id.strip():
        raise ValueError("external_msg_id must be non-empty")
    if not dm.sender_id.strip():
        raise ValueError("sender_id must be non-empty")

    plat_cfg = channels_cfg["platforms"][dm.platform]
    if not plat_cfg.get("enabled", False):
        raise PermissionError(f"Platform {dm.platform} is disabled in dm_channels config")

    resolved_salt = (sender_salt if sender_salt is not None else os.environ.get("DM_SENDER_HASH_SALT", "")).strip()
    sender_hash = hash_sender_id(dm.platform, dm.sender_id, salt=resolved_salt)

    channel_key = dm.channel_key or plat_cfg.get("channel_key", "")
    ref_dt = now if now is not None else datetime.datetime.now(TW_TZ)
    now_s = _to_tw_iso(ref_dt)
    lease_cutoff_s = _to_tw_iso(ref_dt - datetime.timedelta(seconds=lease_seconds))
    received_s = dm.received_at or now_s
    claim_token = _make_claim_token(ref_dt)
    min_conf = float(channels_cfg.get("min_confidence", 0.75))
    cooldown_hours = float(channels_cfg.get("repeat_auto_reply_cooldown_hours", DEFAULT_REPEAT_COOLDOWN_HOURS))
    eff_max_retries = (
        int(max_retry_attempts)
        if max_retry_attempts is not None
        else int(channels_cfg.get("max_escalation_retries", DEFAULT_MAX_RETRY_ATTEMPTS))
    )

    # Step 1: Atomic insert / lease-guarded claim inside BEGIN IMMEDIATE transaction
    resume_mode = ""
    active_status = "processing"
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
                return _result_from_row(existing, duplicate=True)

            dm_id = int(existing["id"])
            if existing_status == "replying":
                cur = conn.execute(
                    """
                    UPDATE dm_messages
                       SET claimed_at = ?, updated_at = ?
                     WHERE id = ? AND status = 'replying'
                       AND (claimed_at = '' OR claimed_at < ?)
                    """,
                    (claim_token, now_s, dm_id, lease_cutoff_s),
                )
                if cur.rowcount != 1:
                    conn.execute("COMMIT")
                    return _result_from_row(existing, duplicate=True)
                resume_mode = "replying"
                active_status = "replying"
                prior_row = existing
                _audit(conn, dm_id, "system", "retry_resume", "resume_from=replying", now_s)
                conn.execute("COMMIT")
            else:
                cur = conn.execute(
                    """
                    UPDATE dm_messages
                       SET status = 'processing', claimed_at = ?, updated_at = ?
                     WHERE id = ? AND status = ?
                       AND (claimed_at = '' OR claimed_at < ?)
                    """,
                    (claim_token, now_s, dm_id, existing_status, lease_cutoff_s),
                )
                if cur.rowcount != 1:
                    conn.execute("COMMIT")
                    return _result_from_row(existing, duplicate=True)
                resume_mode = existing_status
                active_status = "processing"
                prior_row = existing
                _audit(conn, dm_id, "system", "retry_resume", f"resume_from={existing_status}", now_s)
                conn.execute("COMMIT")
        else:
            cur = conn.execute(
                """
                INSERT INTO dm_messages (
                    platform, channel_key, external_msg_id, sender_id_hash, sender_label,
                    message_text, category, faq_id, confidence, auto_replied,
                    reply_text, suggested_reply, escalation_reason, handler_name,
                    status, claimed_at, reply_attempted_at, retry_attempts, next_retry_at,
                    received_at, replied_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'human', '', 0.0, 0, '', '', '', '', 'processing', ?, '', 0, '', ?, '', ?)
                """,
                (
                    dm.platform,
                    channel_key,
                    dm.external_msg_id,
                    sender_hash,
                    dm.sender_label[:80],
                    dm.message_text,
                    claim_token,
                    received_s,
                    now_s,
                ),
            )
            dm_id = int(cur.lastrowid)
            active_status = "processing"
            _audit(conn, dm_id, "system", "receive", f"platform={dm.platform} channel={channel_key}", now_s)
            conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise

    try:
        # Recovery fast-path 1: prior attempt already entered 'replying' -> NEVER send a second reply; escalate to human
        if resume_mode == "replying" and prior_row is not None:
            status, final_reason, updated_by_us = _deliver_human_escalation(
                conn,
                dm_id=dm_id,
                platform=str(prior_row["platform"]),
                channel_key=str(prior_row["channel_key"]),
                external_msg_id=str(prior_row["external_msg_id"]),
                sender_hash=str(prior_row["sender_id_hash"]),
                message_text=str(prior_row["message_text"]),
                confidence=float(prior_row["confidence"]),
                suggested_reply=str(prior_row["suggested_reply"]),
                escalation_reason="reply_attempt_uncertain_verify_delivery",
                channels_cfg=channels_cfg,
                tg_escalator_fn=tg_escalator_fn,
                expected_status="replying",
                expected_claimed_at=claim_token,
                max_retry_attempts=eff_max_retries,
                retry_base_seconds=retry_base_seconds,
                dead_letter_alert_fn=dead_letter_alert_fn,
                ref_dt=ref_dt,
            )
            if not updated_by_us:
                latest = conn.execute("SELECT * FROM dm_messages WHERE id = ?", (dm_id,)).fetchone()
                if latest is not None:
                    return _result_from_row(latest, duplicate=True)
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
                suggested_reply=str(prior_row["suggested_reply"]),
            )

        # Recovery fast-path 2: previously failed escalation push -> retry ONLY escalation notification
        if resume_mode == "failed" and prior_row is not None:
            confidence = float(prior_row["confidence"])
            suggested_reply = str(prior_row["suggested_reply"])
            base_reason = _strip_tg_err_suffix(str(prior_row["escalation_reason"]))
            status, final_reason, updated_by_us = _deliver_human_escalation(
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
                expected_status="processing",
                expected_claimed_at=claim_token,
                max_retry_attempts=eff_max_retries,
                retry_base_seconds=retry_base_seconds,
                dead_letter_alert_fn=dead_letter_alert_fn,
                ref_dt=ref_dt,
            )
            if not updated_by_us:
                latest = conn.execute("SELECT * FROM dm_messages WHERE id = ?", (dm_id,)).fetchone()
                if latest is not None:
                    return _result_from_row(latest, duplicate=True)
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
            _tx_audit(conn, dm_id, "guard", "force_human_guard", escalation_reason, now_tw_iso(ref_dt))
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
                now_tw_iso(ref_dt),
            )

        # Anti-loop guard: if the same sender already received an auto-reply within cooldown, escalate to human
        if category == "faq" and _has_recent_auto_reply(conn, dm.platform, sender_hash, dm_id, received_s, cooldown_hours):
            category = "human"
            escalation_reason = f"repeat_sender_after_auto_reply:{faq_id}"
            faq_id = ""
            _tx_audit(conn, dm_id, "guard", "force_human_guard", escalation_reason, now_tw_iso(ref_dt))

        # Step 4: Execute route (strictly from FAQ store for auto-reply; escalate to TG for human; ignore spam)
        status = active_status
        auto_replied = 0
        reply_text = ""

        if category == "spam":
            done_s = now_tw_iso(ref_dt)
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    """
                    UPDATE dm_messages
                       SET category = 'spam', confidence = ?, status = 'ignored_spam',
                           claimed_at = '', updated_at = ?
                     WHERE id = ? AND status = 'processing' AND claimed_at = ?
                    """,
                    (confidence, done_s, dm_id, claim_token),
                )
                if cur.rowcount != 1:
                    latest = conn.execute("SELECT * FROM dm_messages WHERE id = ?", (dm_id,)).fetchone()
                    conn.execute("COMMIT")
                    if latest is not None:
                        return _result_from_row(latest, duplicate=True)
                _audit(conn, dm_id, "system", "ignore_spam", f"conf={confidence:.2f}", done_s)
                conn.execute("COMMIT")
                status = "ignored_spam"
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        elif category == "faq":
            # Strictly pull pre-approved text from FAQ store (never model-generated reply)
            canned_answer = faq_by_id[faq_id]["answer"]

            # Pre-send commit: mark 'replying' BEFORE calling external reply API (prevents double-send on crash/DB fail)
            prep_s = now_tw_iso(ref_dt)
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    """
                    UPDATE dm_messages
                       SET category = 'faq', faq_id = ?, confidence = ?, status = 'replying',
                           reply_attempted_at = ?, updated_at = ?
                     WHERE id = ? AND status = 'processing' AND claimed_at = ?
                    """,
                    (faq_id, confidence, prep_s, prep_s, dm_id, claim_token),
                )
                if cur.rowcount != 1:
                    latest = conn.execute("SELECT * FROM dm_messages WHERE id = ?", (dm_id,)).fetchone()
                    conn.execute("COMMIT")
                    if latest is not None:
                        return _result_from_row(latest, duplicate=True)
                _audit(conn, dm_id, "system", "reply_prepare", f"faq_id={faq_id}", prep_s)
                conn.execute("COMMIT")
                active_status = "replying"
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

            # Phase A: Deliver auto-reply (isolated from DB transaction so DB errors never falsely escalate)
            reply_delivered = False
            try:
                reply_sender_fn(dm.platform, dm.sender_id, canned_answer)
                reply_delivered = True
            except Exception as exc:
                # Fail-safe: auto-reply delivery failed -> escalate to human so user is not dropped
                fail_s = now_tw_iso(ref_dt)
                category = "human"
                escalation_reason = f"auto_reply_delivery_error:{type(exc).__name__}"
                _tx_audit(conn, dm_id, "system", "auto_reply_fail", escalation_reason, fail_s)

            # Phase B: Persist auto_replied state (ROLLBACK on DB error; row stays 'replying' so redelivery never re-sends)
            if reply_delivered:
                done_s = now_tw_iso(ref_dt)
                status = "auto_replied"
                auto_replied = 1
                reply_text = canned_answer
                conn.execute("BEGIN IMMEDIATE")
                try:
                    cur = conn.execute(
                        """
                        UPDATE dm_messages
                           SET category = 'faq', faq_id = ?, confidence = ?, auto_replied = 1,
                               reply_text = ?, status = 'auto_replied', claimed_at = '',
                               replied_at = ?, updated_at = ?
                         WHERE id = ? AND status = 'replying' AND claimed_at = ?
                        """,
                        (faq_id, confidence, reply_text, done_s, done_s, dm_id, claim_token),
                    )
                    if cur.rowcount != 1:
                        latest = conn.execute("SELECT * FROM dm_messages WHERE id = ?", (dm_id,)).fetchone()
                        conn.execute("COMMIT")
                        if latest is not None:
                            return _result_from_row(latest, duplicate=True)
                    _audit(conn, dm_id, "system", "auto_reply_ok", f"faq_id={faq_id}", done_s)
                    conn.execute("COMMIT")
                except Exception:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise

        if category == "human":
            status, escalation_reason, updated_by_us = _deliver_human_escalation(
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
                expected_status=active_status,
                expected_claimed_at=claim_token,
                max_retry_attempts=eff_max_retries,
                retry_base_seconds=retry_base_seconds,
                dead_letter_alert_fn=dead_letter_alert_fn,
                ref_dt=ref_dt,
            )
            if not updated_by_us:
                latest = conn.execute("SELECT * FROM dm_messages WHERE id = ?", (dm_id,)).fetchone()
                if latest is not None:
                    return _result_from_row(latest, duplicate=True)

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
    except BaseException:
        _best_effort_release_claim(conn, dm_id, active_status, claim_token, ref_dt)
        raise


def retry_pending_dms(
    conn: sqlite3.Connection,
    channels_cfg: Dict[str, Any],
    tg_escalator_fn: Callable[[Dict[str, Any]], None],
    *,
    stale_received_seconds: int = 300,
    lease_seconds: Optional[int] = None,
    max_batch: int = 50,
    max_retry_attempts: Optional[int] = None,
    retry_base_seconds: int = DEFAULT_RETRY_BASE_SECONDS,
    dead_letter_alert_fn: Optional[Callable[[Dict[str, Any]], None]] = None,
    now: Optional[datetime.datetime] = None,
) -> List[DMProcessResult]:
    """補掃排程：於 SQL 層直接篩選到期 failed 與逾時 received／processing／replying，原子認領後安全轉真人。

    注意：now 須為帶時區 datetime（否則拋 ValueError）；tg_escalator_fn 逾時須遠小於 lease_seconds。
    """
    ref_dt = now if now is not None else datetime.datetime.now(TW_TZ)
    now_s = _to_tw_iso(ref_dt)
    eff_lease = stale_received_seconds if lease_seconds is None else lease_seconds
    stale_cutoff_s = _to_tw_iso(ref_dt - datetime.timedelta(seconds=stale_received_seconds))
    lease_cutoff_s = _to_tw_iso(ref_dt - datetime.timedelta(seconds=eff_lease))
    eff_max_retries = (
        int(max_retry_attempts)
        if max_retry_attempts is not None
        else int(channels_cfg.get("max_escalation_retries", DEFAULT_MAX_RETRY_ATTEMPTS))
    )

    rows = conn.execute(
        """
        SELECT * FROM dm_messages
         WHERE (
             (status = 'failed' AND (next_retry_at = '' OR next_retry_at <= ?) AND (claimed_at = '' OR claimed_at < ?))
             OR (status = 'received' AND updated_at <= ? AND (claimed_at = '' OR claimed_at < ?))
             OR (status IN ('processing', 'replying') AND (claimed_at = '' OR claimed_at < ?))
         )
         ORDER BY
             CASE status
                 WHEN 'replying' THEN 0
                 WHEN 'received' THEN 1
                 WHEN 'processing' THEN 2
                 ELSE 3
             END ASC,
             updated_at ASC,
             id ASC
         LIMIT ?
        """,
        (now_s, lease_cutoff_s, stale_cutoff_s, lease_cutoff_s, lease_cutoff_s, max_batch),
    ).fetchall()

    results: List[DMProcessResult] = []
    for row in rows:
        dm_id = int(row["id"])
        row_status = str(row["status"])
        sweep_claim = _make_claim_token(ref_dt)
        claimed_status = "replying" if row_status == "replying" else "processing"

        conn.execute("BEGIN IMMEDIATE")
        try:
            if row_status == "failed":
                cur = conn.execute(
                    """
                    UPDATE dm_messages
                       SET status = 'processing', claimed_at = ?, updated_at = ?
                     WHERE id = ? AND status = 'failed'
                       AND (next_retry_at = '' OR next_retry_at <= ?)
                       AND (claimed_at = '' OR claimed_at < ?)
                    """,
                    (sweep_claim, now_s, dm_id, now_s, lease_cutoff_s),
                )
            elif row_status == "received":
                cur = conn.execute(
                    """
                    UPDATE dm_messages
                       SET status = 'processing', claimed_at = ?, updated_at = ?
                     WHERE id = ? AND status = 'received'
                       AND updated_at <= ?
                       AND (claimed_at = '' OR claimed_at < ?)
                    """,
                    (sweep_claim, now_s, dm_id, stale_cutoff_s, lease_cutoff_s),
                )
            elif row_status == "replying":
                cur = conn.execute(
                    """
                    UPDATE dm_messages
                       SET claimed_at = ?, updated_at = ?
                     WHERE id = ? AND status = 'replying'
                       AND (claimed_at = '' OR claimed_at < ?)
                    """,
                    (sweep_claim, now_s, dm_id, lease_cutoff_s),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE dm_messages
                       SET claimed_at = ?, updated_at = ?
                     WHERE id = ? AND status = 'processing'
                       AND (claimed_at = '' OR claimed_at < ?)
                    """,
                    (sweep_claim, now_s, dm_id, lease_cutoff_s),
                )
            if cur.rowcount != 1:
                conn.execute("COMMIT")
                continue
            _audit(conn, dm_id, "system", "retry_resume", f"sweep_from={row_status}", now_s)
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

        if row_status == "replying":
            base_reason = "reply_attempt_uncertain_verify_delivery"
        elif row_status == "received":
            base_reason = "stale_received_sweep_fail_safe"
        elif row_status == "processing":
            base_reason = "stale_processing_sweep_fail_safe"
        else:
            base_reason = _strip_tg_err_suffix(str(row["escalation_reason"]))

        try:
            status, final_reason, updated_by_us = _deliver_human_escalation(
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
                expected_status=claimed_status,
                expected_claimed_at=sweep_claim,
                max_retry_attempts=eff_max_retries,
                retry_base_seconds=retry_base_seconds,
                dead_letter_alert_fn=dead_letter_alert_fn,
                ref_dt=ref_dt,
            )
        except BaseException:
            _best_effort_release_claim(conn, dm_id, claimed_status, sweep_claim, ref_dt)
            raise

        if not updated_by_us:
            continue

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
    """同工人工回覆後回寫紀錄與不可變稽核（加舊狀態條件防併發覆寫）。"""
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
        old_status = str(row["status"])
        cur = conn.execute(
            """
            UPDATE dm_messages
               SET handler_name = ?, reply_text = ?, status = 'human_replied',
                   claimed_at = '', next_retry_at = '',
                   replied_at = ?, updated_at = ?
             WHERE id = ? AND status = ?
            """,
            (handler_name.strip(), reply_text.strip(), now_s, now_s, dm_message_id, old_status),
        )
        if cur.rowcount != 1:
            raise RuntimeError(f"Concurrent state change while recording human reply for dm_message_id={dm_message_id}")
        _audit(conn, dm_message_id, handler_name.strip(), "human_reply", f"len={len(reply_text.strip())}", now_s)
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
