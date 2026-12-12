# Social Scheduler — Phase 1 (W1) 技術規格與決策地圖

- **版本**：`v0.1.1`（W1 規格修訂版，回應開發前冷讀第 1 輪審查）
- **授權**：MIT License
- **文件定位**：本文件為獨立開源專案 `social-scheduler` 之**唯一權威技術規格**。各組織專屬部署事實（實查粉專 ID、系統用戶 ID、主機名稱、物件儲存貯體名稱、人員名單與內部驗收分工）一律另置於**私有部署文件**與 `SOCIAL_CONFIG_DIR` 外部設定檔，不納入本規格與公開倉庫。
- **核心原則**：開源核心程式碼與組織專屬設定（品牌視覺、粉專清單、角色名單、憑證）完全分離；所有介面與背景排程皆由外部設定檔驅動。

---

## 一、第一階段範圍與邊界

1. **核心目標**：讓非技術背景的社群編輯在瀏覽器（含手機 390px 寬度）即可獨立完成「寫貼文 → 上傳圖片 → 選粉專與排程時間 → 例行自核或送核可人審核 → 到點自動發布」。
2. **第一階段納入功能**：
   - **貼文編輯與手機預覽**：多粉專勾選、FB／IG 平台獨立開關、文案自動保留段落空行、選填 IG 專用文案、圖片上傳轉 `.jpg` 與手機預覽。
   - **發文日曆**：週檢視（手機自動轉單欄逐日清單）與全部清單檢視。
   - **分級核可與不可變稽核紀錄**：例行貼文可由授權編輯自核，非例行貼文送核可人審核（可核可或填原因退回草稿），核可後改動內容強制退回重審，並以資料庫層級不可變稽核表完整保存紀錄（支援依 `approval_type=self_routine` 與例行類別篩選）。
   - **原生 Meta Graph API 發布引擎**：由背景排程腳本統一到點直接呼叫 Meta Graph API（不依賴第三方社群排程 SaaS 或外部 workflow 工具）。
3. **明確不納入第一階段（留後續階段）**：
   - 統一收件匣（留言／私訊回覆與 AI 客服模組）、成效分析報表、建議發文時段 → 第二階段以後。
   - 社群聆聽、付費廣告投放 → 不在目標範圍。
   - 無官方排程 API 之網頁端平台（如 X／LinkedIn／YouTube Community／WhatsApp Channel）→ 由各組織既有流程銜接。

---

## 二、外部模板與設定檔分離設計

所有組織專屬檔案皆放於 `SOCIAL_CONFIG_DIR`（預設 `config/local/`，由 `.gitignore` 排除，絕不提交公開 repo）。每個 JSON 設定檔均含 `schema_version` 欄位；程式啟動時檢查版本，若不相容直接顯示明確錯誤而非靜默失敗。

| 檔案（範本位於 `config/*.example.json`） | 說明 | 升級相容性 |
|---|---|---|
| `site.json` | 組織名稱、網站標題、Logo URL、頁尾版權、品牌配色 CSS token（`brand`、`ink`、`muted`、`bg`、`card`、`accent`、`danger`、`ok`、`font_sans`）與常用排程時段 | 程式於 `<head>` 輸出 CSS custom properties，換品牌免改任何 PHP／CSS／JS |
| `channels.json` | 粉專清單（`key`、`name`、`fb_page_id`、`fb_enabled`、`ig_enabled`、`ig_business_id`、`ig_username`、`note`） | 依設定動態控制各粉專是否開放 IG；未綁定 IG 的粉專自動標示「無 IG」並由後端拒絕 `platform=ig` |
| `roles.json` | 角色 Email 對應（`approvers`、`editors`）、預設登入角色（`viewer`）、角色顯示名稱、`allow_editor_routine_self_approve`、例行類別選項 | 角色名單不落程式碼，新增或調整人員只改設定檔 |
| `.env` | 時區、資料目錄（`SOCIAL_STATE_DIR`）、備份目錄（`SOCIAL_BACKUP_DIR`）、SSO Email 標頭名稱、通知介面（`NOTIFIER_DRIVER`）、R2／S3 貯體設定與背景排程器 Meta 權杖檔路徑 | 測試環境以 `SOCIAL_STATE_DIR` 指向暫存目錄完全隔離 |

