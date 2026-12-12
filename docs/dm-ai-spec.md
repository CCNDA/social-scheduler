# Social Scheduler — 私訊 AI 客服模組規格（v0.3.0-draft）

> 對應專案：Social Scheduler 第二階段（私訊 AI 客服模組）  
> 承接基準：`main`（W1 定版規格 `docs/w1-spec.md` v0.1.1、`db/schema.sql`）  
> 性質：開源通用模組，所有組織 FAQ 答案庫、通道憑證與通知對象均抽離至外部 `SOCIAL_CONFIG_DIR` 與 `.env`，不進公開版本庫。

---

## 一、架構定位與 W1 銜接

1. **獨立原生模組（不依賴 n8n）**：延續 W1 獨立開源架構（PHP 8.3＋SQLite WAL＋Python 3），本模組作為 `social-scheduler` 第二階段原生元件，與排程引擎共用本機 SQLite WAL 狀態庫（`SOCIAL_STATE_DIR/social.sqlite`）與外部設定目錄（`SOCIAL_CONFIG_DIR`）。
2. **嚴格地端留存（個資紅線）**：私訊原文與處理紀錄僅寫入組織自管主機的本機 SQLite，絕不外送任何第三方客服平台或雲端日誌服務。
3. **三管道與漸進啟用**：支援 `line`、`fb`、`ig` 三種私訊來源；各管道透過外部設定檔 `dm_channels.json` 獨立開關（例如第一階段若 LINE Webhook 落點尚未就緒，可將 `line.enabled` 設為 `false`，先啟用 `fb`＋`ig`）。

---

## 二、處理管線（5 步驟）

1. **Webhook 簽章驗真與冪等收件**
   - Meta（FB／IG）：驗證 `GET` 挑戰的 `hub.verify_token`，以及 `POST` 請求的 `X-Hub-Signature-256`（`sha256=<hex>`，使用 `hmac.compare_digest` 常數時間比對）。
   - LINE：驗證 `POST` 請求的 `X-Line-Signature`（`base64(HMAC-SHA256(channel_secret, raw_body))`，常數時間比對）。
   - 冪等鍵：以 `(platform, external_msg_id)` 建立 `UNIQUE` 約束，並於 `BEGIN IMMEDIATE` 交易內寫入；平台重送（retry）同一訊息時直接回傳既有處理結果，絕不重複自動回覆、不重複推播轉真人。

2. **安全紅線硬規則預檢（不可被模型覆蓋）**
   - 進入分類前先以硬規則檢核：若訊息含明確個資（身分證字號、台灣手機號、Email、完整地址或銀行帳號）、或涉及**金額承諾、收據補發／修改、修改名錄／會員資料、帳號解鎖／個資查詢**等敏感動作，直接強制路由為 `human`（轉真人），不進入自動回覆。

3. **三類分類與嚴格答案庫路由**
   - 呼叫低成本分類模型（Haiku 等級 API 介面，可注入實作），模型僅能輸出結構化 JSON：`{"category": "faq|human|spam", "faq_id": "...", "confidence": 0.0~1.0, "suggested_reply": "..."}`。
   - **禁止自由編造對外回覆**：僅當 `category == "faq"`、模型信心度 `>= min_confidence`（預設 `0.75`）、且 `faq_id` 精確命中外部 `dm_faq.json` 已啟用項目時，才取該項目預審固定文案（`answer`）對外自動回覆。
   - **Fail-safe 降級轉真人**：凡模型逾時、API 例外、JSON 解析失敗、低信心度、命中不存在或已停用的 `faq_id`，一律強制降級為 `human`（轉真人），不丟失訊息、不對外亂回。
   - `spam`（明顯廣告／垃圾訊息）：僅紀錄於 `dm_messages` 與 `dm_audit_logs`，不自動回覆、不打擾真人。

4. **轉真人通知（Telegram）與人工回覆回寫**
   - `human` 類別透過可注入的通知器推送至負責同工 Telegram（內容含：平台、遮罩後來源識別、分類／強制轉真人原因、訊息原文、以及僅供同工參考的 `suggested_reply`）。
   - 同工人工回覆後，透過 `record_human_reply()` 回寫 `handler_name`、`reply_text`、`status = 'human_replied'`、`replied_at`，並新增一筆 `human_reply` 稽核紀錄。

5. **資料表與不可變稽核（`db/dm_schema.sql`）**
   - `dm_messages`：紀錄來源平台、外部訊息 ID、遮罩／雜湊發送者鍵、分類結果（`faq`/`human`/`spam`）、命中 `faq_id`、是否自動回覆（`auto_replied` 0/1）、實際回覆文、建議回覆、處理人（`handler_name`）、狀態（`received`/`auto_replied`/`escalated`/`human_replied`/`ignored_spam`/`failed`）與時間戳記。
   - `dm_audit_logs`：比照 W1 `social_audit_logs`，設 `BEFORE UPDATE` 與 `BEFORE DELETE` Trigger 強制 append-only 不可竄改。

---

## 三、不做範圍（明確邊界）

- 不做集點、抽獎、發票登錄、群發行銷廣播。
- 自動回覆絕不承諾金額、不透露任何個人資料、不代為修改名錄／收據／帳號資料。

---

## 四、外部化設定檔（開源／私有分離）

| 範本檔（公開 repo） | 實際部署位置（不入 git） | 用途 |
|---|---|---|
| `config/dm_channels.example.json` | `$SOCIAL_CONFIG_DIR/dm_channels.json` | LINE／FB／IG 啟用開關、信心門檻、負責窗口路由 |
| `config/dm_faq.example.json` | `$SOCIAL_CONFIG_DIR/dm_faq.json` | 四大類預審常見問題標準答案庫（含 `schema_version`） |
| `.env.example`（對應密鑰變數） | 主機 `.env`（`chmod 600`） | `META_APP_SECRET`、`META_VERIFY_TOKEN`、`LINE_CHANNEL_SECRET`、`DM_AI_API_KEY`、`TG_BOT_TOKEN` |

---

## 五、驗收判準

1. **自動化測試**（`python tests/test_dm_support.py` 與 `bash tools/check.sh` 全部 exit 0）：
   - Meta（FB／IG）與 LINE 合法／偽造簽章驗證與 `hub.verify_token` 驗證。
   - 冪等防重（同一 `(platform, external_msg_id)` 重送不重複回覆、不重複推 TG）。
   - LINE／FB／IG 三管道各 1 則 FAQ 自動回覆與各 1 則轉真人 TG 通知，並回讀 SQLite 驗證欄位完整。
   - 安全紅線（個資、金額、改資料、庫外問題、低信心度、不存在 `faq_id`、模型逾時／異常）全數強制轉真人。
   - `dm_audit_logs` 的 `UPDATE`／`DELETE` Trigger 陽性對照驗證。
2. **跨模型審查**：提 PR（附 40 碼 commit SHA）由第二檢查人冷讀與實跑測試通過。
3. **上線前實測與登記**：測試環境接上實際憑證後，完成 LINE／FB／IG 各 1 則自動回＋各 1 則轉真人實測並登記戰情室。
