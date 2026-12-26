# Changelog

All notable changes to this project will be documented in this file.
Versioning follows Semantic Versioning (`MAJOR.MINOR.PATCH`) and matches the `VERSION` file.

---

## [0.5.0] - 2026-12-26 —— Social Warroom 11-Channel Overview

- Add read-only Social Warroom module (`lib/warroom.php`) loading credential-free JSON snapshots (`SOCIAL_WARROOM_SNAPSHOT_PATH`, default `data/warroom_snapshot.json`, `schema_version = "social_warroom/v1"`) and merging live SQLite `scheduled` / `pending_approval` statistics across all 11 canonical channels (9 association channels: FB, IG, Threads, Telegram, Discord, LinkedIn, WhatsApp, X, YouTube + 2 Pray4Kids channels: FB, IG).
- Enforce strict three-state fail-safe and zero-fake-zero semantics: missing/corrupt/invalid-schema snapshots render gracefully without HTTP 500 while preserving live platform stats; `generated_at` older than 24 hours or >300 seconds in the future raises an explicit `stale` warning; `missing_today` is only adopted when snapshot state is `ok` AND `generated_at` falls on the same Taiwan calendar day (UTC+8) as now (otherwise cleared to `null`, preventing stale or cross-day snapshots from showing as posted today); missing/null metrics stay `null` (rendered as `—` / `未接入`, never coerced to `0`); `last_post_url` strictly whitelists `http://` and `https://`; unexpected/secret JSON keys are stripped by allowlist projection; all dynamic text is HTML-escaped on server and DOM-safe (`textContent`) on client.
- Promote「社群總覽」as the default homepage tab in `public/index.php` with responsive 1440px/390px zero-overflow KPI summary cards, filter chips (`全部` / `協會九家` / `為孩子禱告` / `僅看異常或缺漏`), per-channel account status, today's posting parity (`missing_today`), followers & 7-day engagement trend, unread DM/comment counts, and weekly insights (`weekly_insight`).
- Add read-only `GET api.php?action=warroom` endpoint (and include `warroom` in `GET api.php?action=bootstrap`) behind existing SSO Email header RBAC (403 for `service_token` / unauthorized domains, read-only for `viewer`/`editor`/`approver`).
- Document snapshot integration contract in `docs/warroom_snapshot_schema_v1.md` and add automated test suite `tests/test_warroom.php` covering missing/corrupt/schema-mismatch/expired/future snapshots, `javascript:` URL filtering, XSS escaping, secret-key stripping, null-vs-0 preservation, SQLite+snapshot merging, 11-channel alignment, and API RBAC guards.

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