---

## 三、決策地圖（Decision Map）

### A. 已定案架構

- **技術棧**：獨立部署之原生 PHP 8.3（`public/`、`lib/`）＋ Vanilla JS（`public/assets/`）＋ Python 3 背景排程腳本（`tools/social_dispatch.py`），零前端框架建置負擔，不依賴其他內部站台之函式庫或端點。
- **儲存層**：單檔 SQLite（`SOCIAL_STATE_DIR/social.sqlite`，WAL 模式、`busy_timeout = 5000`、`PRAGMA foreign_keys = ON`），Schema 落檔於 `db/schema.sql`。
- **圖片處理與生命週期**：
  - Instagram Graph API 容器要求公開可讀之 `.jpg` 網址。Web 後端接收圖片後驗證真實影像格式（限 JPEG／PNG／WebP，上限 8 MB），強制透過 PHP `gd`（或 `imagick`）重新編碼為乾淨 `.jpg`（洗除異常 EXIF／metadata），再上傳至設定的 S3／R2 相容物件儲存。
  - 檔名由系統產生不可預測之隨機鍵值 `social/YYYYMMDD-<12碼hex>.jpg`（貯體禁止公開 `ListObjects`）。驗證圖片 URL 可讀性時須帶 `User-Agent: facebookexternalhit/1.1`（避免被 CDN 防護擋下回 403）。
  - **物件清理規則**：
    - 退回修改（`pending_approval` → `draft`）或核可後改內容退回（`edit_after_approve`）：**保留**原圖片物件（編輯常僅微調文案），不刪圖。
    - 編輯主動「更換圖片」或「移除圖片」：檢查舊 `image_object_key` 未被其他貼文引用後即刪除遠端物件。
    - 貼文取消（→ `cancelled`）：若該 `image_object_key` 未被其他貼文引用，於取消流程中同步呼叫 R2／S3 DeleteObject 清理（若刪除 API 暫時失敗，記告警日誌但不阻擋取消，由每週排程回收已取消超過 7 天之孤兒物件）。
- **測試安全機制**：支援 `META_FB_UNPUBLISHED_TEST_MODE=true`（Facebook 使用 `published=false` 不公開測試）；Instagram 無草稿 API，正式環境首發前須經部署負責人明確啟用。

### B. 實作前使用者對齊項（3 題，附預設建議）

1. **例行貼文界定方式**：預設於編輯頁提供「例行貼文／非例行貼文」二選一，選例行時再選類別（由 `roles.json` 的 `routine_categories` 定義）。
2. **多粉專文案輸入**：預設一份主文案共用，同時提供「另填 IG 專用文案（選填）」折疊欄，方便調整網址與標籤。
3. **排程時間操作**：提供日期＋時間輸入（5 分鐘刻度）與可設定的常用快捷時間鈕（預設 09:00／12:00／19:00／21:00）。

### C. 關鍵技術取捨與維運規範

1. **SQLite 選型、磁碟位置與備份策略**：
   - **選型**：PHP Web 與 Python 排程器會同時讀寫狀態並執行發布前搶鎖，純 JSON 檔缺乏跨程序交易與原子鎖，易發生覆蓋或雙重發文；採 SQLite（WAL 模式）原生支援交易搶鎖與稽核條件篩選，免外部 DB 維運。
   - **本機磁碟限制**：`SOCIAL_STATE_DIR` **必須位於本機磁碟（Local Filesystem）**，嚴禁掛載於 NFS／SMB 等網路檔案系統，因 SQLite WAL 共享記憶體鎖（`-shm`）在網路磁碟不可靠，可能導致資料庫損毀。
   - **熱備份規範**：WAL 模式下**嚴禁直接以 `cp` 複製 `.sqlite` 檔**。須透過 `tools/backup_sqlite.sh` 呼叫 `sqlite3 "$DB" ".backup '$DEST'"`（或 `VACUUM INTO`）執行每日一次一致性熱備份，存入 `SOCIAL_BACKUP_DIR`（預設 `SOCIAL_STATE_DIR/backups/`，與線上 DB 分目錄並納入主機異地備份），保留最近 30 份並自動輪替清除舊檔。
   - **執行環境前置檢查**：部署目標主機與 CI 須預先驗證 PHP 8.3 已啟用 `pdo_sqlite` 與 `gd` 擴充套件（`php -m | grep -iE '^(pdo_sqlite|gd)$'`），作為 W1→W2 開工與上線前置驗收項目。
