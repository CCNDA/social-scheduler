# Social Scheduler — 私訊 AI 客服模組規格（v0.3.1-draft）

> 對應階段：Social Scheduler 第二階段（私訊 AI 客服模組）  
> 承接基準：`main`（W1 定版規格 `docs/w1-spec.md` v0.1.1、`db/schema.sql`）  
> 架構原則：獨立原生模組，不依賴外部 workflow 工具（如 n8n）。  
> 開源邊界：本文件僅記錄開源通用技術規格；所有組織專屬部署事實（主機代號、帳號 ID、中繼橋名稱、票號、人員分工與時程）一律另置於組織內部部署文件與外部設定目錄（`SOCIAL_CONFIG_DIR`、主機 `.env`），不納入公開版本庫。

---

## 一、架構定位與 W1 銜接

1. **獨立原生模組（不依賴外部 workflow 工具）**：延續 W1 獨立開源架構（PHP 8.3＋SQLite WAL＋Python 3），本模組作為 `social-scheduler` 第二階段原生元件，與排程引擎共用本機 SQLite WAL 狀態庫（`SOCIAL_STATE_DIR/social.sqlite`）與外部設定目錄（`SOCIAL_CONFIG_DIR`）。
2. **嚴格地端留存與最小送出（個資紅線）**：
   - 所有私訊原文與個資僅留存於組織自管主機的本機 SQLite，絕不外送任何第三方客服平台或雲端日誌服務。
   - 呼叫分類模型時，**僅送分類所需之純文字訊息與已啟用 FAQ 目錄，不帶對方帳號 ID、顯示名稱或其他個資欄位**；模型回應不另存外部紀錄。
   - 安全紅線硬規則在分類模型之前先行攔截（先做 Unicode NFKC 正規化），凡含身分證、手機（含 `+886`）／市話、Email、地址（路／街／大道＋號）、銀行帳號者直接轉真人，連分類模型都不送。
3. **三管道與漸進啟用（第一階段預設啟用 FB＋IG）**：
   - 模組本身支援 `fb`、`ig`、`line` 三種私訊來源，各管道透過外部設定檔 `dm_channels.json` 獨立開關。
   - 預設範本先啟用 `fb`＋`ig`，`line.enabled = false`。
   - **LINE 既有中繼橋約束**：若組織既有 LINE 官方帳號的 Webhook 已接於既有中繼橋（如邊緣函式／Worker），因單一頻道僅能設定一個 Webhook 網址，後續納入 LINE 時**不可直接覆蓋原有 Webhook 網址**，須改由中繼橋轉送至本模組。
4. **Webhook 測試主機與存取邊界**：
   - 測試端點與 `social-scheduler` 開發測試站同機部署，**不與既有正式官網或金流／收據系統同機**。
   - Webhook 接收路徑須開放平台送件，不設外層 SSO 登入頁阻擋，**改由 Webhook 簽章驗真（`X-Hub-Signature-256`／`hub.verify_token`／`X-Line-Signature`）於解析 JSON 前強制把關**；其餘管理頁面比照 W1 走外層 SSO／Zero Trust。
   - 接上 HTTP Webhook 端點時須一併落實：以未解析之原始 `raw_body` 驗簽、缺標頭直接回 `401`、透過唯一入口呼叫核心處理器（不允許繞過驗簽）、Meta 略過 `is_echo` 且逐筆處理多筆 `entry`/`messaging`、LINE 逐筆處理多筆 `events` 並各自冪等。
   - 測試端點就緒並經組織管理員核可後，再調整平台應用程式 Webhook 訂閱設定。

---

## 二、處理管線（5 步驟）

