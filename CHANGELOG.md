# Changelog

All notable changes to this project will be documented in this file.
Versioning follows Semantic Versioning (`MAJOR.MINOR.PATCH`) and matches the `VERSION` file.

---

## [0.6.0] - 2027-01-03 —— 五家社群 API 自動發文、貼文網址回讀與權杖到期檢核

- **資料庫與自動升級（`db/schema.sql`、`lib/store.php`、`tools/social_dispatch.py`）**：將 `social_post_targets.platform` 擴充為五家平台（`fb`、`ig`、`threads`、`telegram`、`discord`），並新增 `remote_post_url` 欄位保存發布後回讀之公開貼文網址；PHP 與 Python 端皆內建冪等自動升級，既有 v0.5.1 SQLite 資料庫免人工轉檔且完整保留歷史資料。
- **五家直接發布與網址回讀引擎（`tools/social_dispatch.py`）**：
  - **Facebook／Instagram**：補齊發布後自動回讀 `permalink_url`／`permalink` 存入 `remote_post_url`（軟失敗不影響已發布狀態）。
  - **Threads**：新增 `ThreadsGraphClient`（`Authorization: Bearer` 驗證、兩階段 container 建立與輪詢、5 分鐘重試防重複、回讀 `permalink`、500 字與不重複連結 ≤ 5 個驗證）。
  - **Telegram**：新增 `TelegramBotClient`（`sendPhoto` 圖說上限 1,024 字／`sendMessage` 上限 4,096 字，依回傳 `message_id` 與頻道資訊回讀公開網址 `https://t.me/<channel>/<id>`）。
  - **Discord**：新增 `DiscordWebhookClient`（`?wait=true` 支援文字 ≤ 2,000 字與附圖上傳、`GET /messages/{id}` 回讀驗證並組成 `https://discord.com/channels/<guild>/<channel>/<id>`）。
- **權杖安全防護與到期檢核（`tools/social_dispatch.py`、`.env.example`）**：所有新平台權杖僅由背景排程從 `chmod 600` 檔案讀取（`THREADS_ACCESS_TOKEN_FILE`、`TELEGRAM_BOT_TOKEN_FILE`、`DISCORD_WEBHOOK_URL_FILE`），Web PHP 不可讀取；強化 `mask_secrets()` 遮罩 Discord Webhook URL、Telegram Bot Token 與 Threads `THAA...` 權杖；新增 `--check-tokens` 唯讀到期檢核（14／7／3 天與已過期告警，絕不印出密鑰）。
- **介面與設定擴充（`lib/config.php`、`config/channels.example.json`、`public/index.php`、`public/assets/app.js`、`lib/warroom.php`）**：向下相容 `schema_version = 1`；依頻道啟用狀態顯示 Threads／Telegram／Discord 勾選核取方塊，於已發布貼文卡片安全呈現 `https://` 貼文網址連結（`noopener noreferrer`），社群總覽同步對接五家平台即時統計與最新發布連結。
- **自動化測試補強**：`tests/test_dispatch.py`、`tests/test_schema.py`、`tests/test_store.php` 全面補齊五家模擬發文與網址回讀、v0.5.1 舊庫遷移、Threads／Telegram／Discord 長度與連結上限、密鑰遮罩與權杖到期檢核測試（全採 Mock，絕不觸及真實帳號）。

## [0.5.1] - 2027-01-03 —— 合併社群總覽與待核可／改時間防呆功能

- 合併 `feat/social-warroom-overview`（`076b0268`，v0.5.0 社群總覽頁面、唯讀快照讀取器與 `GET api.php?action=warroom`）與 `main`（`82983854`，v0.4.1～v0.4.3 待核可分區置頂、通知連結自動定位高亮、已核可排程行內改時間、失敗原因明細、與核可時過去時間防呆）。
- 解決 `VERSION`、`CHANGELOG.md` 與 `public/assets/app.js` 合併衝突：同時保留待核可佇列篩選／展開／高亮狀態與社群總覽篩選狀態，整合 `?tab=approval&post_id=N` 與 `?tab=warroom|compose|calendar` 深層連結支援（`public/assets/approval.js` `VALID_TABS` 納入 `warroom`，並補齊 `apiPost` HTTP `status` 回傳讓行內改時間 400 錯誤直接顯示於面板內）。
- 測試相容性修正：`tests/test_warroom.php` 種子貼文排程時間改用動態未來時間（相容 v0.4.3 核可時間防呆），`tests/test_approval_queue.js` 補測 `?tab=warroom` 深層連結解析。