2. **送審通知與唯一身分來源**：
   - 核可與所有寫入動作的**唯一身分來源**為外層 Zero Trust／SSO 注入之 `AUTH_EMAIL_HEADER`。
   - 送審通知透過獨立可替換介面 `lib/notifier.php` 實作（支援 `none`／`webhook`／`email`／`telegram`，由 `.env` 的 `NOTIFIER_DRIVER` 設定），**外部通知一律只發送文字摘要與平台審核頁連結，不提供外部即時通訊按鈕直接核可**，避免繞過 SSO 產生第二個身分驗證來源。
   - 若未來版本確實需要 Telegram／即時通訊按鈕核可，須另立安全設計與審查（明確定義 `chat_id ↔ approver_email` 對應、callback HMAC 簽章、防重放與於 `social_audit_logs` 新增 `auth_source` 欄位）。
3. **FB／IG 統一單一路徑排程發布**：
   - 第一階段 **FB 與 IG 統一採「本機排程器到點直發（Local Scheduler Direct Dispatch）」單一路徑**：核可後不預先呼叫 Meta 建立 FB 原生遠端排程，由 `tools/social_dispatch.py` 每分鐘掃描 `status = 'scheduled'` 且 `scheduled_at <= now` 之 `pending` 目標，原子搶鎖後直接發布。
   - **選型理由**：徹底避免「平台已取消或修改、但 FB 遠端原生排程仍到點照發」的幽靈發文風險；同時消除 FB 10 分鐘原生排程門檻造成的雙軌分裂，並確保「發布前比對粉專最新 2 則貼文＋5 分鐘視窗」之防重發機制對 FB／IG 完全有效。
   - **未來擴充合約**：若後續版本改用 FB 原生遠端排程（`scheduled_remote`），必須先實作遠端 `DELETE /{remote_post_id}`（取消／退回）與 `POST /{remote_post_id}`（改時間），並強制於遠端 API 回應成功後才更新本地狀態，失敗則標記 `failed` 並發告警。

---

## 四、SQLite 資料模型（對齊 `db/schema.sql`）

檔案位置：`SOCIAL_STATE_DIR/social.sqlite`（啟用 `PRAGMA journal_mode = WAL;`、`PRAGMA busy_timeout = 5000;`、`PRAGMA foreign_keys = ON;`）。所有時間欄位統一採含時區 ISO 8601 字串（依 `APP_TIMEZONE`，如 `2026-12-10T19:00:00+08:00`）。

### 1. `social_posts`（貼文主表）

