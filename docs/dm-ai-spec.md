# Social Scheduler — 私訊 AI 客服模組規格（v0.3.0-draft）

> 對應專案：Social Scheduler 第二階段（私訊 AI 客服模組，Asana `1221265922038640`）  
> 承接基準：`main`（W1 定版規格 `docs/w1-spec.md` v0.1.1、`db/schema.sql`）  
> 規格效力：**本文件取代 12/8 規格檔的 n8n 段**（依秘書長 11/15 自建裁示與 12/16 開工對齊確認，全案採原生模組、不接 n8n）。  
> 性質：開源通用模組，所有組織 FAQ 答案庫、通道憑證與通知對象（含 bot 權杖與 chat id）均抽離至外部 `SOCIAL_CONFIG_DIR` 與主機 `.env`，不進公開版本庫。

---

## 一、架構定位與 W1 銜接

1. **獨立原生模組（不依賴 n8n，取代 12/8 規格檔的 n8n 段）**：延續 W1 獨立開源架構（PHP 8.3＋SQLite WAL＋Python 3），本模組作為 `social-scheduler` 第二階段原生元件，與排程引擎共用本機 SQLite WAL 狀態庫（`SOCIAL_STATE_DIR/social.sqlite`）與外部設定目錄（`SOCIAL_CONFIG_DIR`）。
2. **嚴格地端留存與最小送出（個資紅線）**：
   - 所有私訊原文與個資僅留存於協會／組織自管主機的本機 SQLite，絕不外送任何第三方客服平台或雲端日誌服務。
   - 呼叫分類模型時，**僅送分類所需之純文字訊息與已啟用 FAQ 目錄，不帶對方帳號 ID、顯示名稱或其他個資欄位**；模型回應不另存外部紀錄。
   - 安全紅線硬規則在分類模型之前先行攔截，凡含身分證、手機／市話、Email、地址、銀行帳號者直接轉真人，連分類模型都不送。
3. **三管道與漸進啟用（第一階段先開 FB＋IG）**：
   - 模組本身支援 `fb`、`ig`、`line` 三種私訊來源，各管道透過外部設定檔 `dm_channels.json` 獨立開關。
   - **第一階段不納入 LINE**（先啟用 `fb`＋`ig`，預設範本 `line.enabled = false`）。
   - **LINE 既有橋接約束**：既有官方帳號 `@ccnda` 的 Webhook 已接於 Cloudflare Worker `ccnda-line-bridge`（驗簽後寫入 KV 供巡檢讀取），單一頻道僅能設定一個 Webhook 網址，後續納入 LINE 時**不可直接修改 `@ccnda` Webhook 網址**，須改由 `ccnda-line-bridge` 轉送至本模組。LINE 是否於 12/26 前併做及原完成條件是否調整至第二階段，已由小秘排入 12/17 熊哥決策佇列。
4. **Webhook 測試主機與存取邊界**：
   - 測試端點與 `social-scheduler` dev 測試站部署於同一台主機（主機選址以小芯確認為準，**不放 `vm04` 官網正式站或 `vm09` 收據系統**）。
   - Webhook 接收路徑須開放 Meta 送件，**不擋 Cloudflare Access，改由 Webhook 簽章驗真（`X-Hub-Signature-256`／`hub.verify_token`）把關**；其餘管理頁面比照 W1 走 Cloudflare Access。
   - 測試端點就緒後通知小秘，經熊哥核可後再調整 Meta 應用程式 Webhook 訂閱設定。

---

## 二、處理管線（5 步驟）

1. **Webhook 簽章驗真與冪等收件**
   - Meta（FB／IG）：驗證 `GET` 挑戰的 `hub.verify_token`，以及 `POST` 請求的 `X-Hub-Signature-256`（`sha256=<hex>`，使用 `hmac.compare_digest` 常數時間比對）。
   - LINE：驗證 `POST` 請求的 `X-Line-Signature`（`base64(HMAC-SHA256(channel_secret, raw_body))`，常數時間比對）。
   - 冪等鍵：以 `(platform, external_msg_id)` 建立 `UNIQUE` 約束，並於 `BEGIN IMMEDIATE` 交易內寫入；平台重送（retry）同一訊息時直接回傳既有處理結果，絕不重複自動回覆、不重複推播轉真人。

2. **安全紅線硬規則預檢（不可被模型覆蓋）**
   - 進入分類前先以硬規則檢核：若訊息含明確個資（身分證字號、台灣手機／市話號碼、Email、完整地址或銀行帳號）、或涉及**金額承諾、收據補發／修改、修改名錄／會員資料、帳號解鎖／個資查詢**等敏感動作，直接強制路由為 `human`（轉真人），不送分類模型、不進入自動回覆。

3. **三類分類與嚴格答案庫路由**
   - 呼叫低成本分類模型（Haiku 等級 API 介面，可注入實作），**僅傳入分類所需文字與啟用中 FAQ 標題清單（不帶對方帳號與姓名）**，模型回應不另存外部紀錄。
   - 模型僅能輸出結構化 JSON：`{"category": "faq|human|spam", "faq_id": "...", "confidence": 0.0~1.0, "suggested_reply": "..."}`。
   - **禁止自由編造對外回覆**：僅當 `category == "faq"`、模型信心度 `>= min_confidence`（預設 `0.75`）、且 `faq_id` 精確命中外部 `dm_faq.json` 已啟用項目時，才取該項目預審固定文案（`answer`）對外自動回覆。
   - **FAQ 答案庫治理**：四大類（名錄查詢與更正、奉獻收據、愛諾園帳號與手機認證、點數中心兌換與出貨）由小秘依 `config/dm_faq.example.json` 擬定第一版（Asana `1221547697308044`，12/21 前送熊哥審定），定稿僅放主機 `$SOCIAL_CONFIG_DIR/dm_faq.json` 不進公開 repo；**定稿前測試環境僅使用 `config/dm_faq.example.json` 假答案測試，絕不以未審稿對外回覆**。
   - **Fail-safe 降級轉真人**：凡模型逾時、API 例外、JSON 解析失敗、低信心度、命中不存在或已停用的 `faq_id`，一律強制降級為 `human`（轉真人），不丟失訊息、不對外亂回。
   - `spam`（明顯廣告／垃圾訊息）：僅紀錄於 `dm_messages` 與 `dm_audit_logs`，不自動回覆、不打擾真人。