1. **Webhook 簽章驗真、加鹽雜湊與可回復冪等收件**
   - Meta（FB／IG）：驗證 `GET` 挑戰的 `hub.verify_token`，以及 `POST` 請求的 `X-Hub-Signature-256`（`sha256=<hex>`，轉 UTF-8 bytes 後使用 `hmac.compare_digest` 常數時間比對；遇非 ASCII 字元安全回傳 `False` 而非拋出 `TypeError`）。
   - LINE：驗證 `POST` 請求的 `X-Line-Signature`（`base64(HMAC-SHA256(channel_secret, raw_body))`，轉 UTF-8 bytes 常數時間比對）。
   - 發送者雜湊：`sender_id_hash` 一律以必要環境變數 `DM_SENDER_HASH_SALT`（統一先去除頭尾空白／換行）加鹽後計算 SHA-256，未設定或過短（< 16 字元）時拒絕啟動。
   - 冪等鍵與原子認領回復：以 `(platform, external_msg_id)` 建立 `UNIQUE` 約束並於 `BEGIN IMMEDIATE` 交易內收件。所有傳入核心模組的 `now` 時間皆須為帶時區（timezone-aware）的 `datetime`（未帶時區一律拋出 `ValueError`），內部統一轉為 `+08:00` 秒級 ISO 字串。新件以 `status='processing'` 寫入並記唯一認領憑證 `claimed_at`（`<+08:00時間戳>#<唯一隨機碼>`，兼具時間比對與唯一性）及系統現在時間 `updated_at`（不以平台事件時間充當）。已完成狀態（`auto_replied`／`escalated`／`human_replied`／`ignored_spam`／`dead`）或租約未到期（預設 300 秒）之 `processing`/`replying` 重送時一律回傳 `duplicate=True`；僅當原列為未完成且租約已空或逾時，才以原子 `UPDATE ... WHERE id=? AND status=? AND (claimed_at='' OR claimed_at<?)` 認領（`rowcount=1` 才執行）。對外送出自動回覆前先提交 `status='replying'` 與 `reply_attempted_at`，若送出後寫庫失敗或程式中止，重送／補掃見 `replying` 絕不再送出第二次，改轉真人確認對方是否已收到。通知推播失敗（`failed`）依指數退避（60 秒起倍增、上限 3600 秒）與 `retry_attempts` 重試，預設上限 10 次（每 5 分鐘補掃時可撐逾 4 小時，避免通知管道短暫異常即落入死信）；達上限後改標 `dead` 並透過備援 `dead_letter_alert_fn` 告警一次。正式接上 Webhook 端點與補掃排程時呼叫端須傳入 `dead_letter_alert_fn`；若未傳或告警回呼本身拋錯，絕不靜默吞掉，必輸出 `CRITICAL`／`ERROR` 日誌並寫入 `dead_letter_alert_missing`／`dead_letter_alert_fail` 稽核紀錄。
   - 外部呼叫逾時約束（防租約重疊）：因處理租約預設 300 秒且不於單步中自動續租，三個外部呼叫（分類模型 API、平台自動回覆 API、轉真人通知 Telegram／Discord API）之單次請求逾時皆須設為遠小於租約時間（建議單次 ≤ 15～30 秒、含 SDK 內部重試總耗時 ≤ 60 秒），避免長阻塞導致補掃提前接手而重複發出轉真人通知。

2. **安全紅線硬規則預檢（不可被模型覆蓋）**
   - 比對前統一執行 Unicode NFKC 正規化，並於關鍵字與組合規則比對前去除空白與做常見簡繁對照。
   - 凡含明確個資（身分證字號、台灣手機含 `+886`／市話號碼、Email、路／街／大道＋號地址、銀行帳號）、阿拉伯或中文數字金額、或涉及**金額承諾、收據補發／再寄／修改、修改名錄／聯絡資料、退費、帳號解鎖／個資查詢**等敏感動作，直接強制路由為 `human`（轉真人），不送分類模型、不進入自動回覆。

