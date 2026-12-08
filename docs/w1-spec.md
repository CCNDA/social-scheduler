# Social Scheduler — Phase 1 (W1) 技術規格與決策地圖

- **版本**：`v0.1.0`（W1 規格與互動草圖）
- **授權**：MIT License
- **目標讀者**：開發者、部署管理員、產品與介面審查者
- **核心原則**：開源核心程式碼與各組織專屬設定（品牌視覺、粉專清單、角色名單、憑證）完全分離；所有介面與背景排程皆由外部設定檔驅動。

---

## 一、第一階段範圍與邊界

1. **核心目標**：讓非技術背景的社群編輯在瀏覽器（含手機 390px 寬度）即可獨立完成「寫貼文 → 上傳圖片 → 選粉專與排程時間 → 例行自核或送核可人審核 → 到點自動發布」。
2. **第一階段納入功能**：
   - **貼文編輯與手機預覽**：多粉專勾選、FB／IG 平台獨立開關、文案自動保留段落空行、選填 IG 專用文案、圖片上傳轉 `.jpg` 與手機預覽。
   - **發文日曆**：週檢視（手機自動轉單欄逐日清單）與全部清單檢視。
   - **分級核可與稽核紀錄**：例行貼文可由授權編輯自核，非例行貼文送核可人審核（可核可或填原因退回草稿），並完整保存不可變稽核表供每週查閱。
   - **原生 Meta Graph API 發布引擎**：由背景排程器直接呼叫 Meta Graph API（不依賴第三方社群排程 SaaS 或外部 workflow 工具）。
3. **明確不納入第一階段（留後續階段）**：
   - 統一收件匣（留言／私訊回覆）、成效分析報表、建議發文時段 → 第二階段以後。
   - 社群聆聽、付費廣告投放 → 不在目標範圍。
   - 無官方排程 API 之網頁端平台（如 X／LinkedIn／YouTube Community／WhatsApp Channel）→ 由各組織既有流程銜接。

---

## 二、外部模板與設定檔分離設計

所有組織專屬檔案皆放於 `SOCIAL_CONFIG_DIR`（預設 `config/local/`，由 `.gitignore` 排除，絕不提交公開 repo）。每個設定檔均含 `schema_version` 欄位；程式啟動時檢查版本，若不相容直接顯示明確錯誤而非靜默失敗。

| 檔案（範本位於 `config/*.example.json`） | 說明 | 升級相容性 |
|---|---|---|
| `site.json` | 組織名稱、網站標題、Logo URL、頁尾版權、品牌配色 CSS token（`brand`、`ink`、`muted`、`bg`、`card`、`accent`、`danger`、`ok`、`font_sans`）與常用排程時段 | 程式於 `<head>` 輸出 CSS custom properties，換品牌免改任何 PHP／CSS／JS |
| `channels.json` | 粉專清單（`key`、`name`、`fb_page_id`、`fb_enabled`、`ig_enabled`、`ig_business_id`、`ig_username`、`note`） | 依設定動態控制各粉專是否開放 IG；未綁定 IG 的粉專自動標示「無 IG」並由後端拒絕 `platform=ig` |
| `roles.json` | 角色 Email 對應（`approvers`、`editors`）、預設登入角色（`viewer`）、核可人顯示名稱、`allow_editor_routine_self_approve`、例行類別選項 | 角色名單不落程式碼，新增或調整編輯人員只改設定檔 |
| `.env` | 時區、資料目錄（`SOCIAL_STATE_DIR`）、SSO Email 標頭名稱、R2／S3 貯體設定與背景排程器 Meta 權杖檔路徑 | 測試環境以 `SOCIAL_STATE_DIR` 指向暫存目錄完全隔離 |

---

## 三、決策地圖（Decision Map）

### A. 已定案架構