## [0.5.0] - 2026-12-26 —— Social Warroom 11-Channel Overview

- Add read-only Social Warroom module (`lib/warroom.php`) loading credential-free JSON snapshots (`SOCIAL_WARROOM_SNAPSHOT_PATH`, default `data/warroom_snapshot.json`, `schema_version = "social_warroom/v1"`) and merging live SQLite `scheduled` / `pending_approval` statistics across all 11 canonical channels (9 association channels: FB, IG, Threads, Telegram, Discord, LinkedIn, WhatsApp, X, YouTube + 2 Pray4Kids channels: FB, IG).
- Enforce strict three-state fail-safe and zero-fake-zero semantics: missing/corrupt/invalid-schema snapshots render gracefully without HTTP 500 while preserving live platform stats; `generated_at` older than 24 hours or >300 seconds in the future raises an explicit `stale` warning; `missing_today` is only adopted when snapshot state is `ok` AND `generated_at` falls on the same Taiwan calendar day (UTC+8) as now (otherwise cleared to `null`, preventing stale or cross-day snapshots from showing as posted today); missing/null metrics stay `null` (rendered as `—` / `未接入`, never coerced to `0`); `last_post_url` strictly whitelists `http://` and `https://`; unexpected/secret JSON keys are stripped by allowlist projection; all dynamic text is HTML-escaped on server and DOM-safe (`textContent`) on client.
- Promote「社群總覽」as the default homepage tab in `public/index.php` with responsive 1440px/390px zero-overflow KPI summary cards, filter chips (`全部` / `協會九家` / `為孩子禱告` / `僅看異常或缺漏`), per-channel account status, today's posting parity (`missing_today`), followers & 7-day engagement trend, unread DM/comment counts, and weekly insights (`weekly_insight`).
- Add read-only `GET api.php?action=warroom` endpoint (and include `warroom` in `GET api.php?action=bootstrap`) behind existing SSO Email header RBAC (403 for `service_token` / unauthorized domains, read-only for `viewer`/`editor`/`approver`).
- Document snapshot integration contract in `docs/warroom_snapshot_schema_v1.md` and add automated test suite `tests/test_warroom.php` covering missing/corrupt/schema-mismatch/expired/future snapshots, `javascript:` URL filtering, XSS escaping, secret-key stripping, null-vs-0 preservation, SQLite+snapshot merging, 11-channel alignment, and API RBAC guards.

## [0.4.3] - 2027-01-02 —— 核可時再檢查排程時間防呆（承接 PR #9 審查附註）

- 後端 `lib/store.php`：`social_approve_post()` 於寫入前再以 `social_assert_future_scheduled_at()` 檢查預定發布時間（站台時區），若早於或等於現在則拒絕核可（HTTP 400），回傳「時間已過，請改成未來的時間再核可。」並維持原狀態與資料不動，封堵「改內容＋過去時間退回草稿再送審核可」及「新建過去時間貼文送審核可／例行自核」繞道立即發布的漏洞。
- 前端 `public/assets/app.js`：`approval.js` 未載入時 `rescheduleModeForUser` 退回值改為 `'forbidden'`（承接大蘇 PR #9 不擋附註二）；編輯區「儲存並核可」若第二段 `approve_post` 被擋，將剛存好的草稿載回表單（同步 `post-id` 與 `updated_at`），避免改時間重送時重複建稿。
- 測試補強：`tests/test_store.php` 補上 `social_update_post` 過去時間被擋後直接核對 `status`、`scheduled_at`、`updated_at` 與稽核筆數未變之斷言（小霏附註二）；`tests/test_w3_workflow.php` 與 `tests/test_w2_http.php` 補齊三條核可過去時間阻擋路徑（繞道退草稿重審、新建送審、例行自核與當下分鐘）與改回未來時間後核可通過的測試。

