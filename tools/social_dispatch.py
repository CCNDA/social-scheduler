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

FATAL_AUTH_ERROR_CODES = {"190", "10", "102", "401", "403", "DISCORD_WEBHOOK_NOT_FOUND"}
RATE_LIMIT_ERROR_CODES = {"4", "17", "32", "613", "429"}
IG_NOT_READY_ERROR_CODES = {"9007", "IG_CONTAINER_IN_PROGRESS", "THREADS_CONTAINER_IN_PROGRESS"}

TOKEN_EXPIRY_WARN_DAYS = (14, 7, 3)


def is_fatal_auth_error(code: str) -> bool:
    c = str(code or "").strip()
    if c in FATAL_AUTH_ERROR_CODES:
        return True
    return c.isdigit() and 200 <= int(c) <= 299


def is_rate_limit_error(code: str) -> bool:
    return str(code or "").strip() in RATE_LIMIT_ERROR_CODES


def is_ig_not_ready_error(code: str) -> bool:
    return str(code or "").strip() in IG_NOT_READY_ERROR_CODES


def sanitize_remote_post_url(url: str) -> str:
    """Allow only clean http(s) URLs with valid host and no whitespace/control chars."""
    s = str(url or "").strip()
    if not s or len(s) > 2048:
        return ""
    if re.search(r"[\x00-\x1f\x7f\s]", s):
        return ""
    parsed = urllib.parse.urlparse(s)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return ""
    return s


def mask_secrets(text: str) -> str:
    """Redact Meta/Threads/Telegram/Discord credentials, Bearer headers, and long tokens."""
    if not text:
        return ""
    out = re.sub(
        r"https?://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/api/webhooks/\d+/[^\s&\"'<>?]+",
        "https://discord.com/api/webhooks/***REDACTED***",
        text,
        flags=re.IGNORECASE,
    )
    out = re.sub(
        r"\bbot\d{5,}:[A-Za-z0-9_-]{20,}\b",
        "bot***REDACTED_TG_TOKEN***",
        out,
    )
    out = re.sub(
        r"\b\d{6,}:[A-Za-z0-9_-]{25,}\b",
        "***REDACTED_TG_TOKEN***",
        out,
    )
    out = re.sub(
        r"(access_token)\s*=\s*([^\s&\"'<>]+)",
        r"\1=***REDACTED***",
        out,
        flags=re.IGNORECASE,
    )
    out = re.sub(
        r"(token|secret|authorization)([=:\s]+)(?:Bearer\s+)?([^\s&\"'<>]{20,})",
        r"\1\2***REDACTED***",
        out,
        flags=re.IGNORECASE,
    )
    out = re.sub(r"\bBearer\s+(?!\*\*\*REDACTED\*\*\*)[^\s&\"'<>]+", "Bearer ***REDACTED***", out, flags=re.IGNORECASE)
    out = re.sub(r"\bTHAA[A-Za-z0-9_-]{16,}\b", "***REDACTED_THREADS_TOKEN***", out)
    out = re.sub(r"\bEAA[A-Za-z0-9_-]{16,}\b", "***REDACTED_META_TOKEN***", out)
    out = re.sub(r"\b[A-Za-z0-9_-]{48,}\b", "***REDACTED_LONG_TOKEN***", out)
    return out


def validate_token_file_permissions(
    token_file: pathlib.Path,
    *,
    stat_result: Optional[os.stat_result] = None,
    current_uid: Optional[int] = None,
    force_posix_check: bool = False,
    label: str = "META_SYSTEM_USER_TOKEN_FILE",
) -> Optional[str]:
    """
    Validate token file exists and (on POSIX) is chmod 600/400 (mode & 0o077 == 0)
    and owned by the executing user. Returns an error message string, or None if valid.
    """
    if stat_result is None:
        if not token_file.is_file():
            return f"{label} not found"
        if os.name == "nt" and not force_posix_check:
            return None
        stat_result = token_file.stat()
    elif os.name == "nt" and not force_posix_check:
        return None

    if (stat_result.st_mode & 0o077) != 0:
        return f"{label} permissions too open ({oct(stat_result.st_mode & 0o777)}); require chmod 600"

    if current_uid is None:
        getuid = getattr(os, "getuid", None)
        if callable(getuid):
            current_uid = getuid()
    if current_uid is not None and stat_result.st_uid != current_uid:
        return f"{label} owner uid mismatch (file uid={stat_result.st_uid}, process uid={current_uid})"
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


def compose_text_with_link(post: Dict[str, Any]) -> str:
    body = (post.get("body") or "").strip()
    link_url = (post.get("link_url") or "").strip()
    if link_url and link_url not in body:
        return f"{body}\n\n{link_url}" if body else link_url
    return body