- **技術棧**：原生 PHP 8.3（`public/`、`lib/`）＋ Vanilla JS（`public/assets/`）＋ Python 3 背景排程腳本（`tools/social_dispatch.py`），零前端框架建置負擔，易於非營利組織長期維運。
- **儲存層**：單檔 SQLite（`SOCIAL_STATE_DIR/social.sqlite`，WAL 模式、`busy_timeout = 5000`）。
  - 理由：兼顧 PHP Web 與 Python 排程器併發讀寫安全、支援單一交易 `dispatching` 冪等鎖、方便稽核清單查詢，且 PHP 8.3 `pdo_sqlite` 與 Python `sqlite3` 原生支援免裝外部資料庫伺服器。
- **圖片處理**：Instagram Graph API 容器要求公開可讀之 `.jpg` 網址。Web 後端接收圖片後驗證真實影像格式（限 JPEG／PNG／WebP，上限 8 MB），強制重新編碼為乾淨 `.jpg`（移除異常 EXIF／metadata）再上傳至設定的 S3／R2 相容物件儲存，檔名由系統產生 `social/YYYYMMDD-<12碼hex>.jpg`。驗證圖片 URL 可讀性時須帶 `User-Agent: facebookexternalhit/1.1`（避免被 CDN 防護擋下回 403）。
- **測試安全機制**：支援 `META_FB_UNPUBLISHED_TEST_MODE=true`（Facebook 使用 `published=false` 不公開測試）；Instagram 無草稿 API，正式環境首發前須經部署負責人明確啟用。

### B. 實作前使用者對齊項（3 題，附預設建議）

1. **例行貼文界定方式**：預設於編輯頁提供「例行貼文／非例行貼文」二選一，選例行時再選類別（由 `roles.json` 的 `routine_categories` 定義）。
2. **多粉專文案輸入**：預設一份主文案共用，同時提供「另填 IG 專用文案（選填）」折疊欄，方便調整網址與標籤。
3. **排程時間操作**：提供日期＋時間輸入（5 分鐘刻度）與可設定的常用快捷時間鈕（預設 09:00／12:00／19:00／21:00）。

---

## 四、SQLite 資料模型（Schema 草案）

檔案位置：`SOCIAL_STATE_DIR/social.sqlite`。時間欄位統一採含時區 ISO 8601 字串（依 `APP_TIMEZONE`）。

### 1. `social_posts`（貼文主表）

| 欄位 | 型別 | 說明 |
|---|---|---|
| `id` | `INTEGER PRIMARY KEY AUTOINCREMENT` | 貼文編號 |
| `title` | `TEXT NOT NULL` | 日曆識別標題（限 60 字） |
| `body` | `TEXT NOT NULL` | 主文案（儲存與發布前正規化段落空行 `\n\n`） |
| `ig_body_override` | `TEXT DEFAULT ''` | 選填；非空時 IG 改用此文案（上限 2,200 字） |
| `link_url` | `TEXT DEFAULT ''` | 選填；僅供 FB 附加連結（限 `https://`） |
| `image_object_key` | `TEXT DEFAULT ''` | 物件儲存鍵值，例：`social/20261210-a1b2c3d4e5f6.jpg` |
| `image_public_url` | `TEXT DEFAULT ''` | 圖片公開網址（限 `.jpg`） |
| `is_routine` | `INTEGER NOT NULL DEFAULT 0` | `1`＝例行貼文、`0`＝非例行貼文 |
| `routine_category` | `TEXT DEFAULT ''` | 例行類別代碼（對應 `roles.json`） |
| `status` | `TEXT NOT NULL` | `draft` / `pending_approval` / `approved` / `scheduled` / `publishing` / `published` / `partial_failed` / `failed` / `cancelled` |
| `scheduled_at` | `TEXT NOT NULL` | 預定發布時間（ISO 8601） |
| `created_by` | `TEXT NOT NULL` | 建立者 Email（小寫） |
| `updated_by` | `TEXT NOT NULL` | 最後修改者 Email |
| `submitted_at` | `TEXT DEFAULT ''` | 送審時間 |
| `approved_by` | `TEXT DEFAULT ''` | 核可者 Email |
| `approved_at` | `TEXT DEFAULT ''` | 核可時間 |
| `approval_type` | `TEXT DEFAULT ''` | `self_routine`（例行自核）或 `approver`（核可人核可） |
| `rejected_reason` | `TEXT DEFAULT ''` | 退回原因（退回至 `draft` 時必填） |
| `created_at` | `TEXT NOT NULL` | 建立時間 |
| `updated_at` | `TEXT NOT NULL` | 更新時間 |

