#!/usr/bin/env python3
"""
Social Scheduler — Phase 1 (W4) Local Scheduler Direct Dispatch Engine.

Single-path local scheduler for Facebook & Instagram via Meta Graph API:
- Re-verifies approval state in SQL before claiming due targets (defense in depth against
  direct DB edits or bypassed workflows: requires valid approval_type, non-empty approved_by /
  approved_at, and for self_routine requires is_routine=1 with no prior reject audit entry).
- Atomically claims due `pending` targets (`status='scheduled'` and `scheduled_at <= now`)
  inside a SQLite `BEGIN IMMEDIATE` transaction (`pending` -> `dispatching`).
- Checks for stale `dispatching` targets (>15 min) and emits an alert without auto-republishing.
- Only runs recent-duplicate detection on retries (attempt > 1 or prior attempt timestamp),
  comparing FULL normalized text against the latest 10 posts within a 5-minute window.
- If a target already has `remote_post_id` recorded (published remotely before a DB error),
  marks it `published` directly without calling Graph API again.
- Handles all 3 FB posting modes (photo+link appended to caption, link-card feed, text-only feed)
  and `META_FB_UNPUBLISHED_TEST_MODE=true` (`published=false`).
- Handles IG two-step container publish with status polling (up to 30s) before publish;
  `IN_PROGRESS` / error 9007 does not consume retry attempts; `PUBLISHED` resolves actual media ID.
- Fatal auth/permission errors (190, 10, 102, 200-299) abort the tick immediately, release
  unprocessed targets back to `pending` without consuming attempts, alert via stderr, and exit non-zero.
- Rate-limit errors (4, 17, 32, 613) release the target back to `pending` without consuming
  attempts and apply cooldown backoff (`RATE_LIMIT_BACKOFF_SECONDS`, default 300s).
- Non-MetaGraphError exceptions mark only that target `failed` (`INTERNAL`) without stranding
  targets in `dispatching` or aborting the rest of the batch.
- Sends Meta tokens via `Authorization: Bearer` header (never in GET query strings) and masks
  credentials before storing errors or audit logs.

Retry backoff note:
- Normal transient failures retry on the next cron tick (typically 1 minute later), up to
  `MAX_ATTEMPTS = 2` total attempts (1 initial + 1 automatic retry).
- Rate-limit failures do not consume an attempt and wait at least `RATE_LIMIT_BACKOFF_SECONDS`
  (5 minutes) before being claimed again.

Security boundary:
- Meta System User Token is read ONLY by this background script from a chmod-600 file owned
  by the running user (`META_SYSTEM_USER_TOKEN_FILE`) and is NEVER exposed to the Web PHP runtime.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

MAX_ATTEMPTS = 2  # 1 initial attempt + 1 automatic retry
DUPLICATE_WINDOW_SECONDS = 300  # 5 minutes
DUPLICATE_FETCH_LIMIT = 10  # fetch recent 10 posts/media to cover same-tick siblings
STALE_DISPATCHING_SECONDS = 15 * 60  # 15 minutes
RATE_LIMIT_BACKOFF_SECONDS = 300  # 5 minutes cooldown on rate limit
IG_POLL_MAX_WAIT_SECONDS = 30.0
IG_POLL_INTERVAL_SECONDS = 3.0

FATAL_AUTH_ERROR_CODES = {"190", "10", "102"}
RATE_LIMIT_ERROR_CODES = {"4", "17", "32", "613"}
IG_NOT_READY_ERROR_CODES = {"9007", "IG_CONTAINER_IN_PROGRESS"}


def is_fatal_auth_error(code: str) -> bool:
    c = str(code or "").strip()
    if c in FATAL_AUTH_ERROR_CODES:
        return True
    return c.isdigit() and 200 <= int(c) <= 299


def is_rate_limit_error(code: str) -> bool:
    return str(code or "").strip() in RATE_LIMIT_ERROR_CODES


def is_ig_not_ready_error(code: str) -> bool:
    return str(code or "").strip() in IG_NOT_READY_ERROR_CODES


def mask_secrets(text: str) -> str:
    """Redact Meta access tokens, Bearer headers, and long credential-like tokens."""
    if not text:
        return ""
    out = re.sub(
        r"(access_token)\s*=\s*([^\s&\"'<>]+)",
        r"\1=***REDACTED***",
        text,
        flags=re.IGNORECASE,
    )
    out = re.sub(
        r"(token|secret|authorization)([=:\s]+)(?:Bearer\s+)?([^\s&\"'<>]{20,})",
        r"\1\2***REDACTED***",
        out,
        flags=re.IGNORECASE,
    )
    out = re.sub(r"\bBearer\s+(?!\*\*\*REDACTED\*\*\*)[^\s&\"'<>]+", "Bearer ***REDACTED***", out, flags=re.IGNORECASE)
    out = re.sub(r"\bEAA[A-Za-z0-9_-]{16,}\b", "***REDACTED_META_TOKEN***", out)
    out = re.sub(r"\b[A-Za-z0-9_-]{48,}\b", "***REDACTED_LONG_TOKEN***", out)
    return out


def validate_token_file_permissions(
    token_file: pathlib.Path,
    *,
    stat_result: Optional[os.stat_result] = None,
    current_uid: Optional[int] = None,
    force_posix_check: bool = False,
) -> Optional[str]:
    """
    Validate token file exists and (on POSIX) is chmod 600/400 (mode & 0o077 == 0)
    and owned by the executing user. Returns an error message string, or None if valid.
    """
    if stat_result is None:
        if not token_file.is_file():
            return "META_SYSTEM_USER_TOKEN_FILE not found"
        if os.name == "nt" and not force_posix_check:
            return None
        stat_result = token_file.stat()
    elif os.name == "nt" and not force_posix_check:
        return None

    if (stat_result.st_mode & 0o077) != 0:
        return f"META_SYSTEM_USER_TOKEN_FILE permissions too open ({oct(stat_result.st_mode & 0o777)}); require chmod 600"

    if current_uid is None:
        getuid = getattr(os, "getuid", None)
        if callable(getuid):
            current_uid = getuid()
    if current_uid is not None and stat_result.st_uid != current_uid:
        return f"META_SYSTEM_USER_TOKEN_FILE owner uid mismatch (file uid={stat_result.st_uid}, process uid={current_uid})"
    return None


def parse_dotenv(path: pathlib.Path) -> Dict[str, str]:
    env: Dict[str, str] = {}
    if not path.is_file():
        return env
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        env[k] = v
    return env


def get_env(key: str, default: str, dotenv: Dict[str, str]) -> str:
    if key in os.environ:
        return os.environ[key]
    return dotenv.get(key, default)


def parse_iso_dt(value: str) -> datetime.datetime:
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    elif re.search(r"[+-]\d{4}$", s):
        s = s[:-2] + ":" + s[-2:]
    dt = datetime.datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone(datetime.timedelta(hours=8)))
    return dt


def normalize_for_dedup(text: str) -> str:
    """Normalize whitespace across the FULL text for exact retry duplicate matching."""
    return re.sub(r"\s+", " ", (text or "").strip())


def build_fb_payload(post: Dict[str, Any], unpublished_test_mode: bool) -> Tuple[str, Dict[str, str]]:
    """
    Build Facebook Graph API endpoint suffix and form parameters for all 3 modes:
    1. Image + link_url  -> /{page_id}/photos with link appended after blank line (if not already present)
    2. No image + link   -> /{page_id}/feed with `link` parameter (link preview card)
    3. No image + no link -> /{page_id}/feed (text-only)
    """
    body = (post.get("body") or "").strip()
    link_url = (post.get("link_url") or "").strip()
    image_url = (post.get("image_public_url") or "").strip()

    if image_url:
        caption = body
        if link_url and link_url not in caption:
            caption = f"{caption}\n\n{link_url}" if caption else link_url
        params: Dict[str, str] = {"url": image_url, "caption": caption}
        if unpublished_test_mode:
            params["published"] = "false"
        return "photos", params

    params = {"message": body}
    if link_url:
        params["link"] = link_url
    if unpublished_test_mode:
        params["published"] = "false"
    return "feed", params


def effective_ig_caption(post: Dict[str, Any]) -> str:
    override = (post.get("ig_body_override") or "").strip()
    return override if override else (post.get("body") or "").strip()


class MetaGraphError(RuntimeError):
    def __init__(self, code: str, message: str):
        self.code = str(code)
        self.masked_message = mask_secrets(message)
        super().__init__(f"[{self.code}] {self.masked_message}")


class MetaGraphClient:
    """Minimal zero-dependency Meta Graph API HTTP client (injectable in unit tests)."""

    def __init__(self, api_version: str, system_token: str, timeout: int = 30):
        self.base_url = f"https://graph.facebook.com/{api_version.strip('/')}"
        self.system_token = system_token.strip()
        self.timeout = timeout
        self._page_tokens: Dict[str, str] = {}

    def _build_request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, str]] = None,
        token: Optional[str] = None,
    ) -> urllib.request.Request:
        use_token = (token or self.system_token).strip()
        q = dict(params or {})
        url = f"{self.base_url}/{path.lstrip('/')}"
        data = None
        if method.upper() == "GET":
            if q:
                url = url + "?" + urllib.parse.urlencode(q)
        else:
            data = urllib.parse.urlencode(q).encode("utf-8")

        headers = {"Authorization": f"Bearer {use_token}"}
        return urllib.request.Request(url, data=data, headers=headers, method=method.upper())

    def _request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, str]] = None,
        token: Optional[str] = None,
    ) -> Dict[str, Any]:
        req = self._build_request(method, path, params=params, token=token)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            err_raw = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
            code = str(exc.code)
            msg = err_raw
            try:
                parsed = json.loads(err_raw)
                if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
                    code = str(parsed["error"].get("code", exc.code))
                    msg = str(parsed["error"].get("message", err_raw))
            except Exception:
                pass
            raise MetaGraphError(code, msg) from None
        except Exception as exc:
            raise MetaGraphError("NETWORK", str(exc)) from None

    def get_page_access_token(self, page_id: str) -> str:
        if page_id in self._page_tokens:
            return self._page_tokens[page_id]
        data = self._request("GET", page_id, {"fields": "access_token"})
        tok = str(data.get("access_token") or "").strip()
        if not tok:
            raise MetaGraphError("NO_PAGE_TOKEN", f"Unable to fetch page access_token for page {page_id}")
        self._page_tokens[page_id] = tok
        return tok

    def get_recent_fb_posts(self, page_id: str) -> List[Dict[str, Any]]:
        ptok = self.get_page_access_token(page_id)
        data = self._request(
            "GET",
            f"{page_id}/posts",
            {"fields": "id,message,created_time", "limit": str(DUPLICATE_FETCH_LIMIT)},
            token=ptok,
        )
        return list(data.get("data") or [])

    def publish_fb(self, page_id: str, endpoint: str, params: Dict[str, str]) -> str:
        ptok = self.get_page_access_token(page_id)
        data = self._request("POST", f"{page_id}/{endpoint}", params, token=ptok)
        post_id = str(data.get("post_id") or data.get("id") or "").strip()
        if not post_id:
            raise MetaGraphError("MISSING_ID", "Facebook API response missing post id")
        return post_id

    def get_recent_ig_media(self, ig_business_id: str) -> List[Dict[str, Any]]:
        data = self._request(
            "GET",
            f"{ig_business_id}/media",
            {"fields": "id,caption,timestamp", "limit": str(DUPLICATE_FETCH_LIMIT)},
        )
        return list(data.get("data") or [])

    def create_ig_container(self, ig_business_id: str, image_url: str, caption: str) -> str:
        data = self._request("POST", f"{ig_business_id}/media", {"image_url": image_url, "caption": caption})
        cid = str(data.get("id") or "").strip()
        if not cid:
            raise MetaGraphError("IG_CONTAINER_MISSING_ID", "IG container response missing id")
        return cid

    def get_ig_container_status(self, container_id: str) -> str:
        data = self._request("GET", container_id, {"fields": "status_code"})
        return str(data.get("status_code") or "").upper()

    def publish_ig_container(self, ig_business_id: str, container_id: str) -> str:
        data = self._request("POST", f"{ig_business_id}/media_publish", {"creation_id": container_id})
        mid = str(data.get("id") or "").strip()
        if not mid:
            raise MetaGraphError("IG_PUBLISH_MISSING_ID", "IG media_publish response missing id")
        return mid


def find_recent_duplicate(
    recent_items: List[Dict[str, Any]],
    expected_text: str,
    now_dt: datetime.datetime,
    platform: str,
    window_seconds: int = DUPLICATE_WINDOW_SECONDS,
) -> Optional[str]:
    """Return remote post/media ID if FULL normalized text matches within `window_seconds`."""
    want_text = normalize_for_dedup(expected_text)
    if not want_text:
        return None
    text_key = "message" if platform == "fb" else "caption"
    time_key = "created_time" if platform == "fb" else "timestamp"

    for item in recent_items[:DUPLICATE_FETCH_LIMIT]:
        remote_text = normalize_for_dedup(str(item.get(text_key) or ""))
        if not remote_text or remote_text != want_text:
            continue
        ts_raw = str(item.get(time_key) or "").strip()
        if not ts_raw:
            continue
        try:
            item_dt = parse_iso_dt(ts_raw)
        except Exception:
            continue
        delta = abs((now_dt - item_dt).total_seconds())
        if delta <= window_seconds:
            return str(item.get("id") or "")
    return None


def resolve_published_ig_media_id(
    recent_items: List[Dict[str, Any]],
    expected_caption: str,
) -> str:
    """Resolve actual IG media ID from recent media when an existing container reports PUBLISHED."""
    want = normalize_for_dedup(expected_caption)
    if not want:
        return ""
    for item in recent_items:
        if normalize_for_dedup(str(item.get("caption") or "")) == want:
            mid = str(item.get("id") or "").strip()
            if mid:
                return mid
    return ""


def poll_ig_container_ready(
    client: MetaGraphClient,
    container_id: str,
    max_wait_s: float = IG_POLL_MAX_WAIT_SECONDS,
    poll_interval_s: float = IG_POLL_INTERVAL_SECONDS,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> str:
    """Poll IG container status until FINISHED/PUBLISHED/ERROR/EXPIRED or timeout."""
    waited = 0.0
    status = client.get_ig_container_status(container_id)
    while status == "IN_PROGRESS" and waited < max_wait_s:
        step = min(poll_interval_s, max_wait_s - waited)
        if step > 0:
            sleep_fn(step)
            waited += step
        status = client.get_ig_container_status(container_id)
    return status


def open_db(db_path: pathlib.Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


APPROVAL_VALID_SQL = """
(
    p.approval_type IN ('self_routine', 'approver')
    AND TRIM(p.approved_by) <> ''
    AND TRIM(p.approved_at) <> ''
    AND (
        p.approval_type = 'approver'
        OR (
            p.approval_type = 'self_routine'
            AND p.is_routine = 1
            AND NOT EXISTS (
                SELECT 1 FROM social_audit_logs a
                WHERE a.post_id = p.id AND a.action = 'reject'
            )
        )
    )
)
"""


def check_stale_dispatching(
    conn: sqlite3.Connection,
    now_dt: datetime.datetime,
    stale_seconds: int = STALE_DISPATCHING_SECONDS,
) -> List[Dict[str, Any]]:
    """
    Detect targets stuck in `dispatching` longer than `stale_seconds` (default 15 min).
    Alert-only: NEVER auto-republish or reset to `pending`, because remote publish may have succeeded.
    """
    rows = conn.execute(
        """
        SELECT t.id AS target_id, t.post_id, t.channel_key, t.platform,
               t.last_attempt_at, t.attempt_count, p.title
        FROM social_post_targets t
        JOIN social_posts p ON p.id = t.post_id
        WHERE t.target_status = 'dispatching'
        ORDER BY t.id ASC
        """
    ).fetchall()
    stale: List[Dict[str, Any]] = []
    for r in rows:
        ts_raw = str(r["last_attempt_at"] or "").strip()
        if not ts_raw:
            age_s = stale_seconds + 1
        else:
            try:
                age_s = int((now_dt - parse_iso_dt(ts_raw)).total_seconds())
            except Exception:
                age_s = stale_seconds + 1
        if age_s >= stale_seconds:
            item = dict(r)
            item["stuck_seconds"] = age_s
            stale.append(item)
    return stale


def claim_due_targets(
    conn: sqlite3.Connection,
    now_dt: datetime.datetime,
    rate_limit_backoff_s: int = RATE_LIMIT_BACKOFF_SECONDS,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Atomically claim due `pending` targets in a single `BEGIN IMMEDIATE` transaction.
    - Re-checks W3 approval invariants in SQL; due targets failing approval are marked `failed`
      with `error_code='NOT_APPROVED'` and audited instead of dispatched.
    - Respects rate-limit cooldown (`rate_limit_backoff_s`) when previous error was rate-limited.
    Returns `(claimed_targets, unapproved_failed_results)`.
    """
    now_iso = now_dt.isoformat(timespec="seconds")
    claimed: List[Dict[str, Any]] = []
    rejected_results: List[Dict[str, Any]] = []

    conn.execute("BEGIN IMMEDIATE")
    try:
        rows = conn.execute(
            f"""
            SELECT t.id AS target_id, t.post_id, t.channel_key, t.platform,
                   t.attempt_count, t.remote_container_id, t.remote_post_id, t.idempotency_key,
                   t.last_attempt_at AS prev_last_attempt_at,
                   t.error_code AS prev_error_code,
                   p.title, p.body, p.ig_body_override, p.link_url,
                   p.image_public_url, p.scheduled_at, p.status AS post_status,
                   p.is_routine, p.approval_type, p.approved_by, p.approved_at,
                   CASE WHEN {APPROVAL_VALID_SQL} THEN 1 ELSE 0 END AS is_valid_approval
            FROM social_post_targets t
            JOIN social_posts p ON p.id = t.post_id
            WHERE p.status = 'scheduled'
              AND t.target_status = 'pending'
            ORDER BY p.scheduled_at ASC, t.id ASC
            """
        ).fetchall()

        due_rows = []
        for r in rows:
            try:
                sched_dt = parse_iso_dt(r["scheduled_at"])
            except Exception:
                continue
            if sched_dt <= now_dt:
                due_rows.append(dict(r))

        touched_posts = set()
        for item in due_rows:
            if not item["is_valid_approval"]:
                tid = int(item["target_id"])
                pid = int(item["post_id"])
                msg = "發布前核可複檢未通過（缺核可紀錄、非例行自核或曾被退回後自核）"
                cur = conn.execute(
                    """
                    UPDATE social_post_targets
                    SET target_status = 'failed',
                        error_code = 'NOT_APPROVED',
                        error_message = ?,
                        last_attempt_at = ?
                    WHERE id = ? AND target_status = 'pending'
                    """,
                    (msg, now_iso, tid),
                )
                if cur.rowcount == 1:
                    agg = finalize_post_status(conn, pid, now_iso)
                    write_system_audit(
                        conn,
                        pid,
                        "dispatch_fail",
                        "scheduled",
                        agg,
                        f"{str(item['platform']).upper()} {item['channel_key']} 阻擋發布 [NOT_APPROVED] {msg}",
                        now_iso,
                    )
                    rejected_results.append(
                        {
                            "target_id": tid,
                            "post_id": pid,
                            "status": "failed",
                            "error_code": "NOT_APPROVED",
                            "error_message": msg,
                        }
                    )
                continue

            # Respect cooldown backoff after a rate-limit error
            prev_err = str(item.get("prev_error_code") or "").strip()
            prev_ts = str(item.get("prev_last_attempt_at") or "").strip()
            if is_rate_limit_error(prev_err) and prev_ts and rate_limit_backoff_s > 0:
                try:
                    elapsed = (now_dt - parse_iso_dt(prev_ts)).total_seconds()
                    if 0 <= elapsed < rate_limit_backoff_s:
                        continue
                except Exception:
                    pass

            cur = conn.execute(
                """
                UPDATE social_post_targets
                SET target_status = 'dispatching',
                    attempt_count = attempt_count + 1,
                    last_attempt_at = ?
                WHERE id = ? AND target_status = 'pending'
                """,
                (now_iso, item["target_id"]),
            )
            if cur.rowcount == 1:
                item["attempt_count"] = int(item["attempt_count"]) + 1
                claimed.append(item)
                touched_posts.add(item["post_id"])

        for pid in touched_posts:
            conn.execute(
                "UPDATE social_posts SET status = 'publishing', updated_at = ? WHERE id = ? AND status = 'scheduled'",
                (now_iso, pid),
            )

        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise

    return claimed, rejected_results