## [0.4.2] - 2026-12-26 —— UX #2：已核可排程行內調整時間、失敗原因明細與檢視編輯入口

- 擴充 `public/assets/approval.js` 純前端輔助函式：`TARGET_STATUS_LABELS`、`formatTargetStatus`、`extractFailedTargets`、`splitScheduledDateTime`、`buildRescheduleValue`、`formatNowInTimeZone`、`todayInTimeZone`、`isRescheduleTimeFuture`、`rescheduleModeForUser`，並補齊 `tests/test_approval_queue.js` 單元測試與陰性對照（含非法日期／閏年／過去與當下時間／時區邊界／RBAC 降級草稿規則）。
- 「已核可排程」卡片新增行內收合式「調整時間」面板，直呼 `api.php?action=reschedule_post`（附 `expected_updated_at` 樂觀鎖）；前後端同步擋下早於或等於現在的排程時間（前端設 `date.min` 並以站台時區檢核、後端於 `social_reschedule_post` 與 `social_update_post` 改時路徑皆由 `social_assert_future_scheduled_at` 把關，回傳 HTTP 400 且不動資料庫），並補齊 `tests/test_w3_workflow.php`、`tests/test_store.php`、`tests/test_w2_http.php` 測試；依登入角色與核可類型顯示對應提示（主管或例行自核直接更新不退草稿；編輯改動主管核可貼文則提示將退回草稿重審）。
- 「部分失敗／發布失敗」卡片新增淡紅「發布失敗明細」區塊，純 `textContent` 逐筆列出失敗目標中文狀態、錯誤代碼、嘗試次數與失敗原因，方便判斷後再按「僅重試失敗目標」。
- 佇列卡片目標括號狀態全面改為中文顯示（待發布／發布中／已發布／發布失敗／已取消），並為每張卡片補上「載入編輯」（鎖定或唯讀身分顯示「檢視內容」）次要入口。

## [0.4.1] - 2026-12-26 —— UX #1：待核可佇列分區置頂與通知連結自動定位高亮

- 新增純前端輔助模組 `public/assets/approval.js`（`partitionApprovalQueue`、`parseApprovalDeepLink`、`findPostGroup`、`defaultScheduledOpen`、`visibleSectionsForFilter`）並於 `public/index.php` 載入，搭配 Node 單元測試 `tests/test_approval_queue.js`（含無效 `post_id`、排序、收合與篩選陰性對照）。
- 重構「待核可與排程管理」佇列為三層緊急度分區（① 待核可置頂 → ② 失敗待處理 → ③ 已核可排程可收合區塊）並新增快速篩選膠囊列（全部／待核可／失敗待處理／已核可排程）；有待核可或失敗貼文時預設收合已核可排程，確保主管開啟即見待審件。
- 佇列卡片新增 `data-post-id` 與高亮樣式，支援通知連結 `?tab=approval&post_id=N` 自動切換分頁、展開所屬分區（含已核可排程自動展開）、平滑捲動至定位並高亮邊框（尊重 `prefers-reduced-motion`）；若該貼文已不在待核可佇列中則顯示中文狀態提示與快捷檢視入口。

## [0.4.0] - 2026-12-25 —— W4 Direct Meta Graph API Dispatcher & WAL Hot Backup