### 2. `social_post_targets`（各粉專／平台發布目標表）

| 欄位 | 型別 | 說明 |
|---|---|---|
| `id` | `INTEGER PRIMARY KEY AUTOINCREMENT` | 目標編號 |
| `post_id` | `INTEGER NOT NULL REFERENCES social_posts(id)` | 對應貼文 |
| `channel_key` | `TEXT NOT NULL` | 對應 `channels.json` 之 `key` |
| `platform` | `TEXT NOT NULL` | `fb` / `ig` |
| `target_status` | `TEXT NOT NULL` | `pending` / `scheduled_remote` / `dispatching` / `published` / `failed` / `cancelled` |
| `idempotency_key` | `TEXT NOT NULL UNIQUE` | `post_{post_id}_{channel_key}_{platform}`，防重複建立與重發 |
| `attempt_count` | `INTEGER NOT NULL DEFAULT 0` | 嘗試次數（自動重試上限 2 次＝初發＋重試 1 次） |
| `remote_container_id` | `TEXT DEFAULT ''` | IG 兩階段建置之 container ID |
| `remote_post_id` | `TEXT DEFAULT ''` | FB／IG 回傳貼文 ID |
| `error_code` | `TEXT DEFAULT ''` | 錯誤碼（不含權杖） |
| `error_message` | `TEXT DEFAULT ''` | 遮罩後之錯誤摘要 |
| `published_at` | `TEXT DEFAULT ''` | 實際發布時間 |
| `last_attempt_at` | `TEXT DEFAULT ''` | 最後嘗試時間 |

### 3. `social_audit_logs`（不可變稽核表）

| 欄位 | 型別 | 說明 |
|---|---|---|
| `id` | `INTEGER PRIMARY KEY AUTOINCREMENT` | 紀錄編號 |
| `post_id` | `INTEGER NOT NULL` | 對應貼文 |
| `actor_email` | `TEXT NOT NULL` | 操作者 Email |
| `actor_role` | `TEXT NOT NULL` | `approver` / `editor` / `system` |
| `action` | `TEXT NOT NULL` | `create` / `edit` / `submit` / `approve_self` / `approve_approver` / `reject` / `cancel` / `dispatch_ok` / `dispatch_fail` / `retry` |
| `from_status` | `TEXT DEFAULT ''` | 原狀態 |
| `to_status` | `TEXT DEFAULT ''` | 新狀態 |
| `note` | `TEXT DEFAULT ''` | 補充說明或退回原因 |
| `created_at` | `TEXT NOT NULL` | 發生時間 |

---

## 五、狀態機與防呆規則

```text
[draft]
  ├── (非例行送審) ────────────────▶ [pending_approval]
  │                                    ├── (核可人核可) ──▶ [approved]
  │                                    └── (核可人退回，必填原因) ──▶ [draft]
  └── (例行貼文自核或核可人直接核可) ─▶ [approved]

[approved]
  ├── (寫入 FB 原生排程 / 等 IG 到點) ──▶ [scheduled]
  │                                        └── (單一交易鎖定 dispatching) ──▶ [published]
  │                                                                      └──▶ [partial_failed / failed]
  └── (發布前抽回 / 取消) ──────────────▶ [cancelled] 或回 [draft]

[partial_failed / failed]
  ├── (自動重試 1 次) ──▶ [published] 或維持 [failed]＋通知告警
  └── (人工重試僅重發失敗目標，不重發已成功目標) ──▶ [approved]
```