def count_distinct_urls(text: str) -> int:
    urls = set()
    for raw in re.findall(r"https?://[^\s<>\"')\]]+", text or "", flags=re.IGNORECASE):
        clean = raw.rstrip(".,;:!?。，；：！？").lower()
        if clean:
            urls.add(clean)
    return len(urls)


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

    def get_fb_post_permalink(self, page_id: str, post_id: str) -> str:
        try:
            ptok = self.get_page_access_token(page_id)
            data = self._request("GET", post_id, {"fields": "permalink_url"}, token=ptok)
            url = sanitize_remote_post_url(str(data.get("permalink_url") or ""))
            if url:
                return url
        except Exception:
            pass
        return sanitize_remote_post_url(f"https://www.facebook.com/{post_id}") if post_id else ""

    def get_ig_media_permalink(self, media_id: str) -> str:
        if not media_id:
            return ""
        try:
            data = self._request("GET", media_id, {"fields": "permalink"})
            return sanitize_remote_post_url(str(data.get("permalink") or ""))
        except Exception:
            return ""


class ThreadsGraphClient:
    """Zero-dependency Threads Graph API v1.0 HTTP client (Bearer auth only)."""

    def __init__(self, access_token: str, api_version: str = "v1.0", timeout: int = 30):
        self.base_url = f"https://graph.threads.net/{api_version.strip('/')}"
        self.access_token = access_token.strip()
        self.timeout = timeout

    def _build_request(self, method: str, path: str, params: Optional[Dict[str, str]] = None) -> urllib.request.Request:
        q = dict(params or {})
        url = f"{self.base_url}/{path.lstrip('/')}"
        data = None
        if method.upper() == "GET":
            if q:
                url = url + "?" + urllib.parse.urlencode(q)
        else:
            data = urllib.parse.urlencode(q).encode("utf-8")
        headers = {"Authorization": f"Bearer {self.access_token}"}
        return urllib.request.Request(url, data=data, headers=headers, method=method.upper())

    def _request(self, method: str, path: str, params: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        req = self._build_request(method, path, params=params)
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

    def get_recent_threads(self, threads_user_id: str) -> List[Dict[str, Any]]:
        data = self._request(
            "GET",
            f"{threads_user_id}/threads",
            {"fields": "id,text,timestamp,permalink", "limit": str(DUPLICATE_FETCH_LIMIT)},
        )
        return list(data.get("data") or [])

    def create_threads_container(self, threads_user_id: str, text: str, image_url: str = "") -> str:
        params: Dict[str, str] = {"text": text}
        if image_url:
            params["media_type"] = "IMAGE"
            params["image_url"] = image_url
        else:
            params["media_type"] = "TEXT"
        data = self._request("POST", f"{threads_user_id}/threads", params)
        cid = str(data.get("id") or "").strip()
        if not cid:
            raise MetaGraphError("THREADS_CONTAINER_MISSING_ID", "Threads container response missing id")
        return cid

    def get_threads_container_status(self, container_id: str) -> str:
        data = self._request("GET", container_id, {"fields": "status"})
        return str(data.get("status") or "").upper()

    def publish_threads_container(self, threads_user_id: str, container_id: str) -> str:
        data = self._request("POST", f"{threads_user_id}/threads_publish", {"creation_id": container_id})
        mid = str(data.get("id") or "").strip()
        if not mid:
            raise MetaGraphError("THREADS_PUBLISH_MISSING_ID", "Threads publish response missing id")
        return mid

    def get_threads_permalink(self, media_id: str) -> str:
        if not media_id:
            return ""
        try:
            data = self._request("GET", media_id, {"fields": "permalink"})
            return sanitize_remote_post_url(str(data.get("permalink") or ""))
        except Exception:
            return ""


class TelegramBotClient:
    """Zero-dependency Telegram Bot API client for channel publishing & URL readback."""

    def __init__(self, bot_token: str, timeout: int = 30):
        self.bot_token = bot_token.strip()
        self.timeout = timeout

    def _call(self, method_name: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        url = f"https://api.telegram.org/bot{self.bot_token}/{method_name}"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                data = json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            err_raw = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
            code = str(exc.code)
            msg = err_raw
            try:
                parsed = json.loads(err_raw)
                if isinstance(parsed, dict):
                    code = str(parsed.get("error_code", exc.code))
                    msg = str(parsed.get("description", err_raw))
            except Exception:
                pass
            raise MetaGraphError(code, msg) from None
        except Exception as exc:
            raise MetaGraphError("NETWORK", str(exc)) from None

        if not data.get("ok"):
            raise MetaGraphError(str(data.get("error_code") or "TG_ERROR"), str(data.get("description") or "Telegram API error"))
        return data

    def publish_telegram(
        self,
        chat_id: str,
        text: str,
        image_url: str = "",
        public_username: str = "",
    ) -> Tuple[str, str]:
        if image_url:
            res = self._call("sendPhoto", {"chat_id": chat_id, "photo": image_url, "caption": text})
        else:
            res = self._call("sendMessage", {"chat_id": chat_id, "text": text})
        msg = res.get("result") or {}
        mid = str(msg.get("message_id") or "").strip()
        if not mid:
            raise MetaGraphError("TG_MISSING_ID", "Telegram API response missing message_id")
        chat = msg.get("chat") or {}
        uname = str(chat.get("username") or public_username or "").lstrip("@").strip()
        if not uname and str(chat_id).startswith("@"):
            uname = str(chat_id).lstrip("@").strip()
        url = ""
        if uname:
            url = sanitize_remote_post_url(f"https://t.me/{uname}/{mid}")
        else:
            cid_str = str(chat.get("id") or chat_id or "").strip()
            if cid_str.startswith("-100") and cid_str[4:].isdigit():
                url = sanitize_remote_post_url(f"https://t.me/c/{cid_str[4:]}/{mid}")
        return mid, url


class DiscordWebhookClient:
    """Zero-dependency Discord Webhook publishing client with message readback verification."""

    def __init__(self, webhook_url: str, timeout: int = 30):
        self.webhook_url = webhook_url.strip().split("?", 1)[0].rstrip("/")
        self.timeout = timeout

    def _download_image(self, image_url: str) -> Tuple[bytes, str]:
        req = urllib.request.Request(image_url, headers={"User-Agent": "facebookexternalhit/1.1"})
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            content = resp.read()
        fname = os.path.basename(urllib.parse.urlparse(image_url).path) or "image.jpg"
        if not fname.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
            fname = "image.jpg"
        return content, fname

    def _request_json(self, method: str, url: str, data: Optional[bytes] = None, content_type: str = "application/json") -> Dict[str, Any]:
        headers = {"User-Agent": "SocialScheduler/0.6"}
        if data is not None:
            headers["Content-Type"] = content_type
        req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            err_raw = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
            code = "DISCORD_WEBHOOK_NOT_FOUND" if exc.code == 404 else str(exc.code)
            raise MetaGraphError(code, err_raw) from None
        except Exception as exc:
            raise MetaGraphError("NETWORK", str(exc)) from None

    def verify_discord_message(self, message_id: str) -> Dict[str, Any]:
        return self._request_json("GET", f"{self.webhook_url}/messages/{urllib.parse.quote(message_id, safe='')}")

    def publish_discord(
        self,
        text: str,
        image_url: str = "",
        guild_id: str = "",
        channel_id: str = "",
    ) -> Tuple[str, str]:
        post_url = f"{self.webhook_url}?wait=true"
        if image_url:
            img_bytes, fname = self._download_image(image_url)
            boundary = f"----SocialScheduler{int(time.time() * 1000)}"
            payload_json = json.dumps({"content": text}, ensure_ascii=False).encode("utf-8")
            parts = [
                f"--{boundary}\r\n".encode("ascii"),
                b'Content-Disposition: form-data; name="payload_json"\r\n',
                b"Content-Type: application/json; charset=utf-8\r\n\r\n",
                payload_json,
                b"\r\n",
                f"--{boundary}\r\n".encode("ascii"),
                f'Content-Disposition: form-data; name="files[0]"; filename="{fname}"\r\n'.encode("utf-8"),
                b"Content-Type: image/jpeg\r\n\r\n",
                img_bytes,
                b"\r\n",
                f"--{boundary}--\r\n".encode("ascii"),
            ]
            res = self._request_json("POST", post_url, data=b"".join(parts), content_type=f"multipart/form-data; boundary={boundary}")
        else:
            body = json.dumps({"content": text}, ensure_ascii=False).encode("utf-8")
            res = self._request_json("POST", post_url, data=body, content_type="application/json; charset=utf-8")

        msg_id = str(res.get("id") or "").strip()
        if not msg_id:
            raise MetaGraphError("DISCORD_MISSING_ID", "Discord webhook response missing message id")
        resolved_ch_id = str(res.get("channel_id") or channel_id or "").strip()
        # Read back message via webhook GET to confirm persistence
        try:
            verified = self.verify_discord_message(msg_id)
            if verified.get("channel_id"):
                resolved_ch_id = str(verified["channel_id"]).strip()
        except Exception:
            pass
        resolved_guild = str(guild_id or "").strip()
        url = ""
        if resolved_guild and resolved_ch_id:
            url = sanitize_remote_post_url(f"https://discord.com/channels/{resolved_guild}/{resolved_ch_id}/{msg_id}")
        return msg_id, url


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
    if platform == "fb":
        text_key, time_key = "message", "created_time"
    elif platform == "threads":
        text_key, time_key = "text", "timestamp"
    else:
        text_key, time_key = "caption", "timestamp"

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


def poll_threads_container_ready(
    client: ThreadsGraphClient,
    container_id: str,
    max_wait_s: float = IG_POLL_MAX_WAIT_SECONDS,
    poll_interval_s: float = IG_POLL_INTERVAL_SECONDS,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> str:
    """Poll Threads container status until FINISHED/PUBLISHED/ERROR/EXPIRED or timeout."""
    waited = 0.0
    status = client.get_threads_container_status(container_id)
    while status == "IN_PROGRESS" and waited < max_wait_s:
        step = min(poll_interval_s, max_wait_s - waited)
        if step > 0:
            sleep_fn(step)
            waited += step
        status = client.get_threads_container_status(container_id)
    return status


def ensure_targets_schema(conn: sqlite3.Connection) -> None:
    """Idempotently migrate v0.5.1 social_post_targets table to add remote_post_url & 5 platforms."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='social_post_targets'"
    ).fetchone()
    if not row or not row[0]:
        return
    table_sql = str(row[0])
    cols = {r[1] for r in conn.execute("PRAGMA table_info(social_post_targets)").fetchall()}
    has_url = "remote_post_url" in cols
    has_all_plats = all(f"'{p}'" in table_sql for p in ("threads", "telegram", "discord"))
    if has_url and has_all_plats:
        return
    url_select = "remote_post_url" if has_url else "'' AS remote_post_url"
    conn.execute("PRAGMA foreign_keys = OFF;")
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            CREATE TABLE social_post_targets_new (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                post_id             INTEGER NOT NULL REFERENCES social_posts(id) ON DELETE CASCADE,
                channel_key         TEXT    NOT NULL,
                platform            TEXT    NOT NULL CHECK (platform IN ('fb', 'ig', 'threads', 'telegram', 'discord')),
                target_status       TEXT    NOT NULL CHECK (target_status IN (
                                        'pending', 'dispatching', 'published', 'failed', 'cancelled'
                                    )),
                idempotency_key     TEXT    NOT NULL UNIQUE,
                attempt_count       INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
                remote_container_id TEXT    NOT NULL DEFAULT '',
                remote_post_id      TEXT    NOT NULL DEFAULT '',
                remote_post_url     TEXT    NOT NULL DEFAULT '',
                error_code          TEXT    NOT NULL DEFAULT '',
                error_message       TEXT    NOT NULL DEFAULT '',
                published_at        TEXT    NOT NULL DEFAULT '',
                last_attempt_at     TEXT    NOT NULL DEFAULT ''
            )
            """
        )
        conn.execute(
            f"""
            INSERT INTO social_post_targets_new (
                id, post_id, channel_key, platform, target_status, idempotency_key,
                attempt_count, remote_container_id, remote_post_id, remote_post_url,
                error_code, error_message, published_at, last_attempt_at
            )
            SELECT
                id, post_id, channel_key, platform, target_status, idempotency_key,
                attempt_count, remote_container_id, remote_post_id, {url_select},
                error_code, error_message, published_at, last_attempt_at
            FROM social_post_targets
            """
        )
        conn.execute("DROP TABLE social_post_targets")
        conn.execute("ALTER TABLE social_post_targets_new RENAME TO social_post_targets")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_social_post_targets_post_status ON social_post_targets (post_id, target_status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_social_post_targets_status ON social_post_targets (target_status)")
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON;")


def open_db(db_path: pathlib.Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.execute("PRAGMA foreign_keys = ON;")
    ensure_targets_schema(conn)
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
                   t.attempt_count, t.remote_container_id, t.remote_post_id, t.remote_post_url, t.idempotency_key,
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
    client: Optional[MetaGraphClient],
    channels_by_key: Dict[str, Dict[str, Any]],
    item: Dict[str, Any],
    now_dt: datetime.datetime,
    unpublished_test_mode: bool,
    *,
    ig_poll_max_wait_s: float = IG_POLL_MAX_WAIT_SECONDS,
    ig_poll_interval_s: float = IG_POLL_INTERVAL_SECONDS,
    sleep_fn: Callable[[float], None] = time.sleep,
    threads_client: Optional[ThreadsGraphClient] = None,
    telegram_client: Optional[TelegramBotClient] = None,
    discord_client: Optional[DiscordWebhookClient] = None,
) -> Dict[str, Any]:
    """Execute direct API publishing for one already-claimed target (FB/IG/Threads/TG/Discord) and update SQLite."""
    now_iso = now_dt.isoformat(timespec="seconds")
    tid = int(item["target_id"])
    pid = int(item["post_id"])
    ch_key = str(item["channel_key"])
    platform = str(item["platform"])
    attempt = int(item["attempt_count"])
    is_retry = attempt > 1 or bool(str(item.get("prev_last_attempt_at") or "").strip())
    existing_remote_id = str(item.get("remote_post_id") or "").strip()
    remote_id = existing_remote_id
    remote_url = sanitize_remote_post_url(str(item.get("remote_post_url") or ""))

    ch = channels_by_key.get(ch_key)
    try:
        if existing_remote_id:
            # Already published remotely before a previous DB error — finalize directly without calling API again
            note = (
                f"{platform.upper()} {ch_key} 已有 remote_post_id={existing_remote_id}（前次遠端已發布、僅寫入失敗），"
                "直接結案標記為已發布、不再呼叫遠端 API"
            )
        elif not ch:
            raise MetaGraphError("UNKNOWN_CHANNEL", f"Channel '{ch_key}' missing from channels.json")

        elif platform == "fb":
            if client is None:
                raise MetaGraphError("META_CLIENT_UNCONFIGURED", "Meta Graph client is not configured")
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
                remote_url = client.get_fb_post_permalink(page_id, remote_id)
                note = f"FB {ch_key} 重試前偵測 5 分鐘內完整文案相同貼文（{dup_id}），跳過重發"
            else:
                remote_id = client.publish_fb(page_id, endpoint, params)
                remote_url = client.get_fb_post_permalink(page_id, remote_id)
                note = f"FB {ch_key} 發布成功（endpoint={endpoint}, id={remote_id}, unpublished={unpublished_test_mode}）"

        elif platform == "ig":
            if client is None:
                raise MetaGraphError("META_CLIENT_UNCONFIGURED", "Meta Graph client is not configured")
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
                remote_url = client.get_ig_media_permalink(remote_id)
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
                        remote_url = client.get_ig_media_permalink(remote_id)
                        if resolved_mid:
                            note = f"IG {ch_key} 原 container ({container_id}) 已為 PUBLISHED，對回 media_id={resolved_mid}"
                        else:
                            note = f"IG {ch_key} 原 container ({container_id}) 已為 PUBLISHED，但未於最近媒體對回 media_id（remote_post_id 留空）"
                        reuse_ready = True
                    elif st == "FINISHED":
                        remote_id = client.publish_ig_container(ig_id, container_id)
                        remote_url = client.get_ig_media_permalink(remote_id)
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
                        remote_url = client.get_ig_media_permalink(remote_id)
                        note = f"IG {ch_key} container ({container_id}) 狀態已為 PUBLISHED（media_id={remote_id or '未對回'}）"
                    elif st == "FINISHED":
                        remote_id = client.publish_ig_container(ig_id, container_id)
                        remote_url = client.get_ig_media_permalink(remote_id)
                        note = f"IG {ch_key} 兩階段發布成功（container={container_id}, id={remote_id}）"
                    elif st == "IN_PROGRESS":
                        raise MetaGraphError("IG_CONTAINER_IN_PROGRESS", f"IG container {container_id} still IN_PROGRESS after polling")
                    else:
                        raise MetaGraphError("IG_CONTAINER_ERROR", f"IG container {container_id} status={st or 'UNKNOWN'}")

        elif platform == "threads":
            if threads_client is None:
                raise MetaGraphError("THREADS_CLIENT_UNCONFIGURED", "Threads API client is not configured (set THREADS_ACCESS_TOKEN_FILE)")
            if not ch.get("threads_enabled") or not ch.get("threads_user_id"):
                raise MetaGraphError("THREADS_DISABLED", f"Channel '{ch_key}' has no enabled threads_user_id")
            th_uid = str(ch["threads_user_id"])
            text = compose_text_with_link(item)
            if len(text) > 500:
                raise MetaGraphError("THREADS_TEXT_TOO_LONG", f"Threads text exceeds 500 chars ({len(text)})")
            if count_distinct_urls(text) > 5:
                raise MetaGraphError("THREADS_TOO_MANY_URLS", "Threads text exceeds 5 distinct URLs limit")
            image_url = str(item.get("image_public_url") or "").strip()

            dup_id = (
                find_recent_duplicate(threads_client.get_recent_threads(th_uid), text, now_dt, "threads")
                if is_retry
                else None
            )
            if dup_id:
                remote_id = dup_id
                remote_url = threads_client.get_threads_permalink(remote_id)
                note = f"Threads {ch_key} 重試前偵測 5 分鐘內完整文案相同貼文（{dup_id}），跳過重發"
            else:
                container_id = str(item.get("remote_container_id") or "").strip()
                reuse_ready = False
                if container_id:
                    st = poll_threads_container_ready(
                        threads_client,
                        container_id,
                        max_wait_s=ig_poll_max_wait_s,
                        poll_interval_s=ig_poll_interval_s,
                        sleep_fn=sleep_fn,
                    )
                    if st == "PUBLISHED":
                        recent_th = threads_client.get_recent_threads(th_uid)
                        remote_id = find_recent_duplicate(recent_th, text, now_dt, "threads", window_seconds=3600) or ""
                        remote_url = threads_client.get_threads_permalink(remote_id)
                        note = f"Threads {ch_key} 原 container ({container_id}) 已為 PUBLISHED（id={remote_id or '未對回'}）"
                        reuse_ready = True
                    elif st == "FINISHED":
                        remote_id = threads_client.publish_threads_container(th_uid, container_id)
                        remote_url = threads_client.get_threads_permalink(remote_id)
                        note = f"Threads {ch_key} 既有 container ({container_id}) 直接 publish 成功（id={remote_id}）"
                        reuse_ready = True
                    elif st == "IN_PROGRESS":
                        raise MetaGraphError("THREADS_CONTAINER_IN_PROGRESS", f"Threads container {container_id} still IN_PROGRESS")
                    else:
                        container_id = ""

                if not reuse_ready:
                    container_id = threads_client.create_threads_container(th_uid, text, image_url=image_url)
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
                    st = poll_threads_container_ready(
                        threads_client,
                        container_id,
                        max_wait_s=ig_poll_max_wait_s,
                        poll_interval_s=ig_poll_interval_s,
                        sleep_fn=sleep_fn,
                    )
                    if st == "PUBLISHED":
                        recent_th = threads_client.get_recent_threads(th_uid)
                        remote_id = find_recent_duplicate(recent_th, text, now_dt, "threads", window_seconds=3600) or ""
                        remote_url = threads_client.get_threads_permalink(remote_id)
                        note = f"Threads {ch_key} container ({container_id}) 狀態已為 PUBLISHED（id={remote_id or '未對回'}）"
                    elif st == "FINISHED":
                        remote_id = threads_client.publish_threads_container(th_uid, container_id)
                        remote_url = threads_client.get_threads_permalink(remote_id)
                        note = f"Threads {ch_key} 兩階段發布成功（container={container_id}, id={remote_id}）"
                    elif st == "IN_PROGRESS":
                        raise MetaGraphError("THREADS_CONTAINER_IN_PROGRESS", f"Threads container {container_id} still IN_PROGRESS after polling")
                    else:
                        raise MetaGraphError("THREADS_CONTAINER_ERROR", f"Threads container {container_id} status={st or 'UNKNOWN'}")

        elif platform == "telegram":
            if telegram_client is None:
                raise MetaGraphError("TELEGRAM_CLIENT_UNCONFIGURED", "Telegram Bot client is not configured (set TELEGRAM_BOT_TOKEN_FILE)")
            if not ch.get("telegram_enabled") or not ch.get("telegram_chat_id"):
                raise MetaGraphError("TELEGRAM_DISABLED", f"Channel '{ch_key}' has no enabled telegram_chat_id")
            text = compose_text_with_link(item)
            image_url = str(item.get("image_public_url") or "").strip()
            if image_url and len(text) > 1024:
                raise MetaGraphError("TELEGRAM_CAPTION_TOO_LONG", f"Telegram photo caption exceeds 1024 chars ({len(text)})")
            if not image_url and len(text) > 4096:
                raise MetaGraphError("TELEGRAM_TEXT_TOO_LONG", f"Telegram text exceeds 4096 chars ({len(text)})")
            remote_id, remote_url = telegram_client.publish_telegram(
                str(ch["telegram_chat_id"]),
                text,
                image_url=image_url,
                public_username=str(ch.get("telegram_public_username") or ""),
            )
            note = f"Telegram {ch_key} 發布成功（message_id={remote_id}）"

        elif platform == "discord":
            if discord_client is None:
                raise MetaGraphError("DISCORD_CLIENT_UNCONFIGURED", "Discord webhook client is not configured (set DISCORD_WEBHOOK_URL_FILE)")
            if not ch.get("discord_enabled"):
                raise MetaGraphError("DISCORD_DISABLED", f"Channel '{ch_key}' has discord_enabled=false")
            text = compose_text_with_link(item)
            if len(text) > 2000:
                raise MetaGraphError("DISCORD_TEXT_TOO_LONG", f"Discord content exceeds 2000 chars ({len(text)})")
            image_url = str(item.get("image_public_url") or "").strip()
            remote_id, remote_url = discord_client.publish_discord(
                text,
                image_url=image_url,
                guild_id=str(ch.get("discord_guild_id") or ""),
                channel_id=str(ch.get("discord_channel_id") or ""),
            )
            note = f"Discord {ch_key} 發布成功（message_id={remote_id}）"

        else:
            raise MetaGraphError("BAD_PLATFORM", f"Unsupported platform: {platform}")

        remote_url = sanitize_remote_post_url(remote_url)
        if remote_url:
            note = f"{note}｜網址：{remote_url}"

        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                """
                UPDATE social_post_targets
                SET target_status = 'published',
                    remote_post_id = ?,
                    remote_post_url = ?,
                    error_code = '',
                    error_message = '',
                    published_at = ?
                WHERE id = ?
                """,
                (remote_id, remote_url, now_iso, tid),
            )
            agg = finalize_post_status(conn, pid, now_iso)
            write_system_audit(conn, pid, "dispatch_ok", "publishing", agg, note, now_iso)
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

        return {
            "target_id": tid,
            "post_id": pid,
            "status": "published",
            "remote_post_id": remote_id,
            "remote_post_url": remote_url,
        }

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
    threads_client: Optional[ThreadsGraphClient] = None,
    telegram_client: Optional[TelegramBotClient] = None,
    discord_client: Optional[DiscordWebhookClient] = None,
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

        if client is None and threads_client is None and telegram_client is None and discord_client is None:
            raise RuntimeError("At least one platform API client is required when dry_run=False")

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
                    threads_client=threads_client,
                    telegram_client=telegram_client,
                    discord_client=discord_client,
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


def check_token_expiries(meta_path: pathlib.Path, now_dt: datetime.datetime) -> Dict[str, Any]:
    """
    Read a non-secret token metadata JSON file and report expiring/expired tokens
    at 14 / 7 / 3 day thresholds without ever storing or printing token values.
    """
    if not meta_path.is_file():
        return {"ok": False, "error": f"Token metadata file not found: {meta_path}", "tokens": [], "alerts": []}
    raw = json.loads(meta_path.read_text(encoding="utf-8"))
    entries = raw.get("tokens") if isinstance(raw, dict) else None
    if not isinstance(entries, list):
        return {"ok": False, "error": "Invalid token metadata JSON: missing 'tokens' list", "tokens": [], "alerts": []}

    items: List[Dict[str, Any]] = []
    alerts: List[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        platform = str(entry.get("platform") or "").strip().lower()
        label = str(entry.get("label") or platform or "unknown").strip()
        exp_raw = entry.get("expires_at")
        if exp_raw is None or str(exp_raw).strip() == "":
            items.append({"platform": platform, "label": label, "status": "never_expires", "days_remaining": None})
            continue
        try:
            exp_dt = parse_iso_dt(str(exp_raw))
        except Exception:
            msg = f"ALERT: token '{label}' ({platform}) has unparseable expires_at"
            alerts.append(msg)
            items.append({"platform": platform, "label": label, "status": "invalid_date", "days_remaining": None})
            continue
        delta_days = (exp_dt - now_dt).total_seconds() / 86400.0
        if delta_days <= 0:
            st = "expired"
            alerts.append(f"EXPIRED: {label} ({platform}) 權杖已過期（{exp_dt.isoformat(timespec='seconds')}）")
        elif delta_days <= 3:
            st = "critical"
            alerts.append(f"CRITICAL: {label} ({platform}) 權杖將於 {delta_days:.1f} 天內到期（{exp_dt.date().isoformat()}）")
        elif delta_days <= 7:
            st = "warning"
            alerts.append(f"WARNING: {label} ({platform}) 權杖將於 {delta_days:.1f} 天內到期（{exp_dt.date().isoformat()}）")
        elif delta_days <= 14:
            st = "notice"
            alerts.append(f"NOTICE: {label} ({platform}) 權杖將於 {delta_days:.1f} 天內到期（{exp_dt.date().isoformat()}）")
        else:
            st = "ok"
        items.append(
            {
                "platform": platform,
                "label": label,
                "status": st,
                "expires_at": exp_dt.isoformat(timespec="seconds"),
                "days_remaining": round(delta_days, 2),
            }
        )
    return {"ok": len(alerts) == 0, "checked_at": now_dt.isoformat(timespec="seconds"), "tokens": items, "alerts": alerts}


def _load_optional_secret_file(env_key: str, dotenv: Dict[str, str]) -> Tuple[Optional[str], Optional[str]]:
    raw_path = get_env(env_key, "", dotenv).strip()
    if not raw_path:
        return None, None
    p = pathlib.Path(raw_path)
    perm_err = validate_token_file_permissions(p, label=env_key)
    if perm_err:
        return None, perm_err
    val = p.read_text(encoding="utf-8").strip()
    if not val:
        return None, f"{env_key} is empty"
    return val, None


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Social Scheduler direct multi-platform API dispatcher")
    parser.add_argument("--dry-run", action="store_true", help="List due targets without claiming locks or calling APIs")
    parser.add_argument("--check-tokens", action="store_true", help="Check non-secret token expiry metadata and exit 6 if any alert")
    parser.add_argument("--now", default="", help="Override current ISO 8601 timestamp (for testing)")
    args = parser.parse_args(argv)

    repo_root = pathlib.Path(__file__).resolve().parent.parent
    dotenv = parse_dotenv(repo_root / ".env")
    now_dt = parse_iso_dt(args.now) if args.now else datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))

    if args.check_tokens:
        meta_raw = get_env("SOCIAL_TOKEN_META_FILE", "", dotenv).strip()
        if not meta_raw:
            print(json.dumps({"ok": False, "error": "SOCIAL_TOKEN_META_FILE is not set"}, ensure_ascii=False), file=sys.stderr)
            return 2
        rep = check_token_expiries(pathlib.Path(meta_raw), now_dt)
        print(json.dumps(rep, ensure_ascii=False))
        return 0 if rep.get("ok") else 6

    state_dir = pathlib.Path(get_env("SOCIAL_STATE_DIR", str(repo_root / "state"), dotenv))
    db_path = state_dir / "social.sqlite"
    if not db_path.is_file():
        print(json.dumps({"ok": True, "skipped": "database not initialized yet"}, ensure_ascii=False))
        return 0

    try:
        channels_by_key = load_channels_map(repo_root, dotenv, allow_example_fallback=args.dry_run)
    except Exception as cfg_exc:
        print(json.dumps({"ok": False, "error": str(cfg_exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    unpublished = get_env("META_FB_UNPUBLISHED_TEST_MODE", "true", dotenv).strip().lower() not in ("0", "false", "no")

    client = None
    threads_client = None
    telegram_client = None
    discord_client = None
    if not args.dry_run:
        token_file = pathlib.Path(get_env("META_SYSTEM_USER_TOKEN_FILE", "", dotenv).strip())
        perm_err = validate_token_file_permissions(token_file, label="META_SYSTEM_USER_TOKEN_FILE")
        if perm_err:
            print(json.dumps({"ok": False, "error": perm_err}, ensure_ascii=False), file=sys.stderr)
            return 2
        token = token_file.read_text(encoding="utf-8").strip()
        if not token:
            print(json.dumps({"ok": False, "error": "META_SYSTEM_USER_TOKEN_FILE is empty"}, ensure_ascii=False), file=sys.stderr)
            return 2
        api_ver = get_env("META_GRAPH_API_VERSION", "v20.0", dotenv)
        client = MetaGraphClient(api_ver, token)

        th_tok, th_err = _load_optional_secret_file("THREADS_ACCESS_TOKEN_FILE", dotenv)
        if th_err:
            print(json.dumps({"ok": False, "error": th_err}, ensure_ascii=False), file=sys.stderr)
            return 2
        if th_tok:
            threads_client = ThreadsGraphClient(th_tok, api_version=get_env("THREADS_API_VERSION", "v1.0", dotenv))

        tg_tok, tg_err = _load_optional_secret_file("TELEGRAM_BOT_TOKEN_FILE", dotenv)
        if tg_err:
            print(json.dumps({"ok": False, "error": tg_err}, ensure_ascii=False), file=sys.stderr)
            return 2
        if tg_tok:
            telegram_client = TelegramBotClient(tg_tok)

        dc_url, dc_err = _load_optional_secret_file("DISCORD_WEBHOOK_URL_FILE", dotenv)
        if dc_err:
            print(json.dumps({"ok": False, "error": dc_err}, ensure_ascii=False), file=sys.stderr)
            return 2
        if dc_url:
            discord_client = DiscordWebhookClient(dc_url)

    summary = run_dispatch(
        db_path,
        channels_by_key,
        client,
        now_dt,
        unpublished_test_mode=unpublished,
        dry_run=args.dry_run,
        threads_client=threads_client,
        telegram_client=telegram_client,
        discord_client=discord_client,
    )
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
