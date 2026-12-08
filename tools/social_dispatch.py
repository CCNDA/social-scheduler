#!/usr/bin/env python3
"""
Social Scheduler — Phase 1 (W4) Local Scheduler Direct Dispatch Engine.

Single-path local scheduler for Facebook & Instagram via Meta Graph API:
- Atomically claims due `pending` targets (`status='scheduled'` and `scheduled_at <= now`)
  inside a SQLite `BEGIN IMMEDIATE` transaction (`pending` -> `dispatching`).
- Checks the latest 2 posts on the target page/IG account within a 5-minute window
  to prevent duplicate posts after network timeouts.
- Handles all 3 FB posting modes (photo+link appended to caption, link-card feed, text-only feed)
  and `META_FB_UNPUBLISHED_TEST_MODE=true` (`published=false`).
- Handles IG two-step container publish and inspects existing `remote_container_id`
  on retry instead of blindly recreating containers.
- Retries failed targets automatically up to 1 time (max 2 total attempts).
- Masks Meta access tokens and long credential strings before storing errors or logging.

Security boundary:
- Meta System User Token is read ONLY by this background script from a chmod-600 file
  (`META_SYSTEM_USER_TOKEN_FILE`) and is NEVER exposed to the Web PHP runtime.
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
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

MAX_ATTEMPTS = 2  # 1 initial attempt + 1 automatic retry
DUPLICATE_WINDOW_SECONDS = 300  # 5 minutes
DUPLICATE_PREFIX_LEN = 40


def mask_secrets(text: str) -> str:
    """Redact Meta access tokens, Bearer headers, and long credential-like tokens."""
    if not text:
        return ""
    out = re.sub(r"(access_token|token|secret|authorization)([=:\s]+)([^\s&\"'<>]+)", r"\1\2***REDACTED***", text, flags=re.IGNORECASE)
    out = re.sub(r"\bEAA[A-Za-z0-9_-]{16,}\b", "***REDACTED_META_TOKEN***", out)
    out = re.sub(r"\b[A-Za-z0-9_-]{48,}\b", "***REDACTED_LONG_TOKEN***", out)
    return out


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
    dt = datetime.datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone(datetime.timedelta(hours=8)))
    return dt


def normalize_for_dedup(text: str) -> str:
    compact = re.sub(r"\s+", " ", (text or "").strip())
    return compact[:DUPLICATE_PREFIX_LEN]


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

    def _request(self, method: str, path: str, params: Optional[Dict[str, str]] = None, token: Optional[str] = None) -> Dict[str, Any]:
        use_token = token or self.system_token
        q = dict(params or {})
        q["access_token"] = use_token
        url = f"{self.base_url}/{path.lstrip('/')}"
        data = None
        if method.upper() == "GET":
            url = url + "?" + urllib.parse.urlencode(q)
        else:
            data = urllib.parse.urlencode(q).encode("utf-8")

        req = urllib.request.Request(url, data=data, method=method.upper())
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
        data = self._request("GET", f"{page_id}/posts", {"fields": "id,message,created_time", "limit": "2"}, token=ptok)
        return list(data.get("data") or [])

    def publish_fb(self, page_id: str, endpoint: str, params: Dict[str, str]) -> str:
        ptok = self.get_page_access_token(page_id)
        data = self._request("POST", f"{page_id}/{endpoint}", params, token=ptok)
        post_id = str(data.get("post_id") or data.get("id") or "").strip()
        if not post_id:
            raise MetaGraphError("MISSING_ID", "Facebook API response missing post id")
        return post_id

    def get_recent_ig_media(self, ig_business_id: str) -> List[Dict[str, Any]]:
        data = self._request("GET", f"{ig_business_id}/media", {"fields": "id,caption,timestamp", "limit": "2"})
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


def find_recent_duplicate(recent_items: List[Dict[str, Any]], expected_text: str, now_dt: datetime.datetime, platform: str) -> Optional[str]:
    """Return remote post/media ID if a matching prefix was published within DUPLICATE_WINDOW_SECONDS."""
    want_prefix = normalize_for_dedup(expected_text)
    if not want_prefix:
        return None
    text_key = "message" if platform == "fb" else "caption"
    time_key = "created_time" if platform == "fb" else "timestamp"

    for item in recent_items[:2]:
        remote_text = normalize_for_dedup(str(item.get(text_key) or ""))
        if not remote_text or remote_text != want_prefix:
            continue
        ts_raw = str(item.get(time_key) or "").strip()
        if not ts_raw:
            continue
        try:
            item_dt = parse_iso_dt(ts_raw)
        except Exception:
            continue
        delta = abs((now_dt - item_dt).total_seconds())
        if delta <= DUPLICATE_WINDOW_SECONDS:
            return str(item.get("id") or "")
    return None


def open_db(db_path: pathlib.Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def claim_due_targets(conn: sqlite3.Connection, now_dt: datetime.datetime) -> List[Dict[str, Any]]:
    """
    Atomically claim due `pending` targets in a single `BEGIN IMMEDIATE` transaction.
    Compares parsed datetimes to safely handle timezone offsets.
    """
    now_iso = now_dt.isoformat(timespec="seconds")
    claimed: List[Dict[str, Any]] = []

    conn.execute("BEGIN IMMEDIATE")
    try:
        rows = conn.execute(
            """
            SELECT t.id AS target_id, t.post_id, t.channel_key, t.platform,
                   t.attempt_count, t.remote_container_id, t.idempotency_key,
                   p.title, p.body, p.ig_body_override, p.link_url,
                   p.image_public_url, p.scheduled_at, p.status AS post_status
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
        conn.execute("ROLLBACK")
        raise

    return claimed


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