def release_unprocessed_targets(
    conn: sqlite3.Connection,
    targets: List[Dict[str, Any]],
    now_iso: str,
    reason: str,
) -> None:
    """Release already-claimed but unprocessed targets back to `pending` without consuming an attempt."""
    if not targets:
        return
    if conn.in_transaction:
        conn.execute("ROLLBACK")
    conn.execute("BEGIN IMMEDIATE")
    try:
        touched_posts = set()
        for item in targets:
            tid = int(item["target_id"])
            pid = int(item["post_id"])
            prev_ts = str(item.get("prev_last_attempt_at") or "")
            conn.execute(
                """
                UPDATE social_post_targets
                SET target_status = 'pending',
                    attempt_count = CASE WHEN attempt_count > 0 THEN attempt_count - 1 ELSE 0 END,
                    last_attempt_at = ?
                WHERE id = ? AND target_status = 'dispatching'
                """,
                (prev_ts, tid),
            )
            touched_posts.add(pid)
        for pid in touched_posts:
            agg = finalize_post_status(conn, pid, now_iso)
            write_system_audit(conn, pid, "dispatch_fail", "publishing", agg, reason, now_iso)
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def finalize_post_status(conn: sqlite3.Connection, post_id: int, now_iso: str) -> str:
    """Recompute aggregate post status from its target rows inside a transaction."""
    statuses = [
        r[0]
        for r in conn.execute("SELECT target_status FROM social_post_targets WHERE post_id = ?", (post_id,)).fetchall()
    ]
    if any(s == "dispatching" for s in statuses):
        new_status = "publishing"
    elif any(s == "pending" for s in statuses):
        new_status = "scheduled"  # Waiting for automatic retry on next tick
    elif all(s == "published" for s in statuses):
        new_status = "published"
    elif any(s == "published" for s in statuses) and any(s == "failed" for s in statuses):
        new_status = "partial_failed"
    elif all(s == "failed" for s in statuses):
        new_status = "failed"
    else:
        new_status = "partial_failed"

    conn.execute("UPDATE social_posts SET status = ?, updated_at = ? WHERE id = ?", (new_status, now_iso, post_id))
    return new_status