| 欄位 | 型別 | 說明 |
|---|---|---|
| `id` | `INTEGER PRIMARY KEY AUTOINCREMENT` | 貼文編號 |
| `title` | `TEXT NOT NULL` | 日曆識別標題（限 60 字） |
| `body` | `TEXT NOT NULL` | 主文案（儲存與發布前正規化段落空行 `\n\n`；若勾選 IG 且 `ig_body_override` 為空，亦受 IG 2,200 字上限檢查） |
| `ig_body_override` | `TEXT NOT NULL DEFAULT ''` | 選填；非空時 IG 改用此文案（上限 2,200 字） |
| `link_url` | `TEXT NOT NULL DEFAULT ''` | 選填；僅供 FB 附加連結（限 `https://`） |
| `image_object_key` | `TEXT NOT NULL DEFAULT ''` | 物件儲存鍵值，例：`social/20261210-a1b2c3d4e5f6.jpg` |
| `image_public_url` | `TEXT NOT NULL DEFAULT ''` | 圖片公開網址（限 `.jpg`） |
| `is_routine` | `INTEGER NOT NULL DEFAULT 0` | `1`＝例行貼文、`0`＝非例行貼文 |
| `routine_category` | `TEXT NOT NULL DEFAULT ''` | 例行類別代碼（對應 `roles.json`；非例行時為空字串） |
| `status` | `TEXT NOT NULL` | `draft` / `pending_approval` / `scheduled` / `publishing` / `published` / `partial_failed` / `failed` / `cancelled` |
| `scheduled_at` | `TEXT NOT NULL` | 預定發布時間（ISO 8601 含時區） |
| `created_by` | `TEXT NOT NULL` | 建立者 Email（小寫） |
| `updated_by` | `TEXT NOT NULL` | 最後修改者 Email（小寫） |
| `submitted_at` | `TEXT NOT NULL DEFAULT ''` | 送審時間 |
| `approved_by` | `TEXT NOT NULL DEFAULT ''` | 核可者 Email（小寫） |
| `approved_at` | `TEXT NOT NULL DEFAULT ''` | 核可時間 |
| `approval_type` | `TEXT NOT NULL DEFAULT ''` | `self_routine`（例行自核）或 `approver`（核可人核可） |
| `rejected_reason` | `TEXT NOT NULL DEFAULT ''` | 退回原因（退回至 `draft` 時必填） |
| `created_at` | `TEXT NOT NULL` | 建立時間 |
| `updated_at` | `TEXT NOT NULL` | 更新時間 |

> 註：第一階段因採單一路徑本機排程，核可完成即直接進入 `scheduled` 狀態等待到點發布，不需額外切分中間過渡狀態。

### 2. `social_post_targets`（各粉專／平台發布目標表）

| 欄位 | 型別 | 說明 |
|---|---|---|
| `id` | `INTEGER PRIMARY KEY AUTOINCREMENT` | 目標編號 |
| `post_id` | `INTEGER NOT NULL REFERENCES social_posts(id) ON DELETE CASCADE` | 對應貼文 |
| `channel_key` | `TEXT NOT NULL` | 對應 `channels.json` 之 `key` |
| `platform` | `TEXT NOT NULL` | `fb` / `ig` |
| `target_status` | `TEXT NOT NULL` | `pending` / `dispatching` / `published` / `failed` / `cancelled` |
| `idempotency_key` | `TEXT NOT NULL UNIQUE` | `post_{post_id}_{channel_key}_{platform}`，防重複建立與重發 |
| `attempt_count` | `INTEGER NOT NULL DEFAULT 0` | 嘗試次數（自動重試上限 2 次＝初發＋重試 1 次） |
| `remote_container_id` | `TEXT NOT NULL DEFAULT ''` | IG 兩階段建置之 container ID |
| `remote_post_id` | `TEXT NOT NULL DEFAULT ''` | FB／IG 回傳貼文 ID |
| `error_code` | `TEXT NOT NULL DEFAULT ''` | 錯誤碼（不含權杖） |
| `error_message` | `TEXT NOT NULL DEFAULT ''` | 遮罩後之錯誤摘要 |
| `published_at` | `TEXT NOT NULL DEFAULT ''` | 實際發布時間 |
| `last_attempt_at` | `TEXT NOT NULL DEFAULT ''` | 最後嘗試時間 |

### 3. `social_audit_logs`（資料庫層級不可變稽核表）