3. **三類分類、防重複洗版與嚴格答案庫路由**
   - 呼叫低成本分類模型（可注入介面），**僅傳入分類所需文字與啟用中 FAQ 標題清單（不帶對方帳號與姓名）**，模型回應不另存外部紀錄。
   - 模型僅能輸出結構化 JSON：`{"category": "faq|human|spam", "faq_id": "...", "confidence": 0.0~1.0, "reason": "...", "suggested_reply": "..."}`；模型自由文字（`reason`、非白名單 `category`、`faq_id`）進通知與稽核前皆須截斷並經個資遮罩。
   - **禁止自由編造對外回覆**：僅當 `category == "faq"`、模型信心度 `>= min_confidence`（預設 `0.75`）、且 `faq_id` 精確命中外部 `dm_faq.json` 已啟用項目時，才取該項目預審固定文案（`answer`）對外自動回覆。
   - **防重複罐頭洗版**：同一 `(platform, sender_id_hash)` 在冷卻視窗（`repeat_auto_reply_cooldown_hours`，預設 24 小時）內已收過自動回覆者，下一則即便命中 FAQ 亦直接轉真人，避免對方依提示補留言卻反覆收到同一則罐頭回覆。
   - **FAQ 答案庫治理**：組織依 `config/dm_faq.example.json` 撰擬並經負責人審定後，定稿僅放主機 `$SOCIAL_CONFIG_DIR/dm_faq.json` 不進公開版本庫；**定稿前測試環境僅使用 `config/dm_faq.example.json` 假答案測試，絕不以未審稿對外回覆**。
   - **Fail-safe 降級轉真人**：凡模型逾時、API 例外、JSON 解析失敗、低信心度、命中不存在或已停用的 `faq_id`、自動回覆送出 API 失敗，一律強制降級為 `human`（轉真人）。對外送出 API 與 DB 寫入採分離 `try` 區塊並於 DB 錯誤時 `ROLLBACK`，避免「對外已送出但寫庫失敗」被誤判為送出失敗。
   - `spam`（明顯廣告／垃圾訊息）：僅紀錄於 `dm_messages` 與 `dm_audit_logs`，不自動回覆、不即時打擾真人；後續接上排程時建議每日彙整一則 spam 摘要供人工抽查防誤判。

4. **轉真人通知（Telegram＋Discord）與人工回覆回寫**
   - 通知管道透過 `dm_channels.json` 的 `escalation_channels` 與 `default_escalation_target` 設定（預設支援 Telegram 與 Discord）；所有 bot 權杖、chat id 與 webhook URL **僅存主機 `.env`（`chmod 600`），絕不寫死進公開版本庫**。
   - **通知去個資規範**：通知內文附平台、經 NFKC 正規化並由 `redact_pii_for_notice()` 強制遮罩後的原文／建議回覆／原因（遮罩電話含 `+886`、Email、身分證、地址、帳號），並僅帶加鹽單向雜湊 `sender_id_hash`（不帶原始平台帳號）；完整原文僅留組織本機 SQLite 供核對。
   - 人工審核與回寫：由授權人員檢視並完成對外回覆後，透過 `record_human_reply()` 回寫 `handler_name`、`reply_text`、`status = 'human_replied'`、`replied_at`，並新增一筆 `human_reply` 稽核紀錄。

5. **資料表與不可變稽核（`db/dm_schema.sql`）**
   - `dm_messages`：紀錄來源平台、外部訊息 ID、加鹽雜湊發送者鍵、分類結果（`faq`/`human`/`spam`）、命中 `faq_id`、是否自動回覆（`auto_replied` 0/1）、實際回覆文、建議回覆、處理人（`handler_name`）、狀態（`received`/`processing`/`replying`/`auto_replied`/`escalated`/`human_replied`/`ignored_spam`/`failed`/`dead`）、租約與重試欄位（`claimed_at`、`reply_attempted_at`、`retry_attempts`、`next_retry_at`）與時間戳記。
   - `dm_audit_logs`：比照 W1 `social_audit_logs`，設 `BEFORE UPDATE`、`BEFORE DELETE` 與 `BEFORE INSERT`（阻擋 `INSERT OR REPLACE` 覆蓋既有 `id`）Trigger 強制 append-only 不可竄改。