### 關鍵防呆

1. **IG 必帶圖**：勾選任一 IG 平台時，無有效 `.jpg` 圖片前後端皆阻擋並提示原因。
2. **未啟用 IG 之粉專不可送出 IG 目標**：後端嚴格對照 `channels.json`，若 `ig_enabled !== true` 直接回 `400`。
3. **冪等與防重發**：
   - 背景排程器先以單一 SQLite transaction 原子搶鎖（`WHERE target_status IN ('pending','scheduled_remote')` → `'dispatching'`），取得鎖才呼叫 API。
   - 發布前查詢該粉專最新 2 則貼文比對文案前綴與 5 分鐘視窗，避免重複發文。
   - Instagram 已發布 media 無法透過 Graph API 刪除；container 建置後若 publish 逾時，重試時須先檢查 container 狀態。
4. **FB 原生排程時間門檻**：Meta Graph API 規定排程時間須介於「現在起 10 分鐘後～30 天內」；不足 10 分鐘者由排程器到點直接發或請核可人調整時間。

---

## 六、權限矩陣與安全邊界

### 身分判別

- 應用程式僅監聽本機反向代理，外層由 Zero Trust／SSO（如 Cloudflare Access）驗證，透過設定的 `AUTH_EMAIL_HEADER`（預設 `HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL`）取得登入者 Email。
- Email 經 `strtolower(trim(...))` 並驗證符合 `AUTH_ALLOWED_EMAIL_DOMAIN`。
- **無 Email 標頭（含服務權杖 Service Token）**：一律視為無權核可與無權寫入，所有寫入與核可端點強制回 `403`。

| 操作 | `approver` | `editor` | `viewer` | `service_token`（無 Email） |
|---|---|---|---|---|
| 檢視發文日曆與貼文列表 | ✅ | ✅ | ✅ | 預設 ❌ 403 |
| 檢視稽核與自核紀錄 | ✅ | ✅ | ✅ | ❌ 403 |
| 新增／編輯草稿、上傳圖片 | ✅ | ✅ | ❌ 403 | ❌ 403 |
| 例行貼文自核（受設定開關控制） | ✅ | ✅ | ❌ 403 | ❌ 403 |
| 非例行貼文送交核可 | ✅ | ✅ | ❌ 403 | ❌ 403 |
| 核可／退回非例行貼文 | ✅ | ❌ 403 | ❌ 403 | ❌ 403 |
| 失敗重試／取消排程 | ✅ | ✅（限本人建立或例行貼文） | ❌ 403 | ❌ 403 |

### 憑證與輸入安全

1. **最小權限隔離**：Meta 系統用戶權杖僅由背景排程器（`tools/social_dispatch.py`）從受保護檔案（`chmod 600`）讀取，**不暴露給 Web PHP 程序**；Web PHP 僅具圖片上傳權限。
2. **CSRF／XSS／SQLi**：寫入端點強制驗證同源 `Origin`／`Referer` 與 CSRF token；HTML 輸出全面 `htmlspecialchars(..., ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8')`；SQL 全部走 prepared statements。
3. **日誌遮罩**：所有 API 錯誤存入 SQLite 或 log 前，遮罩 `access_token` 與長憑證字串。

---

## 七、版本控制與開發節奏

- **W1（`v0.1.0`）**：開源骨架、外部模板／設定檔範本、規格與去識別化互動草圖、CI 與 `gitleaks` 守衛。
- **W2（`v0.2.0`）**：貼文編輯頁、圖片 R2／S3 上傳、月／週發文日曆與假資料隔離測試。
- **W3（`v0.3.0`）**：SSO Email 角色權限、分級核可流程、退回與不可變稽核紀錄查詢。
- **W4（`v1.0.0`）**：`tools/social_dispatch.py` Graph API 發布引擎、冪等重試、安全與介面驗收後正式發布。