| 欄位 | 型別 | 說明 |
|---|---|---|
| `id` | `INTEGER PRIMARY KEY AUTOINCREMENT` | 紀錄編號 |
| `post_id` | `INTEGER NOT NULL` | 對應貼文 |
| `actor_email` | `TEXT NOT NULL` | 操作者 Email（或 `system@local`） |
| `actor_role` | `TEXT NOT NULL` | `approver` / `editor` / `system` |
| `action` | `TEXT NOT NULL` | `create` / `edit` / `submit` / `approve_self` / `approve_approver` / `reject` / `edit_after_approve` / `reschedule` / `cancel` / `dispatch_ok` / `dispatch_fail` / `retry` |
| `from_status` | `TEXT NOT NULL DEFAULT ''` | 原狀態 |
| `to_status` | `TEXT NOT NULL DEFAULT ''` | 新狀態 |
| `note` | `TEXT NOT NULL DEFAULT ''` | 補充說明、退回原因、異動欄位摘要或舊→新排程時間 |
| `created_at` | `TEXT NOT NULL` | 發生時間 |

**不可變強制機制（已實作於 `db/schema.sql` 並由 `tests/test_schema.py` 驗證）**：
- 建立兩個 SQLite Trigger：`trg_social_audit_logs_no_update`（`BEFORE UPDATE ON social_audit_logs`）與 `trg_social_audit_logs_no_delete`（`BEFORE DELETE ON social_audit_logs`），一律執行 `SELECT RAISE(ABORT, ...)`，在資料庫層級保證只可追加（append-only），無法竄改或刪除既有稽核列。

---

## 五、狀態機與防呆規則

```text
[draft]
  ├── (非例行送審) ────────────────────────────────────▶ [pending_approval]
  │                                                        ├── (核可人核可) ──────────────▶ [scheduled]
  │                                                        └── (核可人退回，必填原因) ───▶ [draft]
  └── (例行貼文自核或核可人直接核可) ──────────────────▶ [scheduled]

[scheduled]
  ├── (任一內容欄位變更) ── 清空核可資訊、記 edit_after_approve ──▶ [draft]（非例行須重送審）
  ├── (僅改排程時間：核可人直接改 / 編輯僅限自核貼文) ── 記 reschedule ──▶ [scheduled]
  ├── (僅改排程時間：編輯改核可人核可之非例行貼文) ── 記 edit_after_approve ──▶ [draft]
  ├── (發布前取消，確認無目標 dispatching) ── 記 cancel ＋清未引用圖 ──▶ [cancelled]
  └── (到點由排程器單一交易鎖定 dispatching) ───────────▶ [publishing]
                                                             ├── (全目標成功) ──▶ [published]
                                                             └── (部分或全失敗) ▶ [partial_failed / failed]

[partial_failed / failed]
  ├── (自動重試 1 次，僅重發 failed 目標) ──▶ [published] 或維持 [partial_failed / failed]＋告警
  └── (人工重試，僅將 failed 目標重設為 pending，不重發 published 目標) ──▶ [scheduled]
```

### 關鍵防呆規則

1. **核可後修改內容防護**：
   - 貼文進入 `scheduled` 後，凡修改 `title`、`body`、`ig_body_override`、`link_url`、圖片、發布目標清單、`is_routine` 或 `routine_category` 任一欄位，後端一律強制將狀態退回 `draft`，清空 `approved_by`、`approved_at`、`approval_type`，並於 `social_audit_logs` 記錄 `edit_after_approve`（附異動欄位清單）。
   - 僅變更 `scheduled_at` 時：`approver` 可直接調整並記 `reschedule`；`editor` 僅可直接調整 `approval_type = 'self_routine'` 之貼文（記 `reschedule`），若欲調整 `approval_type = 'approver'` 之非例行貼文時間，一律退回 `draft` 重送審（記 `edit_after_approve`）。
   - 貼文處於 `publishing`、`published`、`partial_failed`、`failed` 或 `cancelled` 時，禁止編輯內容或時間（回 `409 Conflict`）。
2. **取消／退回與搶鎖互斥**：
   - 取消、退回 `draft` 或改時間均在 SQLite `BEGIN IMMEDIATE` 交易中執行：先確認無任何目標處於 `dispatching`（否則回 `409 Conflict` 提示「貼文正在發布中，無法取消或修改」），確認後再原子更新狀態。因第一階段無 FB 遠端預先排程，交易完成即 100% 保證不會發出。
