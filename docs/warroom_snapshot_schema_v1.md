# 社群戰情室快照規格（`social_warroom/v1`）

本文件定義社群管理平台「社群總覽（Warroom Overview）」分頁所讀取的**唯讀、無憑證 JSON 快照**介面契約，供小秘端每日補漏巡檢與每週觀察產出腳本對接使用。

---

## 1. 檔案路徑與安全原則

- **環境變數**：`SOCIAL_WARROOM_SNAPSHOT_PATH`
- **預設路徑**：`data/warroom_snapshot.json`（相對路徑以專案根目錄解析；正式部署建議改指獨立資料目錄，例如 `/srv/social-scheduler/data/warroom_snapshot.json`）
- **存取模式**：Web PHP 僅以**唯讀**方式讀取，不寫入、不回傳檔案系統路徑給前端。
- **零憑證原則**：快照檔案**嚴禁**包含任何 Access Token、API Key、Secret、Cookie、密碼或內部個資；平台端亦採白名單欄位投影（allowlist projection），任何未列於本規格的額外鍵值均會直接丟棄，絕不進入 API 或 HTML。
- **原子寫入建議**：產出端請先寫入同目錄暫存檔（例如 `warroom_snapshot.json.tmp`），驗證 JSON 合法後再 `mv`（atomic rename）取代目標檔，避免 Web 讀到半套檔案。

---

## 2. 三態防呆與時效判定規則

平台讀取快照後會依以下規則判定 `snapshot_state`（**任何異常皆不回傳 HTTP 500，且絕不將缺漏指標偽裝成 `0`**）：

| `snapshot_state` | 觸發條件 | 畫面與資料行為 |
|---|---|---|
| `ok` | JSON 合法、`schema_version === "social_warroom/v1"`、`generated_at` 含時區且距今 `[-300s, +86400s]` | 顯示快照資料並合併本平台 SQLite 即時排程／待核可統計 |
| `stale` | 結構合法，但 `generated_at` **超過 24 小時（> 86400 秒）**（`stale_reason: "expired"`）或**超前目前時間超過 5 分鐘（> 300 秒）**（`stale_reason: "future"`） | 顯示黃橘警訊橫幅提醒過期／時鐘異常，仍保留最後已知快照內容供判讀 |
| `missing` | 快照檔案尚未建立 | 顯示「尚未接入小秘快照（waiting／missing）」提示；列出預設 11 家清單與本平台即時 SQLite 統計，外部未知指標標示 `—`／`未接入` |
| `invalid` | 讀檔失敗、JSON 損壞、`schema_version` 不符、`generated_at` 缺少時區偏移、或 `channels` 格式錯誤 | 顯示格式異常警訊（不洩漏本機路徑），降級為預設 11 家清單與本平台即時統計 |

---

## 3. 頂層 JSON 欄位定義

| 欄位 | 型別 | 必填 | 說明 |
|---|---|---|---|
| `schema_version` | `string` | 是 | 固定為 `"social_warroom/v1"` |
| `generated_at` | `string` | 是 | ISO8601 時間戳，**必須含時區偏移**（如 `"2026-12-26T20:00:00+08:00"` 或 `"2026-12-26T12:00:00Z"`） |
| `week_label` | `string \| null` | 否 | 本週標記（如 `"2026-W52（12/21–12/27）"`），上限 80 字 |
| `weekly_summary` | `string \| null` | 否 | 小秘每週整體觀察摘要（選填），上限 1,200 字 |
| `channels` | `array<object>` | 是 | 各社群頻道陣列（建議完整提供以下 11 家；若僅提供子集，平台會自動補齊預設 11 家並將缺漏者標示為 `unknown`／`null`） |

---

## 4. 預設 11 家標準頻道對照表

平台固定以「協會九家社群＋為孩子禱告 FB／IG」共 11 家為標準順序對齊：