def write_system_audit(
    conn: sqlite3.Connection,
    post_id: int,
    action: str,
    from_status: str,
    to_status: str,
    note: str,
    now_iso: str,
) -> None:
    conn.execute(
        """
        INSERT INTO social_audit_logs (post_id, actor_email, actor_role, action, from_status, to_status, note, created_at)
        VALUES (?, 'system@local', 'system', ?, ?, ?, ?, ?)
        """,
        (post_id, action, from_status, to_status, mask_secrets(note), now_iso),
    )


def _mark_target_internal_failed(
    conn: sqlite3.Connection,
    item: Dict[str, Any],
    now_iso: str,
    err_msg: str,
    remote_id: str = "",
) -> bool:
    """Best-effort mark one target failed/INTERNAL so it never stays stranded in dispatching."""
    tid = int(item["target_id"])
    pid = int(item["post_id"])
    ch_key = str(item["channel_key"])
    platform = str(item["platform"])
    safe_msg = mask_secrets(err_msg)
    if remote_id:
        safe_msg = f"{safe_msg} (remote_post_id={remote_id})"
    audit_extra = f"（已取得 remote_post_id={remote_id}，請勿重複人工重試）" if remote_id else "（已標失敗防卡住，請人工確認是否已發出）"
    try:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        conn.execute("BEGIN IMMEDIATE")
        try:
            if remote_id:
                conn.execute(
                    """
                    UPDATE social_post_targets
                    SET target_status = 'failed',
                        remote_post_id = ?,
                        error_code = 'INTERNAL',
                        error_message = ?
                    WHERE id = ?
                    """,
                    (remote_id, safe_msg, tid),
                )
            else:
                conn.execute(
                    """
                    UPDATE social_post_targets
                    SET target_status = 'failed',
                        error_code = 'INTERNAL',
                        error_message = ?
                    WHERE id = ?
                    """,
                    (safe_msg, tid),
                )
            agg = finalize_post_status(conn, pid, now_iso)
            write_system_audit(
                conn,
                pid,
                "dispatch_fail",
                "publishing",
                agg,
                f"{platform.upper()} {ch_key} 非預期例外 [INTERNAL] {safe_msg}{audit_extra}",
                now_iso,
            )
            conn.execute("COMMIT")
            return True
        except Exception:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
            raise
    except Exception as db_exc:
        print(
            mask_secrets(
                f"ALERT: target {tid} (post {pid}) internal error AND DB finalize failed: {type(db_exc).__name__}: {db_exc}"
            ),
            file=sys.stderr,
        )
        return False