4. **轉真人通知（Telegram＋Discord）與人工回覆回寫**
   - 通知對象：熊哥 Telegram（經小秘轉送）＋ Discord boss 頻道；所有 bot 權杖、chat id 與 webhook URL **僅存主機 `.env`（`chmod 600`），絕不寫死進 repo**。
   - **通知去個資規範**：通知內文附平台、去個資遮罩後的原文與建議回覆（`redact_pii_for_notice()` 強制遮罩電話、Email、身分證、地址、帳號等個資全文）及分類／強制轉真人原因，並僅帶單向雜湊 `sender_id_hash`（不帶原始平台帳號）；完整原文僅留協會本機 SQLite 供核對。
   - 人工審核與回寫：由熊哥檢視核可後，交由小秘或以諾兒對外回覆，回完透過 `record_human_reply()` 回寫 `handler_name`、`reply_text`、`status = 'human_replied'`、`replied_at`，並新增一筆 `human_reply` 稽核紀錄。

5. **資料表與不可變稽核（`db/dm_schema.sql`）**
   - `dm_messages`：紀錄來源平台、外部訊息 ID、遮罩／雜湊發送者鍵、分類結果（`faq`/`human`/`spam`）、命中 `faq_id`、是否自動回覆（`auto_replied` 0/1）、實際回覆文、建議回覆、處理人（`handler_name`）、狀態（`received`/`auto_replied`/`escalated`/`human_replied`/`ignored_spam`/`failed`）與時間戳記。
   - `dm_audit_logs`：比照 W1 `social_audit_logs`，設 `BEFORE UPDATE` 與 `BEFORE DELETE` Trigger 強制 append-only 不可竄改。

---

## 三、不做範圍（明確邊界）

- 不做集點、抽獎、發票登錄、群發行銷廣播。
- 自動回覆絕不承諾金額、不透露任何個人資料、不代為修改名錄／收據／帳號資料。
- 測試與開發階段絕不以未審定答案稿對外回覆，絕不修改 `@ccnda` 既有 LINE Webhook 網址。

---

## 四、外部化設定檔（開源／私有分離）

| 範本檔（公開 repo） | 實際部署位置（不入 git） | 用途 |
|---|---|---|
| `config/dm_channels.example.json` | `$SOCIAL_CONFIG_DIR/dm_channels.json` | FB／IG／LINE 啟用開關（第一階段 LINE 預設 `false`）、信心門檻、轉真人通知管道路由 |
| `config/dm_faq.example.json` | `$SOCIAL_CONFIG_DIR/dm_faq.json` | 四大類預審常見問題標準答案庫（由小秘擬稿、熊哥審定，定稿僅放主機不入 git） |
| `.env.example`（對應密鑰變數） | 主機 `.env`（`chmod 600`） | `META_APP_SECRET`、`META_VERIFY_TOKEN`、`META_PAGE_ACCESS_TOKEN`、`LINE_CHANNEL_SECRET`、`LINE_CHANNEL_ACCESS_TOKEN`、`DM_AI_API_KEY`、`DM_TG_BOT_TOKEN`、`DM_TG_CHAT_ID`、`DM_DISCORD_WEBHOOK_URL`（權杖與 chat id 一律只放主機 `.env`） |

---

## 五、驗收判準

1. **自動化測試**（`python tests/test_dm_support.py` 與 `bash tools/check.sh` 全部 exit 0）：
   - Meta（FB／IG）與 LINE 合法／偽造簽章驗證與 `hub.verify_token` 驗證。
   - 冪等防重（同一 `(platform, external_msg_id)` 重送不重複回覆、不重複推播轉真人）。
   - 分類模型最小送出驗證（僅送純文字與 FAQ 目錄，不帶 `sender_id`／`sender_label`）。
   - 轉真人通知去個資驗證（電話／Email／身分證／地址／帳號於通知內文強制遮罩，本機 SQLite 留存原文）。
   - FB／IG（及啟用 LINE 時之三管道）各 1 則 FAQ 自動回覆與各 1 則轉真人通知，並回讀 SQLite 驗證欄位完整。
   - 安全紅線（個資、金額、改資料、庫外問題、低信心度、不存在 `faq_id`、模型逾時／異常）全數強制轉真人。
   - `dm_audit_logs` 的 `UPDATE`／`DELETE` Trigger 陽性對照驗證。
2. **跨模型審查**：提 PR（附 40 碼 commit SHA）由第二檢查人（小布）冷讀與實跑測試通過。
3. **上線前實測與戰情室登記**：
   - 測試端點就緒後，依流程通知小秘請熊哥核可設定 Meta Webhook 訂閱，以預審答案庫（定稿前僅於封閉測試環境用 example 假答案）完成 FB／IG 各 1 則自動回＋各 1 則轉真人實測（LINE 依 12/17 熊哥決策決定是否併入第一階段）。
   - 依共通規則第五節，測試端點／子網域上線當天於戰情室「主機與網站」登記主機、網址與負責人（小雙），結票須附登記畫面或 API 回讀結果，未登記不結票。