def write_system_audit(conn: sqlite3.Connection, post_id: int, action: str, from_status: str, to_status: str, note: str, now_iso: str) -> None:
    conn.execute(
        """
        INSERT INTO social_audit_logs (post_id, actor_email, actor_role, action, from_status, to_status, note, created_at)
        VALUES (?, 'system@local', 'system', ?, ?, ?, ?, ?)
        """,
        (post_id, action, from_status, to_status, mask_secrets(note), now_iso),
    )


def dispatch_single_target(
    conn: sqlite3.Connection,
    client: MetaGraphClient,
    channels_by_key: Dict[str, Dict[str, Any]],
    item: Dict[str, Any],
    now_dt: datetime.datetime,
    unpublished_test_mode: bool,
) -> Dict[str, Any]:
    """Execute Meta Graph API publishing for one already-claimed target and update SQLite."""
    now_iso = now_dt.isoformat(timespec="seconds")
    tid = int(item["target_id"])
    pid = int(item["post_id"])
    ch_key = str(item["channel_key"])
    platform = str(item["platform"])
    attempt = int(item["attempt_count"])

    ch = channels_by_key.get(ch_key)
    try:
        if not ch:
            raise MetaGraphError("UNKNOWN_CHANNEL", f"Channel '{ch_key}' missing from channels.json")

        if platform == "fb":
            if not ch.get("fb_enabled") or not ch.get("fb_page_id"):
                raise MetaGraphError("FB_DISABLED", f"Channel '{ch_key}' has no enabled fb_page_id")
            page_id = str(ch["fb_page_id"])
            endpoint, params = build_fb_payload(item, unpublished_test_mode)
            expected_text = params.get("caption") if endpoint == "photos" else params.get("message", "")
            dup_id = find_recent_duplicate(client.get_recent_fb_posts(page_id), expected_text or "", now_dt, "fb")
            if dup_id:
                remote_id = dup_id
                note = f"FB {ch_key} 偵測 5 分鐘內重複貼文（{dup_id}），跳過重發"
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

            dup_id = find_recent_duplicate(client.get_recent_ig_media(ig_id), caption, now_dt, "ig")
            if dup_id:
                remote_id = dup_id
                note = f"IG {ch_key} 偵測 5 分鐘內重複媒體（{dup_id}），跳過重發"
            else:
                container_id = str(item.get("remote_container_id") or "").strip()
                reuse_ready = False
                if container_id:
                    st = client.get_ig_container_status(container_id)
                    if st == "PUBLISHED":
                        remote_id = container_id
                        note = f"IG {ch_key} 原 container ({container_id}) 狀態已為 PUBLISHED，跳過重建"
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
                    conn.execute(
                        "UPDATE social_post_targets SET remote_container_id = ? WHERE id = ?",
                        (container_id, tid),
                    )
                    conn.commit()
                    remote_id = client.publish_ig_container(ig_id, container_id)
                    note = f"IG {ch_key} 兩階段發布成功（container={container_id}, id={remote_id}）"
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
            conn.execute("ROLLBACK")
            raise

        return {"target_id": tid, "post_id": pid, "status": "published", "remote_post_id": remote_id}

    except MetaGraphError as exc:
        err_code = exc.code
        err_msg = mask_secrets(exc.masked_message)
        next_target_status = "pending" if attempt < MAX_ATTEMPTS else "failed"

        conn.execute("BEGIN IMMEDIATE")
        try:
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
            retry_note = f"（第 {attempt}/{MAX_ATTEMPTS} 次，待自動重試）" if next_target_status == "pending" else f"（已達重試上限 {MAX_ATTEMPTS} 次）"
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
            conn.execute("ROLLBACK")
            raise

        return {"target_id": tid, "post_id": pid, "status": next_target_status, "error_code": err_code, "error_message": err_msg}