- Implement single-path local scheduler direct dispatch engine (`tools/social_dispatch.py`) with SQLite `BEGIN IMMEDIATE` atomic target claim locking, SQL-level W3 approval re-verification (`NOT_APPROVED` guard), stale `dispatching` (>15 min) watchdog alerts, retry-only full-text 5-minute duplicate guard, all 3 Facebook posting modes (`photos`+appended link / link-card `feed` / text-only `feed`), `META_FB_UNPUBLISHED_TEST_MODE=true` (`published=false`), Instagram two-step container polling (up to 30s, `IN_PROGRESS`/`9007` not consuming retries, `PUBLISHED` resolving real media ID), fatal auth/permission (190/10/102/200-299) immediate tick abort + stderr alert + non-zero exit, rate-limit (4/17/32/613) cooldown backoff without consuming retries, non-`MetaGraphError` isolation (`INTERNAL`), `chmod 600` token-file permission verification, `Authorization: Bearer` header auth, `--dry-run`, and token/secret masking.
- Implement consistent SQLite WAL hot backup script (`tools/backup_sqlite.sh`) with `umask 077`, `mkdir -p` + `chmod 700`, SQLite backup API + `PRAGMA integrity_check` verification, same-second collision avoidance, 30-backup retention rotation, and full restore procedure in `README.md`.
- Add comprehensive automated W4 test suite (`tests/test_dispatch.py`) including negative controls for approval re-check, 5-minute dedup boundary, shared-prefix distinct posts, 190 fatal abort, rate-limit backoff, non-`MetaGraphError` exception handling, stale `dispatching` alerting, token-file permissions, IG polling/`PUBLISHED` media ID resolution, Bearer header auth, and `backup_sqlite.sh` uncheckpointed WAL backup verification.

## [0.3.0] - 2026-12-25 —— W3 Approval Workflow, RBAC Guards & Pluggable Notifier

- Implement complete approval state machine in `lib/store.php` and `public/api.php`: submit (`draft` -> `pending_approval`), routine self-approval (`self_routine`), approver approval (`approver`), mandatory-reason rejection back to `draft` preserving uploaded image (and requiring approver re-approval even if switched back to routine), role-based reschedule (`reschedule` vs `edit_after_approve`), cancel with `dispatching` mutex (409) and unreferenced image cleanup, and selective retry of `failed` targets without re-sending `published` targets.
- Implement pluggable review notifier (`lib/notifier.php`) supporting `none`, `webhook`, `email`, and `telegram` strictly as plain text summary + platform review URL (no external approve buttons bypassing SSO, with token masking).
- Extend `public/index.php` and `public/assets/app.js` with editor submit/self-approve primary actions, approval queue actions, and `self_routine` / `routine_category` immutable audit log filtering.
- Add automated W3 tests (`tests/test_auth.php`, `tests/test_w3_workflow.php`) covering all 4 roles, `service_token` 403 enforcement across every write endpoint, state transitions, rejected-post self-approve guard, notifier contract, and DB trigger immutability.
- Enforce mandatory `expected_updated_at` optimistic locking directly in `lib/store.php` `social_update_post()`, unify all W3 workflow mutations onto `social_tx()` + `social_next_updated_at()`, and add unit tests for missing/blank `expected_updated_at` and blank `ig_body_override` boundaries.

## [0.2.1] - 2026-12-25 —— W2 Month Calendar View

- Add a Monday-first month view to the publishing calendar (`月檢視`, alongside week and list views): 7 columns at every width, up to 3 posts per day with status colour and `+N` overflow on desktop, date + post count only on phones (no horizontal scroll at 320px); tapping a date jumps to that week, tapping a post opens it in the editor.
- Extract pure date helpers into `public/assets/calendar.js` (`monthStartOf`, `addMonths`, `monthLabel`, `buildMonthGrid`, `groupPostsByDay`), loaded before `app.js` and unit-tested in Node (`tests/test_calendar_month.js`).
- `tools/check.sh` now runs `tests/test_*.js` with Node; `tests/test_w2_http.php` asserts the month toggle and script order.
- Re-pressing `月檢視` while already in month view keeps the current month instead of jumping back to the month of the last viewed week (`monthOnEnter`, review by 大沈).

## [0.2.0] - 2026-12-08 —— W2 Post Editor, Media Pipeline & Publishing Calendar