3. **IG 必帶圖與有效文案 2,200 字上限**：
   - 勾選任一 IG 平台時，無有效 `.jpg` 圖片前後端皆阻擋並提示原因。
   - 勾選任一 IG 平台時，計算**實際送往 IG 之有效文案**（`ig_body_override !== ''` 取 `ig_body_override`，否則取 `body`），前後端一律檢查字元數 `<= 2,200`（依 Unicode 字元數 `mb_strlen` 計算），超過即阻擋送出並顯示目前字數。
4. **FB 同時帶圖片與 `link_url` 的發布行為**：
   - **有圖片＋有 `link_url`**：呼叫 FB 相片貼文端點（`/{page_id}/photos`），系統自動於文案末段空一行附上 `link_url`（若文案已含完全相同之 `link_url` 則不重複附加）；編輯頁即時提示「已附圖片時，FB 將發相片貼文並把連結附於文末，不產生連結預覽卡」。
   - **無圖片＋有 `link_url`**：呼叫 FB 連結貼文端點（`/{page_id}/feed` 帶 `link` 參數），產生連結預覽卡。
   - **無圖片＋無 `link_url`**：呼叫 FB 純文字貼文端點（`/{page_id}/feed`）。
   - **IG**：忽略 `link_url`，一律僅發圖片＋IG 有效文案。
5. **未啟用 IG 之粉專不可送出 IG 目標**：後端嚴格對照 `channels.json`，若 `ig_enabled !== true` 直接回 `400`。
6. **冪等與防重發**：
   - 背景排程器先以單一 SQLite `BEGIN IMMEDIATE` 交易原子搶鎖（`WHERE target_status = 'pending' AND post.status = 'scheduled' AND post.scheduled_at <= now` → `'dispatching'`），取得鎖才呼叫 Meta Graph API。
   - 發布前查詢該粉專最新 2 則貼文比對文案前綴與 5 分鐘視窗，避免因網路逾時造成重複發文。
   - Instagram 已發布 media 無法透過 Graph API 刪除；container 建置後若 publish 逾時，重試時須先查詢 `remote_container_id` 狀態而非無腦重建。

---

## 六、權限矩陣與安全邊界

### 身分判別

- 應用程式僅監聽本機反向代理（如 `127.0.0.1`），外層由 Zero Trust／SSO（如 Cloudflare Access）驗證，透過設定的 `AUTH_EMAIL_HEADER`（預設 `HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL`）取得登入者 Email，此為**唯一身分來源**。
- Email 經 `strtolower(trim(...))` 並驗證符合 `AUTH_ALLOWED_EMAIL_DOMAIN`。
- **無 Email 標頭（含服務權杖 Service Token）**：一律視為無權核可與無權寫入，所有寫入與核可端點強制回 `403`。

| 操作 | `approver` | `editor` | `viewer` | `service_token`（無 Email） |
|---|---|---|---|---|
| 檢視發文日曆與貼文列表 | ✅ | ✅ | ✅ | 預設 ❌ 403 |
| 檢視稽核紀錄（支援篩選 `approval_type=self_routine` 與類別） | ✅ | ✅ | ✅ | ❌ 403 |
| 新增／編輯草稿、上傳圖片 | ✅ | ✅ | ❌ 403 | ❌ 403 |
| 例行貼文自核（受 `allow_editor_routine_self_approve` 控制） | ✅ | ✅ | ❌ 403 | ❌ 403 |
| 非例行貼文送交核可 | ✅ | ✅ | ❌ 403 | ❌ 403 |
| 核可／退回非例行貼文 | ✅ | ❌ 403 | ❌ 403 | ❌ 403 |
| 修改已核可貼文內容（強制退回 `draft`＋記 `edit_after_approve`） | ✅ | ✅（限本人建立或例行貼文） | ❌ 403 | ❌ 403 |
| 直接調整已核可貼文時間（不退回 `draft`） | ✅ | 僅限 `self_routine`；`approver` 核可者須退回 `draft` | ❌ 403 | ❌ 403 |
| 失敗重試／取消排程 | ✅ | ✅（限本人建立或例行貼文） | ❌ 403 | ❌ 403 |