def dispatch_single_target(
    conn: sqlite3.Connection,
    client: MetaGraphClient,
    channels_by_key: Dict[str, Dict[str, Any]],
    item: Dict[str, Any],
    now_dt: datetime.datetime,
    unpublished_test_mode: bool,
    *,
    ig_poll_max_wait_s: float = IG_POLL_MAX_WAIT_SECONDS,
    ig_poll_interval_s: float = IG_POLL_INTERVAL_SECONDS,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """Execute Meta Graph API publishing for one already-claimed target and update SQLite."""
    now_iso = now_dt.isoformat(timespec="seconds")
    tid = int(item["target_id"])
    pid = int(item["post_id"])
    ch_key = str(item["channel_key"])
    platform = str(item["platform"])
    attempt = int(item["attempt_count"])
    is_retry = attempt > 1 or bool(str(item.get("prev_last_attempt_at") or "").strip())
    existing_remote_id = str(item.get("remote_post_id") or "").strip()
    remote_id = existing_remote_id

    ch = channels_by_key.get(ch_key)
    try:
        if existing_remote_id:
            # Already published remotely before a previous DB error — finalize directly without calling Graph API
            note = (
                f"{platform.upper()} {ch_key} 已有 remote_post_id={existing_remote_id}（前次遠端已發布、僅寫入失敗），"
                "直接結案標記為已發布、不再呼叫 Graph API"
            )
        elif not ch:
            raise MetaGraphError("UNKNOWN_CHANNEL", f"Channel '{ch_key}' missing from channels.json")

        elif platform == "fb":
            if not ch.get("fb_enabled") or not ch.get("fb_page_id"):
                raise MetaGraphError("FB_DISABLED", f"Channel '{ch_key}' has no enabled fb_page_id")
            page_id = str(ch["fb_page_id"])
            endpoint, params = build_fb_payload(item, unpublished_test_mode)
            expected_text = params.get("caption") if endpoint == "photos" else params.get("message", "")
            dup_id = (
                find_recent_duplicate(client.get_recent_fb_posts(page_id), expected_text or "", now_dt, "fb")
                if is_retry
                else None
            )
            if dup_id:
                remote_id = dup_id
                note = f"FB {ch_key} 重試前偵測 5 分鐘內完整文案相同貼文（{dup_id}），跳過重發"
            else:
                remote_id = client.publish_fb(page_id, endpoint, params)
                note = f"FB {ch_key} 發布成功（endpoint={endpoint}, id={remote_id}, unpublished={unpublished_test_mode}）"

        elif platform == "ig":
            if not ch.get("ig_enabled") or not ch.get("ig_business_id"):
                raise MetaGraphError("IG_DISABLED", f"Channel '{ch_key}' has no enabled ig_business_id")
            ig_id = str(ch["ig_business_id"])
            image_url = str(item.get("image_public_url") or "").strip()
            if not image_url:
                raise MetaGraphError("IG_NO_IMAGE", "IG publish requires image_public_url")
            caption = effective_ig_caption(item)

            dup_id = (
                find_recent_duplicate(client.get_recent_ig_media(ig_id), caption, now_dt, "ig")
                if is_retry
                else None
            )
            if dup_id:
                remote_id = dup_id
                note = f"IG {ch_key} 重試前偵測 5 分鐘內完整文案相同媒體（{dup_id}），跳過重發"
            else:
                container_id = str(item.get("remote_container_id") or "").strip()
                reuse_ready = False
                if container_id:
                    st = poll_ig_container_ready(
                        client,
                        container_id,
                        max_wait_s=ig_poll_max_wait_s,
                        poll_interval_s=ig_poll_interval_s,
                        sleep_fn=sleep_fn,
                    )
                    if st == "PUBLISHED":
                        recent_ig = client.get_recent_ig_media(ig_id)
                        resolved_mid = resolve_published_ig_media_id(recent_ig, caption)
                        remote_id = resolved_mid
                        if resolved_mid:
                            note = f"IG {ch_key} 原 container ({container_id}) 已為 PUBLISHED，對回 media_id={resolved_mid}"
                        else:
                            note = f"IG {ch_key} 原 container ({container_id}) 已為 PUBLISHED，但未於最近媒體對回 media_id（remote_post_id 留空）"
                        reuse_ready = True
                    elif st == "FINISHED":
                        remote_id = client.publish_ig_container(ig_id, container_id)
                        note = f"IG {ch_key} 既有 container ({container_id}) 直接 publish 成功（id={remote_id}）"
                        reuse_ready = True
                    elif st == "IN_PROGRESS":
                        raise MetaGraphError("IG_CONTAINER_IN_PROGRESS", f"IG container {container_id} still IN_PROGRESS")
                    else:
                        container_id = ""  # EXPIRED / ERROR -> create a fresh container

                if not reuse_ready:
                    container_id = client.create_ig_container(ig_id, image_url, caption)
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        conn.execute(
                            "UPDATE social_post_targets SET remote_container_id = ? WHERE id = ?",
                            (container_id, tid),
                        )
                        conn.execute("COMMIT")
                    except Exception:
                        if conn.in_transaction:
                            conn.execute("ROLLBACK")
                        raise
                    st = poll_ig_container_ready(
                        client,
                        container_id,
                        max_wait_s=ig_poll_max_wait_s,
                        poll_interval_s=ig_poll_interval_s,
                        sleep_fn=sleep_fn,
                    )
                    if st == "PUBLISHED":
                        recent_ig = client.get_recent_ig_media(ig_id)
                        remote_id = resolve_published_ig_media_id(recent_ig, caption)
                        note = f"IG {ch_key} container ({container_id}) 狀態已為 PUBLISHED（media_id={remote_id or '未對回'}）"
                    elif st == "FINISHED":
                        remote_id = client.publish_ig_container(ig_id, container_id)
                        note = f"IG {ch_key} 兩階段發布成功（container={container_id}, id={remote_id}）"
                    elif st == "IN_PROGRESS":
                        raise MetaGraphError("IG_CONTAINER_IN_PROGRESS", f"IG container {container_id} still IN_PROGRESS after polling")
                    else:
                        raise MetaGraphError("IG_CONTAINER_ERROR", f"IG container {container_id} status={st or 'UNKNOWN'}")
        else:
            raise MetaGraphError("BAD_PLATFORM", f"Unsupported platform: {platform}")

        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                """
                UPDATE social_post_targets
                SET target_status = 'published',
                    remote_post_id = ?,
                    error_code = '',
                    error_message = '',
                    published_at = ?
                WHERE id = ?
                """,
                (remote_id, now_iso, tid),
            )
            agg = finalize_post_status(conn, pid, now_iso)
            write_system_audit(conn, pid, "dispatch_ok", "publishing", agg, note, now_iso)
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

        return {"target_id": tid, "post_id": pid, "status": "published", "remote_post_id": remote_id}

    except MetaGraphError as exc:
        err_code = exc.code
        err_msg = mask_secrets(exc.masked_message)
        fatal_auth = is_fatal_auth_error(err_code)
        rate_limited = is_rate_limit_error(err_code)
        ig_not_ready = is_ig_not_ready_error(err_code)

        if fatal_auth or rate_limited or ig_not_ready:
            # Release back to pending WITHOUT consuming a retry attempt
            next_target_status = "pending"
            decrement_attempt = True
            restore_prev_ts = fatal_auth
        else:
            next_target_status = "pending" if attempt < MAX_ATTEMPTS else "failed"
            decrement_attempt = False
            restore_prev_ts = False

        if conn.in_transaction:
            conn.execute("ROLLBACK")
        conn.execute("BEGIN IMMEDIATE")
        try:
            if decrement_attempt:
                if restore_prev_ts:
                    conn.execute(
                        """
                        UPDATE social_post_targets
                        SET target_status = 'pending',
                            attempt_count = CASE WHEN attempt_count > 0 THEN attempt_count - 1 ELSE 0 END,
                            last_attempt_at = ?,
                            error_code = ?,
                            error_message = ?
                        WHERE id = ?
                        """,
                        (str(item.get("prev_last_attempt_at") or ""), err_code, err_msg, tid),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE social_post_targets
                        SET target_status = 'pending',
                            attempt_count = CASE WHEN attempt_count > 0 THEN attempt_count - 1 ELSE 0 END,
                            error_code = ?,
                            error_message = ?
                        WHERE id = ?
                        """,
                        (err_code, err_msg, tid),
                    )
            else:
                conn.execute(
                    """
                    UPDATE social_post_targets
                    SET target_status = ?,
                        error_code = ?,
                        error_message = ?
                    WHERE id = ?
                    """,
                    (next_target_status, err_code, err_msg, tid),
                )
            agg = finalize_post_status(conn, pid, now_iso)
            if fatal_auth:
                retry_note = "（致命權杖／權限錯誤，已中止本班並退回待發、不消耗重試次數）"
            elif rate_limited:
                retry_note = f"（Meta 限流退避 {RATE_LIMIT_BACKOFF_SECONDS // 60} 分鐘，不消耗重試次數）"
            elif ig_not_ready:
                retry_note = "（IG 媒體處理中，下班續查原 container、不消耗重試次數）"
            elif next_target_status == "pending":
                retry_note = f"（第 {attempt}/{MAX_ATTEMPTS} 次，下一次排程自動重試）"
            else:
                retry_note = f"（已達重試上限 {MAX_ATTEMPTS} 次）"

            write_system_audit(
                conn,
                pid,
                "dispatch_fail",
                "publishing",
                agg,
                f"{platform.upper()} {ch_key} 失敗 [{err_code}] {err_msg} {retry_note}",
                now_iso,
            )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

        result: Dict[str, Any] = {
            "target_id": tid,
            "post_id": pid,
            "status": next_target_status,
            "error_code": err_code,
            "error_message": err_msg,
        }
        if fatal_auth:
            result["fatal_auth"] = True
        if rate_limited:
            result["rate_limited"] = True
        if ig_not_ready:
            result["ig_not_ready"] = True
        return result

    except Exception as exc:
        err_msg = mask_secrets(f"{type(exc).__name__}: {exc}")
        marked = _mark_target_internal_failed(conn, item, now_iso, err_msg, remote_id=remote_id)
        out: Dict[str, Any] = {
            "target_id": tid,
            "post_id": pid,
            "status": "failed",
            "error_code": "INTERNAL",
            "error_message": f"{err_msg} (remote_post_id={remote_id})" if remote_id else err_msg,
        }
        if remote_id:
            out["remote_post_id"] = remote_id
        if not marked:
            out["db_error"] = True
        return out


def run_dispatch(
    db_path: pathlib.Path,
    channels_by_key: Dict[str, Dict[str, Any]],
    client: Optional[MetaGraphClient],
    now_dt: datetime.datetime,
    unpublished_test_mode: bool = True,
    dry_run: bool = False,
    *,
    ig_poll_max_wait_s: float = IG_POLL_MAX_WAIT_SECONDS,
    ig_poll_interval_s: float = IG_POLL_INTERVAL_SECONDS,
    sleep_fn: Callable[[float], None] = time.sleep,
    rate_limit_backoff_s: int = RATE_LIMIT_BACKOFF_SECONDS,
    stale_dispatching_s: int = STALE_DISPATCHING_SECONDS,
) -> Dict[str, Any]:
    conn = open_db(db_path)
    try:
        alerts: List[str] = []
        stale_dispatching = check_stale_dispatching(conn, now_dt, stale_seconds=stale_dispatching_s)
        for st in stale_dispatching:
            alert_msg = (
                f"ALERT: target #{st['target_id']} (post #{st['post_id']} {st['channel_key']}/{st['platform']}) "
                f"stuck in dispatching for {st['stuck_seconds']}s (manual inspection required; not auto-republished)"
            )
            alerts.append(alert_msg)
            print(alert_msg, file=sys.stderr)

        if dry_run:
            rows = conn.execute(
                f"""
                SELECT t.id AS target_id, t.post_id, t.channel_key, t.platform, p.title, p.scheduled_at
                FROM social_post_targets t
                JOIN social_posts p ON p.id = t.post_id
                WHERE p.status = 'scheduled'
                  AND t.target_status = 'pending'
                  AND {APPROVAL_VALID_SQL}
                ORDER BY p.scheduled_at ASC, t.id ASC
                """
            ).fetchall()
            due = []
            for r in rows:
                try:
                    sched_dt = parse_iso_dt(r["scheduled_at"])
                except Exception:
                    bad_msg = f"ALERT: target #{r['target_id']} (post #{r['post_id']}) has unparseable scheduled_at={r['scheduled_at']!r}"
                    alerts.append(bad_msg)
                    print(bad_msg, file=sys.stderr)
                    continue
                if sched_dt <= now_dt:
                    due.append(dict(r))
            return {
                "dry_run": True,
                "due_count": len(due),
                "due": due,
                "results": [],
                "stale_dispatching": stale_dispatching,
                "alerts": alerts,
                "fatal_error": False,
                "internal_error": False,
            }

        if client is None:
            raise RuntimeError("MetaGraphClient is required when dry_run=False")

        now_iso = now_dt.isoformat(timespec="seconds")
        claimed, rejected_unapproved = claim_due_targets(conn, now_dt, rate_limit_backoff_s=rate_limit_backoff_s)
        results: List[Dict[str, Any]] = list(rejected_unapproved)
        fatal_error = False
        internal_error = False

        for idx, item in enumerate(claimed):
            remaining = claimed[idx + 1 :]
            try:
                res = dispatch_single_target(
                    conn,
                    client,
                    channels_by_key,
                    item,
                    now_dt,
                    unpublished_test_mode,
                    ig_poll_max_wait_s=ig_poll_max_wait_s,
                    ig_poll_interval_s=ig_poll_interval_s,
                    sleep_fn=sleep_fn,
                )
            except Exception as loop_exc:
                internal_error = True
                err_msg = mask_secrets(f"{type(loop_exc).__name__}: {loop_exc}")
                alert_msg = mask_secrets(
                    f"ALERT: target #{item['target_id']} (post #{item['post_id']}) dispatch/DB error: {err_msg} "
                    f"— marking target failed/INTERNAL and releasing {len(remaining)} remaining target(s)"
                )
                alerts.append(alert_msg)
                print(alert_msg, file=sys.stderr)
                _mark_target_internal_failed(conn, item, now_iso, err_msg)
                results.append(
                    {
                        "target_id": int(item["target_id"]),
                        "post_id": int(item["post_id"]),
                        "status": "failed",
                        "error_code": "INTERNAL",
                        "error_message": err_msg,
                    }
                )
                if remaining:
                    try:
                        release_unprocessed_targets(
                            conn,
                            remaining,
                            now_iso,
                            f"因前序目標發生系統／資料庫錯誤 [INTERNAL]，本目標退回待發且不消耗重試次數",
                        )
                    except Exception as rel_exc:
                        rel_alert = mask_secrets(
                            f"ALERT: failed to release {len(remaining)} remaining target(s) after internal error: "
                            f"{type(rel_exc).__name__}: {rel_exc}"
                        )
                        alerts.append(rel_alert)
                        print(rel_alert, file=sys.stderr)
                break

            results.append(res)
            if res.get("db_error"):
                internal_error = True
                alert_msg = mask_secrets(
                    f"ALERT: target #{item['target_id']} (post #{item['post_id']}) DB error while recording failure — "
                    f"releasing {len(remaining)} remaining target(s)"
                )
                alerts.append(alert_msg)
                print(alert_msg, file=sys.stderr)
                if remaining:
                    try:
                        release_unprocessed_targets(
                            conn,
                            remaining,
                            now_iso,
                            "因前序目標寫入失敗狀態時資料庫異常，本目標退回待發且不消耗重試次數",
                        )
                    except Exception as rel_exc:
                        rel_alert = mask_secrets(
                            f"ALERT: failed to release {len(remaining)} remaining target(s) after DB error: "
                            f"{type(rel_exc).__name__}: {rel_exc}"
                        )
                        alerts.append(rel_alert)
                        print(rel_alert, file=sys.stderr)
                break

            if res.get("fatal_auth"):
                fatal_error = True
                alert_msg = mask_secrets(
                    f"ALERT: Meta Graph fatal auth/permission error [{res.get('error_code')}] "
                    f"{res.get('error_message')} — aborting dispatch tick and releasing {len(remaining)} remaining target(s)"
                )
                alerts.append(alert_msg)
                print(alert_msg, file=sys.stderr)
                try:
                    release_unprocessed_targets(
                        conn,
                        remaining,
                        now_iso,
                        f"因前序目標發生致命權杖／權限錯誤 [{res.get('error_code')}]，本目標退回待發且不消耗重試次數",
                    )
                except Exception as rel_exc:
                    internal_error = True
                    rel_alert = mask_secrets(
                        f"ALERT: failed to release {len(remaining)} remaining target(s) after fatal auth error: "
                        f"{type(rel_exc).__name__}: {rel_exc}"
                    )
                    alerts.append(rel_alert)
                    print(rel_alert, file=sys.stderr)
                break

        return {
            "dry_run": False,
            "claimed_count": len(claimed),
            "rejected_unapproved_count": len(rejected_unapproved),
            "results": results,
            "stale_dispatching": stale_dispatching,
            "alerts": alerts,
            "fatal_error": fatal_error,
            "internal_error": internal_error,
        }
    finally:
        conn.close()


def load_channels_map(
    repo_root: pathlib.Path,
    dotenv: Dict[str, str],
    *,
    allow_example_fallback: bool = False,
) -> Dict[str, Dict[str, Any]]:
    cfg_dir = get_env("SOCIAL_CONFIG_DIR", "", dotenv).strip()
    if cfg_dir:
        ch_path = pathlib.Path(cfg_dir) / "channels.json"
        if not ch_path.is_file():
            raise RuntimeError(f"Missing channels.json in SOCIAL_CONFIG_DIR: {ch_path}")
    else:
        local = repo_root / "config" / "local" / "channels.json"
        if local.is_file():
            ch_path = local
        elif allow_example_fallback:
            ch_path = repo_root / "config" / "channels.example.json"
        else:
            raise RuntimeError(
                "Missing production channels.json (set SOCIAL_CONFIG_DIR or create config/local/channels.json); "
                "refusing to fall back to channels.example.json outside --dry-run"
            )
    raw = json.loads(ch_path.read_text(encoding="utf-8"))
    if raw.get("schema_version") != 1:
        raise RuntimeError(f"Incompatible channels.json schema_version in {ch_path}")
    return {c["key"]: c for c in raw.get("channels", [])}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Social Scheduler direct Meta Graph API dispatcher")
    parser.add_argument("--dry-run", action="store_true", help="List due targets without claiming locks or calling Meta API")
    parser.add_argument("--now", default="", help="Override current ISO 8601 timestamp (for testing)")
    args = parser.parse_args(argv)

    repo_root = pathlib.Path(__file__).resolve().parent.parent
    dotenv = parse_dotenv(repo_root / ".env")
    state_dir = pathlib.Path(get_env("SOCIAL_STATE_DIR", str(repo_root / "state"), dotenv))
    db_path = state_dir / "social.sqlite"
    if not db_path.is_file():
        print(json.dumps({"ok": True, "skipped": "database not initialized yet"}, ensure_ascii=False))
        return 0

    now_dt = parse_iso_dt(args.now) if args.now else datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))
    try:
        channels_by_key = load_channels_map(repo_root, dotenv, allow_example_fallback=args.dry_run)
    except Exception as cfg_exc:
        print(json.dumps({"ok": False, "error": str(cfg_exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    unpublished = get_env("META_FB_UNPUBLISHED_TEST_MODE", "true", dotenv).strip().lower() not in ("0", "false", "no")

    client = None
    if not args.dry_run:
        token_file = pathlib.Path(get_env("META_SYSTEM_USER_TOKEN_FILE", "", dotenv).strip())
        perm_err = validate_token_file_permissions(token_file)
        if perm_err:
            print(json.dumps({"ok": False, "error": perm_err}, ensure_ascii=False), file=sys.stderr)
            return 2
        token = token_file.read_text(encoding="utf-8").strip()
        if not token:
            print(json.dumps({"ok": False, "error": "META_SYSTEM_USER_TOKEN_FILE is empty"}, ensure_ascii=False), file=sys.stderr)
            return 2
        api_ver = get_env("META_GRAPH_API_VERSION", "v20.0", dotenv)
        client = MetaGraphClient(api_ver, token)

    summary = run_dispatch(db_path, channels_by_key, client, now_dt, unpublished_test_mode=unpublished, dry_run=args.dry_run)
    ok = not summary.get("fatal_error") and not summary.get("stale_dispatching") and not summary.get("internal_error")
    print(json.dumps({"ok": ok, **summary}, ensure_ascii=False))
    if summary.get("fatal_error"):
        return 3
    if summary.get("internal_error"):
        return 5
    if summary.get("stale_dispatching"):
        return 4
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