- Implement standalone PHP 8.3 core modules (`lib/config.php`, `lib/html.php`, `lib/auth.php`, `lib/media.php`, `lib/store.php`, `lib/notifier.php`) with zero external framework dependencies.
- Enforce strict `schema_version = 1` validation when loading external `site.json`, `channels.json`, and `roles.json` from `SOCIAL_CONFIG_DIR`, injecting brand theme tokens as CSS custom properties without modifying core files.
- Implement image upload verification (JPEG/PNG/WebP, 8 MB cap), PHP GD clean `.jpg` re-encoding (stripping metadata, flattening alpha, capping max dimension at 2048px), unpredictable object keys (`social/YYYYMMDD-<12hex>.jpg`), zero-dependency AWS Signature V4 S3/R2 storage driver with local test fallback, and unreferenced orphan image cleanup.
- Build responsive Post Editor, Mobile FB/IG Preview, Weekly 7-day / Mobile 1-column Calendar, Full List View, and Immutable Audit Log viewer (`public/index.php`, `public/api.php`, `public/media.php`, `public/assets/app.css`, `public/assets/app.js`).
- Enforce all W1/W2 guardrails on both frontend and backend: paragraph blank-line normalization, IG mandatory `.jpg` image and 2,200-char effective copy validation, FB photo+link vs link-card hints, `ig_enabled` channel enforcement, Same-Origin + CSRF + RBAC guards, and `edit_after_approve` downgrade protection on scheduled posts.
- Add automated PHP test suites (`tests/test_config_media.php`, `tests/test_store.php`, `tests/test_w2_http.php`) and extend `tools/check.sh` to verify PHP 8.3 `pdo_sqlite`/`gd`/`mbstring` extensions, PHP/JS syntax, and all test suites.
- Harden W2 per code review: replace `PDO::inTransaction()` checks with explicit `social_tx()` `BEGIN IMMEDIATE` rollback helper, auto-rotate JPEG EXIF Orientation (1–8) before scaling with 40MP total pixel cap, enforce `updated_at` optimistic locking (409 on concurrent edits), derive `image_public_url` strictly on the server from `image_object_key`, fix 320px narrow-viewport grid overflow (`minmax(0, 1fr)`), sanitize bootstrap error output, and add `sched-time`/`ig-body` ARIA labels plus WAI-ARIA tab arrow-key navigation.

## [0.1.1] - 2026-12-08 —— W1 Cold-Read Round 1 Revisions

- Establish `docs/w1-spec.md` as the sole authoritative technical specification for the standalone open-source architecture and add Section 8 independent repository file layout (removing all external dashboard dependencies).
- Define post-approval modification rules: any content edit on a `scheduled` post forces transition back to `draft` with `edit_after_approve` audit entry; pure schedule-time changes follow explicit role-based `reschedule` rules.
- Unify Phase 1 Facebook and Instagram publishing onto a single local-scheduler direct-dispatch path (`tools/social_dispatch.py`), removing `scheduled_remote` to prevent ghost publishes on cancel/edit and ensure uniform duplicate checks.
- Add executable SQLite schema (`db/schema.sql`) with database-level `BEFORE UPDATE` / `BEFORE DELETE` immutability triggers on `social_audit_logs` and automated verification tests (`tests/test_schema.py`).
- Specify SQLite local-disk requirement, daily hot-backup strategy (`SOCIAL_BACKUP_DIR`), PHP 8.3 `pdo_sqlite`/`gd` pre-checks, single SSO identity source for notifications (`NOTIFIER_DRIVER`), FB photo+link behavior, R2/S3 image cleanup rules, effective IG 2,200-char limit check, audit `self_routine` category filter, and per-phase Definition of Done (W1–W4).

## [0.1.0] - 2026-12-08 —— Initial Open-Source Scaffold & Phase 1 (W1) Spec

- Establish standalone MIT open-source repository structure with externalized configuration templates (`config/site.example.json`, `config/channels.example.json`, `config/roles.example.json`, `.env.example`) so organizations can customize branding, channels, and approval roles without modifying core source files.
- Add Phase 1 (W1) technical specification (`docs/w1-spec.md`) covering SQLite data model, post approval state machine, SSO/Access email-header role boundaries, and Meta Graph API dispatch guardrails.
- Add de-identified interactive W1 UI wireframe (`docs/wireframe-w1.html`) with 390px mobile layout, theme-token switching preview, weekly calendar, and role-based approval flow.
- Add automated check suite (`tools/check.sh`, `tests/test_config_examples.py`) and GitHub Actions CI workflow template (`docs/ci-checks.example.yml`) including `gitleaks` secret scanning.