| 序號 | 標準 `id` | 預設顯示名稱 | `platform` | `group` | 預設 `scheduler_channel_key` |
|---:|---|---|---|---|---|
| 1 | `ccnda_fb` | 協會 Facebook | `fb` | `association` | `main` |
| 2 | `ccnda_ig` | 協會 Instagram | `ig` | `association` | `main` |
| 3 | `ccnda_threads` | 協會 Threads | `threads` | `association` | `null` |
| 4 | `ccnda_tg` | 協會 Telegram | `telegram` | `association` | `null` |
| 5 | `ccnda_discord` | 協會 Discord | `discord` | `association` | `null` |
| 6 | `ccnda_linkedin` | 協會 LinkedIn | `linkedin` | `association` | `null` |
| 7 | `ccnda_whatsapp` | 協會 WhatsApp | `whatsapp` | `association` | `null` |
| 8 | `ccnda_x` | 協會 X | `x` | `association` | `null` |
| 9 | `ccnda_youtube` | 協會 YouTube | `youtube` | `association` | `null` |
| 10 | `pray4kids_fb` | 為孩子禱告 Facebook | `fb` | `pray4kids` | `prayer` |
| 11 | `pray4kids_ig` | 為孩子禱告 Instagram | `ig` | `pray4kids` | `prayer` |

> 若組織在 `channels.json` 使用不同的粉專 `key`，可在快照頻道物件中明確指定 `"scheduler_channel_key": "<your-key>"`，平台會自動對應合併該粉專在 SQLite 內的即時 `scheduled`／`pending_approval` 數據。

---

## 5. `channels[]` 單一頻道欄位規格

| 欄位 | 型別 | 必填 | 說明與防呆規則 |
|---|---|---|---|
| `id` | `string` | 是 | 頻道唯一代碼（限 `a-z0-9_-`，上限 64 字元，對應上表標準 `id`） |
| `name` | `string` | 否 | 顯示名稱（省略時沿用預設名稱） |
| `platform` | `string` | 否 | 允許：`fb`、`ig`、`threads`、`telegram`、`discord`、`linkedin`、`whatsapp`、`x`、`youtube` |
| `group` | `string` | 否 | 允許：`association`、`pray4kids`、`other` |
| `scheduler_channel_key` | `string \| null` | 否 | 對應本平台 `channels.json` 的粉專 `key`（僅 FB／IG 適用） |
| `owner` | `string \| null` | 否 | 負責人姓名或角色（`null` 顯示「未指定」） |
| `status` | `string` | 否 | 帳號狀態，允許：`ok`、`token_expiring`、`auth_failed`、`error`、`unknown`（未提供或不認識一律歸類為 `unknown`） |
| `status_note` | `string \| null` | 否 | 狀態補充說明（如權杖到期日或錯誤摘要，上限 200 字，**不得含權杖明文**） |
| `last_post_at` | `string \| null` | 否 | 最近貼文時間（ISO8601）；若本平台 SQLite 有更新的已發布紀錄，會自動取較新時間 |
| `last_post_url` | `string \| null` | 否 | 最近貼文連結；**僅接受 `http://` 或 `https://` 合法網址**，其餘協定（如 `javascript:`、`data:`）一律過濾為 `null` 不渲染連結 |
| `last_post_title` | `string \| null` | 否 | 最近貼文簡短標題／摘要（選填，上限 120 字） |
| `missing_today` | `boolean \| null` | 否 | 今日補漏巡檢結果：`false`=今日已發、`true`=今日缺漏、`null`=未巡檢／未知（**嚴禁以 `false` 掩蓋未知**） |
| `scheduled_count` | `integer \| null` | 否 | 快照端測得之外部排程數（非負整數或 `null`）；本平台管理之 FB／IG 會自動合併 SQLite 即時排程數 |
| `pending_approval_count` | `integer \| null` | 否 | 快照端測得之外部待核可數（非負整數或 `null`）；本平台管理之 FB／IG 會自動合併 SQLite 即時待核可數 |
| `followers` | `integer \| null` | 否 | 追蹤數（非負整數）；API 讀不到時**必須填 `null`**（畫面顯示「未接入」，絕不填假 `0`） |
| `engagement_7d` | `integer \| object \| null` | 否 | 近 7 日互動數；可填非負整數（搭配選填 `engagement_7d_delta_pct`），或填物件 `{"total": 420, "delta_pct": 12.5, "trend": "up"}`。讀不到時**必須填 `null`** |
| `unread_dm_count` | `integer \| null` | 否 | 待回私訊數（主要用於 Messenger／IG）；未接入時**必須填 `null`**，僅確認為零時才填 `0` |
| `unread_comment_count` | `integer \| null` | 否 | 待回留言數；未接入時**必須填 `null`**，僅確認為零時才填 `0` |
| `weekly_insight` | `string \| null` | 否 | 該頻道每週觀察與建議（小秘審後寫入，上限 600 字；`null` 時顯示「待小秘每週審核更新」） |

