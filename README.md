# Social Scheduler

輕量、可自架、開源的多粉專社群排程與核可平台（專為教會與非營利組織設計）。

- **授權**：MIT License（見 [LICENSE](LICENSE)）
- **目前版本**：見 [VERSION](VERSION) 與 [CHANGELOG.md](CHANGELOG.md)
- **核心設計原則**：**開源核心程式與組織設定完全分離**。品牌視覺（Logo、站名、配色 CSS 變數）、粉專清單、角色權限與 API 金鑰全數透過外部設定檔注入，升級主程式不覆蓋任何組織客製設定。

---

## 核心功能範圍

1. **社群總覽（Warroom Overview 首頁分頁）**：一頁檢視協會九家社群（FB、IG、Threads、TG、Discord、LinkedIn、WhatsApp、X、YouTube）與為孩子禱告 FB／IG（共 11 家）之今日發齊狀態、本平台即時排程／待核可統計、帳號健康度與負責人、追蹤數／近 7 日互動、待回私訊與留言數、以及每週觀察建議。透過無憑證唯讀快照（`SOCIAL_WARROOM_SNAPSHOT_PATH`，預設 `data/warroom_snapshot.json`）對接，具備三態防呆（`ok`／`stale`／`missing`／`invalid`），絕不報 500、絕不以 0 取代未知數據。
2. **貼文編輯與手機預覽**：文案撰寫、段落空行正規化、圖片上傳（轉存 `.jpg` 至 S3／R2 相容貯體）、多粉專與 FB／IG 平台勾選、常用排程時間。
3. **發文日曆**：月檢視、週檢視與清單檢視，手機 390px 單欄無橫向捲軸。
4. **分級核可與稽核紀錄**：支援「例行貼文由編輯自核」與「非例行貼文送核可人審核（含退回填原因）」，所有狀態異動寫入不可變稽核表。
5. **原生 Meta Graph API 排程發布**：背景排程器直接呼叫 Meta Graph API（不依賴第三方社群排程 SaaS），具備冪等鎖、防重複發文檢查與失敗重試。

---

## 快速設定（外部設定檔分離）

所有組織專屬檔案放在 `config/local/`（已由 `.gitignore` 排除，不進版控）：

```bash
cp .env.example .env
cp config/site.example.json config/local/site.json
cp config/channels.example.json config/local/channels.json
cp config/roles.example.json config/local/roles.json
```

| 範本檔案 | 用途 |
|---|---|
| `config/site.example.json` | 組織名稱、網站標題、Logo、頁尾版權、品牌配色 CSS token（含 `schema_version`） |
| `config/channels.example.json` | 各粉專名稱、FB Page ID、是否啟用 IG Business Account、介面備註 |
| `config/roles.example.json` | 角色 Email 對應（`approver`／`editor`／`viewer`）、核可人顯示名稱、例行類別選項 |
| `.env.example` | 狀態資料目錄、戰情室唯讀快照路徑、物件儲存（R2／S3）與背景排程器 Meta 權杖讀取路徑 |

---

## 架構與文件

- **社群戰情室快照規格（`social_warroom/v1`）**：[docs/warroom_snapshot_schema_v1.md](docs/warroom_snapshot_schema_v1.md)
- **W1 技術規格與決策地圖**：[docs/w1-spec.md](docs/w1-spec.md)
- **W1 互動式畫面草圖**（支援離線瀏覽與主題切換預覽）：[docs/wireframe-w1.html](docs/wireframe-w1.html)
- **版本與發版檢查**：執行 `bash tools/check.sh`（涵蓋語法、測試、設定範本驗證與 `VERSION`／`CHANGELOG.md` 一致性）。

## 資料庫熱備份與還原步驟（SQLite WAL）

- **每日熱備份**（禁止對啟用 WAL 的 SQLite 直接 `cp`）：
  ```bash
  SOCIAL_STATE_DIR=/srv/social-scheduler/state \
  SOCIAL_BACKUP_DIR=/srv/social-scheduler/backups \
  bash tools/backup_sqlite.sh
  ```
  腳本以 `umask 077` 搭配 `mkdir -p` 與 `chmod 700` 建立備份目錄，透過 SQLite backup API 產出一致快照並執行 `PRAGMA integrity_check;` 驗證為 `ok` 後才落盤，預設保留最新 30 份。

- **災難還原步驟**：
  1. 暫停排程（註解 `tools/social_dispatch.py` 的 cron）並停止 Web PHP-FPM（例如 `sudo systemctl stop php8.3-fpm`），確保沒有程序寫入。
  2. 將現有資料庫與 WAL 附屬檔整組移至旁邊留存（切勿只蓋掉主檔而殘留舊 `-wal`/`-shm`）：
     ```bash
     TS=$(date +%Y%m%d-%H%M%S)
     mkdir -p /srv/social-scheduler/state/pre-restore-$TS
     mv /srv/social-scheduler/state/social.sqlite* /srv/social-scheduler/state/pre-restore-$TS/
     ```
  3. 放回要還原的備份檔並驗證完整性：
     ```bash
     cp /srv/social-scheduler/backups/social-YYYYMMDD-HHMMSS.sqlite /srv/social-scheduler/state/social.sqlite
     sqlite3 /srv/social-scheduler/state/social.sqlite "PRAGMA integrity_check;"   # 須回 ok
     ```
  4. 校正擁有者與權限（依實際 Web／排程帳號調整）：
     ```bash
     sudo chown www-data:www-data /srv/social-scheduler/state/social.sqlite
     sudo chmod 660 /srv/social-scheduler/state/social.sqlite
     ```
  5. 重啟 PHP-FPM（`sudo systemctl start php8.3-fpm`）並開啟排程，確認介面可正常讀取貼文與稽核紀錄。

## 安全與版控原則

- 所有正式設定與金鑰嚴禁提交至公開倉庫；CI 內建 `gitleaks` 掃描。
- Web PHP 程序僅讀取角色、唯讀戰情室快照與儲存上傳圖片所需的最小權限，**Meta 發文權杖僅由背景排程腳本讀取**。
- 無使用者 Email 標頭之服務權杖（Service Token）一律視為無權核可與無權寫入。
- 所有開發走 feature branch + Pull Request，發版須同步更新 `VERSION`、`CHANGELOG.md` 並建立 annotated tag（`vX.Y.Z`）。