### 憑證與輸入安全

1. **最小權限隔離**：Meta 系統用戶權杖僅由背景排程器（`tools/social_dispatch.py`）從受保護檔案（`chmod 600`）讀取，**不暴露給 Web PHP 程序**；Web PHP 僅具圖片上傳（R2／S3）與資料庫讀寫權限。
2. **CSRF／XSS／SQLi**：寫入端點強制驗證同源 `Origin`／`Referer`（對照 `APP_BASE_URL`）與 CSRF token（由專案內建 `lib/html.php` 提供）；HTML 輸出全面走專案內建 `h()`（`htmlspecialchars(..., ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8')`）；SQL 全部走 prepared statements。
3. **日誌遮罩**：所有 API 錯誤存入 SQLite 或 log 前，遮罩 `access_token` 與長憑證字串。

---

## 七、各階段交付範圍與完成判準（Definition of Done）

| 階段 | 目標版本 | 交付範圍 | 完成判準（全部通過始可結案並進下一階段） |
|---|---|---|---|
| **W1** | `v0.1.x` | 獨立開源骨架、外部設定範本、唯一技術規格、SQLite Schema 與不可變 Trigger、去識別化互動草圖、CI 範本 | 1. 本規格通過開發前冷讀審查（必修全解、應修皆有處理）。<br>2. 四份外部設定範本（`site`/`channels`/`roles`/`.env`）含 `schema_version` 且通過 `tests/test_config_examples.py`。<br>3. `db/schema.sql` 落檔且 `tests/test_schema.py` 驗證稽核表 `UPDATE`/`DELETE` 遭 Trigger 阻擋。<br>4. `docs/wireframe-w1.html` 完成 1440px／390px／375px／320px 無橫向捲軸與使用者對齊回饋彙整。<br>5. `bash tools/check.sh` 全綠，且公開 repo 零私有設定／金鑰（`gitleaks` 過關）。 |
| **W2** | `v0.2.x` | 獨立 PHP 程式骨架、設定檔載入、貼文編輯頁、圖片驗真轉 `.jpg` 上傳 R2／S3、週／清單發文日曆 | 1. 介面樣式與粉專清單完全自 `SOCIAL_CONFIG_DIR` 注入，不修改核心檔即可換品牌。<br>2. 編輯頁實作段落正規化、IG 必帶圖與 2,200 字有效文案檢查、FB 有圖＋連結提示、圖片驗真重編碼 `.jpg`。<br>3. 以暫存 `SOCIAL_STATE_DIR` 執行 PHP／Python 自動化測試全綠。<br>4. `tools/check.sh` 綠燈且通過跨模型程式碼審查（記錄完整 40 碼 SHA）。 |
| **W3** | `v0.3.x` | SSO Email 角色權限、CSRF 守衛、分級核可／退回、核可後修改退回 `draft`、稽核查詢頁與可替換通知介面 | 1. 權限測試涵蓋 `approver`/`editor`/`viewer`/`service_token`（服務權杖全寫入端點 403）。<br>2. 狀態機測試涵蓋送審、核可、退回（無原因擋下）、`edit_after_approve`、`reschedule`、取消清未引用圖。<br>3. 稽核查詢頁支援依 `approval_type=self_routine` 篩選並顯示 `routine_category`，且 DB Trigger 測試持續綠燈。<br>4. `lib/notifier.php` 僅送通知＋連結（無外部核可繞過）。<br>5. `tools/check.sh` 綠燈且通過跨模型審查。 |
| **W4** | `v1.0.0` | `tools/social_dispatch.py` 單一路徑到點發布引擎、`tools/backup_sqlite.sh` 熱備份腳本、安全與上線驗收 | 1. 發布引擎通過原子搶鎖、最新 2 則＋5 分鐘防重發、FB 有圖＋連結／純連結／純文三情境、IG container 狀態重查、自動重試 1 次與權杖遮罩單元測試。<br>2. `--dry-run` 與 `META_FB_UNPUBLISHED_TEST_MODE=true` 實測通過；IG 正式首發經部署負責人核可。<br>3. 部署主機確認 PHP 8.3 `pdo_sqlite`＋`gd`、本機磁碟存放 DB、每日熱備份實測還原可用。<br>4. 完成跨模型審查、紅隊安全檢查、介面驗收與上線檢查，切版 `v1.0.0` 並完成組織主機／網址登記。 |