---

## 三、不做範圍（明確邊界）

- 不做集點、抽獎、發票登錄、群發行銷廣播。
- 自動回覆絕不承諾金額、不透露任何個人資料、不代為修改名錄／收據／帳號資料。
- 測試與開發階段絕不以未審定答案稿對外回覆，絕不覆蓋組織既有 LINE 官方帳號 Webhook 網址。

---

## 四、外部化設定檔（開源／私有分離）

| 範本檔（公開 repo） | 實際部署位置（不入 git） | 用途 |
|---|---|---|
| `config/dm_channels.example.json` | `$SOCIAL_CONFIG_DIR/dm_channels.json` | FB／IG／LINE 啟用開關（第一階段 LINE 預設 `false`）、信心門檻、重複自動回覆冷卻時數、轉真人通知管道路由 |
| `config/dm_faq.example.json` | `$SOCIAL_CONFIG_DIR/dm_faq.json` | 預審常見問題標準答案庫（由組織審定後僅放主機，不入 git） |
| `.env.example`（對應密鑰變數） | 主機 `.env`（`chmod 600`） | `DM_SENDER_HASH_SALT`（必填，≥ 16 字元）、`META_APP_SECRET`、`META_VERIFY_TOKEN`、`META_PAGE_ACCESS_TOKEN`、`DM_FB_PAGE_ID`、`DM_IG_BUSINESS_ID`、`LINE_CHANNEL_SECRET`、`LINE_CHANNEL_ACCESS_TOKEN`、`DM_AI_API_KEY`、`DM_TG_BOT_TOKEN`、`DM_TG_CHAT_ID`、`DM_DISCORD_WEBHOOK_URL` |

---

## 五、驗收判準

1. **自動化測試**（`python tests/test_dm_support.py` 與 `bash tools/check.sh` 全部 exit 0）：
   - Meta（FB／IG）與 LINE 合法／偽造／非 ASCII 簽章驗證與 `hub.verify_token` 驗證。
   - `DM_SENDER_HASH_SALT` 必填與未設拒啟驗證。
   - 冪等防重（已完成狀態重送不重複回覆／不重推）與中途失敗回復（分類階段例外中斷後重送、`failed` 狀態重試與補掃皆可復原）。
   - 分類模型最小送出驗證（僅送純文字與 FAQ 目錄，不帶 `sender_id`／`sender_label`）與模型自由文字截斷／遮罩驗證。
   - 轉真人通知去個資驗證（含全形、`+886`、市話、無縣市區地址等於通知內文強制遮罩，本機 SQLite 留存原文）。
   - 安全紅線（個資、阿拉伯與中文金額、含空白／簡體／同義詞改資料與補發收據、同人重複問冷卻轉真人、庫外問題、低信心度、不存在 `faq_id`、模型逾時／異常、送出成功但寫庫失敗隔離）全數驗證。
   - FB／IG（及啟用 LINE 時之三管道）各 1 則 FAQ 自動回覆與各 1 則轉真人通知，並回讀 SQLite 驗證欄位完整。
   - `dm_audit_logs` 的 `UPDATE`／`DELETE`／`INSERT OR REPLACE` Trigger 陽性對照驗證。
2. **跨模型審查**：提 PR（附 40 碼 commit SHA）由第二檢查人冷讀與實跑測試通過。
3. **上線前實測與維運清冊登記**：
   - Webhook 端點就緒並經組織管理員核可設定訂閱後，於封閉測試環境完成啟用管道各 1 則自動回＋各 1 則轉真人實測。
   - 上線當天於組織維運系統／主機網站清冊完成端點登記與回讀驗證。