def run_dispatch(
    db_path: pathlib.Path,
    channels_by_key: Dict[str, Dict[str, Any]],
    client: Optional[MetaGraphClient],
    now_dt: datetime.datetime,
    unpublished_test_mode: bool = True,
    dry_run: bool = False,
) -> Dict[str, Any]:
    conn = open_db(db_path)
    try:
        if dry_run:
            rows = conn.execute(
                """
                SELECT t.id AS target_id, t.post_id, t.channel_key, t.platform, p.title, p.scheduled_at
                FROM social_post_targets t
                JOIN social_posts p ON p.id = t.post_id
                WHERE p.status = 'scheduled' AND t.target_status = 'pending'
                ORDER BY p.scheduled_at ASC, t.id ASC
                """
            ).fetchall()
            due = [dict(r) for r in rows if parse_iso_dt(r["scheduled_at"]) <= now_dt]
            return {"dry_run": True, "due_count": len(due), "due": due, "results": []}

        if client is None:
            raise RuntimeError("MetaGraphClient is required when dry_run=False")

        claimed = claim_due_targets(conn, now_dt)
        results = [
            dispatch_single_target(conn, client, channels_by_key, item, now_dt, unpublished_test_mode)
            for item in claimed
        ]
        return {"dry_run": False, "claimed_count": len(claimed), "results": results}
    finally:
        conn.close()


def load_channels_map(repo_root: pathlib.Path, dotenv: Dict[str, str]) -> Dict[str, Dict[str, Any]]:
    cfg_dir = get_env("SOCIAL_CONFIG_DIR", "", dotenv).strip()
    if cfg_dir:
        ch_path = pathlib.Path(cfg_dir) / "channels.json"
    else:
        local = repo_root / "config" / "local" / "channels.json"
        ch_path = local if local.is_file() else (repo_root / "config" / "channels.example.json")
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
    channels_by_key = load_channels_map(repo_root, dotenv)
    unpublished = get_env("META_FB_UNPUBLISHED_TEST_MODE", "true", dotenv).strip().lower() not in ("0", "false", "no")

    client = None
    if not args.dry_run:
        token_file = pathlib.Path(get_env("META_SYSTEM_USER_TOKEN_FILE", "", dotenv).strip())
        if not token_file.is_file():
            print(json.dumps({"ok": False, "error": "META_SYSTEM_USER_TOKEN_FILE not found"}, ensure_ascii=False), file=sys.stderr)
            return 2
        token = token_file.read_text(encoding="utf-8").strip()
        api_ver = get_env("META_GRAPH_API_VERSION", "v20.0", dotenv)
        client = MetaGraphClient(api_ver, token)

    summary = run_dispatch(db_path, channels_by_key, client, now_dt, unpublished_test_mode=unpublished, dry_run=args.dry_run)
    print(json.dumps({"ok": True, **summary}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