---

## 八、獨立開源專案架構與檔案落點

本專案為完全獨立之開源程式庫，不依賴任何外部管理站台之共用檔案；`h()`、CSRF、通知介面均由本倉庫自行提供：

```text
social-scheduler/
├── VERSION                         # SemVer 版本號（與 CHANGELOG.md 同步）
├── CHANGELOG.md                    # 版本變更紀錄
├── LICENSE                         # MIT License
├── .env.example                    # 執行環境變數範本（含 SOCIAL_BACKUP_DIR、NOTIFIER_DRIVER）
├── config/
│   ├── site.example.json           # 品牌與主題 CSS token 範本（schema_version=1）
│   ├── channels.example.json       # 粉專與 FB/IG 啟用設定範本（schema_version=1）
│   ├── roles.example.json          # 角色與例行類別範本（schema_version=1）
│   └── local/                      # 組織本機覆寫目錄（.gitignore 排除，不進版控）
├── db/
│   └── schema.sql                  # SQLite Schema（含 social_audit_logs 不可變 Trigger）
├── lib/                            # W2–W3：原生 PHP 核心模組（零外部框架依賴）
│   ├── config.php                  # 載入 .env 與 SOCIAL_CONFIG_DIR JSON 並驗證 schema_version
│   ├── html.php                    # 專案內建 h() XSS 跳脫、主題 CSS 輸出、CSRF token 產生與驗證
│   ├── auth.php                    # AUTH_EMAIL_HEADER 解析、網域檢查、角色對應與 403 守衛
│   ├── store.php                   # SQLite WAL 連線、交易狀態機、核可後改動防護與稽核寫入
│   ├── media.php                   # 圖片格式驗真、gd 重編碼 .jpg、S3/R2 上傳與孤兒清理
│   └── notifier.php                # 可替換送審通知介面（none/webhook/email/telegram，純通知＋連結）
├── public/                         # W2–W3：Web 入口（僅監聽本機反代，由外層 SSO 保護）
│   ├── index.php                   # 貼文編輯、發文日曆、待核可與稽核查詢主頁
│   ├── api.php                     # 同源 JSON API（草稿、上傳、送審、核可、退回、改時、取消、重試）
│   └── assets/
│       ├── app.css                 # 以 site.json CSS custom properties 驅動之響應式樣式
│       └── app.js                  # Vanilla JS 前端互動與防呆檢查
├── tools/
│   ├── check.sh                    # 本機與 CI 整合檢查（語法、測試、版本一致性、防密鑰進版控）
│   ├── social_dispatch.py          # W4：每分鐘到點排程發布腳本（單一路徑直發 FB/IG、防重發、重試）
│   └── backup_sqlite.sh            # W4：SQLite WAL 安全熱備份與 30 天輪替清理
├── docs/
│   ├── w1-spec.md                  # 本文件（唯一權威技術規格）
│   ├── wireframe-w1.html           # 去識別化互動畫面草圖
│   └── ci-checks.example.yml       # GitHub Actions CI 與 gitleaks 掃描範本
└── tests/
    ├── test_config_examples.py     # W1：設定範本、schema_version、VERSION/CHANGELOG 一致性測試
    ├── test_schema.py              # W1：SQLite Schema、外鍵、冪等鍵唯一性與稽核不可變 Trigger 測試
    ├── test_auth.php               # W3：角色權限矩陣與 service_token 403 測試
    ├── test_store.php              # W2–W3：狀態機、edit_after_approve、reschedule、稽核查詢測試
    └── test_dispatch.py            # W4：搶鎖冪等、FB 有圖＋連結、IG container 重試與權杖遮罩測試
```