---

## 6. 完整範例（11 家，可直接對接）

```json
{
  "schema_version": "social_warroom/v1",
  "generated_at": "2026-12-26T20:00:00+08:00",
  "week_label": "2026-W52（12/21–12/27）",
  "weekly_summary": "本週九家社群整體發文穩定，IG 影音與 Threads 互動較上週成長；X 與 LinkedIn 建議補充短摘要與活動連結。",
  "channels": [
    {
      "id": "ccnda_fb",
      "name": "協會 Facebook",
      "platform": "fb",
      "group": "association",
      "scheduler_channel_key": "main",
      "owner": "小秘",
      "status": "ok",
      "status_note": null,
      "last_post_at": "2026-12-26T12:00:00+08:00",
      "last_post_url": "https://www.facebook.com/ccnda/posts/100001",
      "last_post_title": "本週教會數位事工精選回顧",
      "missing_today": false,
      "scheduled_count": 0,
      "pending_approval_count": 0,
      "followers": 12480,
      "engagement_7d": { "total": 685, "delta_pct": 8.4, "trend": "up" },
      "unread_dm_count": 2,
      "unread_comment_count": 3,
      "weekly_insight": "長文搭配清晰分段與一張橫幅圖觸及最穩，建議維持晚間 19:00 時段。"
    },
    {
      "id": "ccnda_ig",
      "name": "協會 Instagram",
      "platform": "ig",
      "group": "association",
      "scheduler_channel_key": "main",
      "owner": "小秘",
      "status": "ok",
      "status_note": null,
      "last_post_at": "2026-12-26T12:05:00+08:00",
      "last_post_url": "https://www.instagram.com/p/EXAMPLE01/",
      "last_post_title": "教會數位事工圖卡",
      "missing_today": false,
      "scheduled_count": 0,
      "pending_approval_count": 0,
      "followers": 3420,
      "engagement_7d": { "total": 412, "delta_pct": 14.2, "trend": "up" },
      "unread_dm_count": 1,
      "unread_comment_count": 0,
      "weekly_insight": "正方形圖卡首圖字體放大後收藏數明顯提升。"
    },
    {
      "id": "ccnda_threads",
      "name": "協會 Threads",
      "platform": "threads",
      "group": "association",
      "owner": "小秘",
      "status": "ok",
      "last_post_at": "2026-12-26T12:10:00+08:00",
      "last_post_url": "https://www.threads.net/@ccnda/post/EXAMPLE02",
      "missing_today": false,
      "scheduled_count": null,
      "pending_approval_count": null,
      "followers": 1290,
      "engagement_7d": 188,
      "engagement_7d_delta_pct": 5.0,
      "unread_dm_count": null,
      "unread_comment_count": null,
      "weekly_insight": "短問句開頭容易引發留言討論，可持續每週測試 2 篇。"
    },
    {
      "id": "ccnda_tg",
      "name": "協會 Telegram",
      "platform": "telegram",
      "group": "association",
      "owner": "同工 A",
      "status": "ok",
      "last_post_at": "2026-12-26T12:15:00+08:00",
      "last_post_url": "https://t.me/ccnda/450",
      "missing_today": false,
      "scheduled_count": null,
      "pending_approval_count": null,
      "followers": 860,
      "engagement_7d": null,
      "unread_dm_count": null,
      "unread_comment_count": null,
      "weekly_insight": "適合同步即時活動提醒與連結清單。"
    },
    {
      "id": "ccnda_discord",
      "name": "協會 Discord",
      "platform": "discord",
      "group": "association",
      "owner": "同工 A",
      "status": "ok",
      "last_post_at": "2026-12-26T12:15:00+08:00",
      "last_post_url": null,
      "missing_today": false,
      "scheduled_count": null,
      "pending_approval_count": null,
      "followers": 510,
      "engagement_7d": null,
      "unread_dm_count": null,
      "unread_comment_count": null,
      "weekly_insight": null
    },
    {
      "id": "ccnda_linkedin",
      "name": "協會 LinkedIn",
      "platform": "linkedin",
      "group": "association",
      "owner": "同工 B",
      "status": "token_expiring",
      "status_note": "OAuth 權杖將於 7 天內到期，請安排換發",
      "last_post_at": "2026-12-26T12:20:00+08:00",
      "last_post_url": "https://www.linkedin.com/posts/ccnda-example",
      "missing_today": false,
      "scheduled_count": null,
      "pending_approval_count": null,
      "followers": 640,
      "engagement_7d": null,
      "unread_dm_count": null,
      "unread_comment_count": null,
      "weekly_insight": "專業合作與研討會資訊表現佳，建議每週精選 1–2 則深談。"
    },
    {
      "id": "ccnda_whatsapp",
      "name": "協會 WhatsApp",
      "platform": "whatsapp",
      "group": "association",
      "owner": "同工 B",
      "status": "ok",
      "last_post_at": "2026-12-26T12:25:00+08:00",
      "last_post_url": null,
      "missing_today": false,
      "scheduled_count": null,
      "pending_approval_count": null,
      "followers": null,
      "engagement_7d": null,
      "unread_dm_count": null,
      "unread_comment_count": null,
      "weekly_insight": null
    },
    {
      "id": "ccnda_x",
      "name": "協會 X",
      "platform": "x",
      "group": "association",
      "owner": "小秘",
      "status": "ok",
      "last_post_at": "2026-12-25T19:00:00+08:00",
      "last_post_url": "https://x.com/ccnda/status/100001",
      "missing_today": true,
      "scheduled_count": null,
      "pending_approval_count": null,
      "followers": 920,
      "engagement_7d": null,
      "unread_dm_count": null,
      "unread_comment_count": null,
      "weekly_insight": "今日補漏待補發，建議同步精簡版 120 字摘要。"
    },
    {
      "id": "ccnda_youtube",
      "name": "協會 YouTube",
      "platform": "youtube",
      "group": "association",
      "owner": "影音同工",
      "status": "ok",
      "last_post_at": "2026-12-26T10:00:00+08:00",
      "last_post_url": "https://www.youtube.com/watch?v=EXAMPLE01",
      "missing_today": false,
      "scheduled_count": 1,
      "pending_approval_count": null,
      "followers": 4150,
      "engagement_7d": { "total": 930, "delta_pct": -2.1, "trend": "down" },
      "unread_dm_count": null,
      "unread_comment_count": 4,
      "weekly_insight": "Shorts 切片觀看完成率高，可持續從主影片剪出 60 秒精華。"
    },
    {
      "id": "pray4kids_fb",
      "name": "為孩子禱告 Facebook",
      "platform": "fb",
      "group": "pray4kids",
      "scheduler_channel_key": "prayer",
      "owner": "代禱同工",
      "status": "ok",
      "last_post_at": "2026-12-26T07:00:00+08:00",
      "last_post_url": "https://www.facebook.com/pray4kids/posts/200001",
      "missing_today": false,
      "scheduled_count": 0,
      "pending_approval_count": 0,
      "followers": 18900,
      "engagement_7d": { "total": 1520, "delta_pct": 6.3, "trend": "up" },
      "unread_dm_count": 0,
      "unread_comment_count": 5,
      "weekly_insight": "每日清晨固定禱告文互動穩定，留言回應率高。"
    },
    {
      "id": "pray4kids_ig",
      "name": "為孩子禱告 Instagram",
      "platform": "ig",
      "group": "pray4kids",
      "scheduler_channel_key": "prayer",
      "owner": "代禱同工",
      "status": "ok",
      "last_post_at": "2026-12-26T07:05:00+08:00",
      "last_post_url": "https://www.instagram.com/p/PRAY4KIDS01/",
      "missing_today": false,
      "scheduled_count": 0,
      "pending_approval_count": 0,
      "followers": 5310,
      "engagement_7d": { "total": 610, "delta_pct": 4.8, "trend": "up" },
      "unread_dm_count": 0,
      "unread_comment_count": 1,
      "weekly_insight": "經文禱告圖卡分享數持續成長。"
    }
  ]
}
```
