# GrantFlow 部署與網絡防護指南

本文件説明如何把工作台從本機演示搬到容器或雲端，並説明隨附的防護機制與上線檢查清單。所有設定均可透過環境變數完成，不需修改程式碼。

## 一、四種啟動方式

| 方式 | 指令 | 適用場景 |
|---|---|---|
| 本機 | `./scripts/start.sh local` 或 `python app.py` | 開發、演示、決賽現場 |
| 遠端程序 | `./scripts/start.sh remote` | 已有 HTTPS 反向代理的虛擬機 |
| 容器 | `./scripts/start.sh docker` | 本機或自建伺服器一鍵啟動 |
| 雲端 | 複製 `deploy/fly.toml` 或 `deploy/render.yaml` 後部署 | 需在異地隨時啟動、自動重啟 |

本機模式只監聽 `127.0.0.1`，即使忘記設防火牆也不會直接暴露到公網。遠端與容器模式把監聽地址改為 `0.0.0.0`，必須同時設定 `GRANTFLOW_ALLOWED_HOSTS` 為實際對外域名。Dockerfile 的安全預設為 `GRANTFLOW_ALLOWED_HOSTS=localhost,127.0.0.1`（不再寫死 `*`）；直接 `docker run` 獨立跑鏡像時必須以 `-e GRANTFLOW_ALLOWED_HOSTS=<域名>` 顯式覆蓋，或使用已覆蓋的 `deploy/fly.toml`／`deploy/render.yaml` 模板，否則 Host 頭校驗會擋下外部請求。**遠端模式不會建立弱口令演示賬號**（demo/reviewer_demo/approver_demo/finance_demo）；若沿用本機資料庫，啟動時會自動停用這些賬號，並由 `GRANTFLOW_BOOTSTRAP_PASSWORD` 建立或保留管理員。

容器資料寫入具名卷 `grantflow-data`，掛載點 `/data`；`grantflow.sqlite3`（個案）與 `auth.sqlite3`（帳號與工作階段）都在該目錄，重建容器不會遺失資料。備份時直接複製卷內檔案，並停止服務後操作以確保一致性。

## 二、環境變數

| 變數 | 説明 | 預設 |
|---|---|---|
| `GRANTFLOW_HOST` | 監聽地址 | `127.0.0.1` |
| `GRANTFLOW_PORT` | 監聽埠 | `8000` |
| `GRANTFLOW_DB` | 個案資料庫路徑 | `output/grantflow.sqlite3` |
| `GRANTFLOW_OIDC_ISSUER` | 機構 IdP 的 issuer（必須 `https`；本機迴環可用 `http`） | 空（未配置即不啟用 SSO） |
| `GRANTFLOW_OIDC_CLIENT_ID` | OIDC 客戶端 ID | 空 |
| `GRANTFLOW_OIDC_CLIENT_SECRET` | OIDC 客戶端密鑰（機密客戶端用；只從環境變數讀取，不落盤、不進日誌） | 空 |
| `GRANTFLOW_OIDC_REDIRECT_URI` | 回調地址，須與 IdP 註冊值完全一致，結尾為 `/auth/oidc/callback` | 空 |
| `GRANTFLOW_OIDC_SCOPES` | 授權範圍（需含 `openid`） | `openid profile email` |
| `GRANTFLOW_OIDC_ALLOW_HS256` | `1`／`true` 才允許 HS256 驗簽；**僅供測試**，生產須 RS256／ES256 | 空（關閉） |
| `GRANTFLOW_SESSION_SECRET` | OIDC state Cookie 的簽名密鑰，**至少 32 字元**；遠端／多 worker 必須明確設定 | 空（本機隨機產生，重啟即失效） |
| `GRANTFLOW_SESSION_IDLE_HOURS` | 工作階段閒置期限（小時，隨活動滑動） | `8` |
| `GRANTFLOW_SESSION_ABSOLUTE_HOURS` | 工作階段絕對期限（小時，自建立起算、不隨活動延長） | `12` |
| `GRANTFLOW_ALLOW_LOCAL_LOGIN` | 遠端模式允許本地口令登入（`/api/auth/login`）；只供尚未遷移到 OIDC 的舊部署 | 空（遠端關閉） |
| `GRANTFLOW_ALLOW_LOCAL_ADMIN` | 允許**非迴圈**來源使用 admin Basic 應急登入；預設只限本機 | 空（關閉） |
| `GRANTFLOW_BOOTSTRAP_PASSWORD` | 首次啟動的管理員口令；留空即隨機產生並列印一次 | 空 |
| `GRANTFLOW_VAULT_PASS` | 加密密鑰環主口令；不設定則無法讀取已存憑據 | 空 |
| `GRANTFLOW_ALLOWED_HOSTS` | Host 白名單，以逗號分隔；`*` 表示不限制（不建議正式使用） | `127.0.0.1,localhost,testserver` |
| `GRANTFLOW_ALLOWED_CIDRS` | 可選 IP 網段白名單，以逗號分隔 | 空 |
| `GRANTFLOW_TRUST_PROXY` | 只在可信反向代理後設為 `true` | `false` |
| `GRANTFLOW_HTTPS_ONLY` | 加入 HSTS 響應頭；須確保前端已啟用 HTTPS | `false` |
| `GRANTFLOW_RATE_LIMIT_PER_MIN` | 每地址每分鐘最多請求數 | `120` |
| `GRANTFLOW_AUTH_FAIL_LIMIT` | 連續 401/403 達此數即封鎖 | `10` |
| `GRANTFLOW_BAN_MINUTES` | 封鎖持續分鐘數 | `15` |
| `GRANTFLOW_PUBLIC_ORIGINS` | 額外允許的寫入 Origin；留空即只接受同源 | 空 |
| `GRANTFLOW_NOTICE_TRANSPORT` | 通知傳送端：`file`（寫入 outbox 檔案，乾跑）或 `smtp` | `file` |
| `GRANTFLOW_OUTBOUND` | 設為 `1` 才允許 smtp **真正對外寄信**；未設時 smtp 一律不啟用 | 空 |
| `GRANTFLOW_SMTP_HOST` | SMTP 伺服器主機名（`smtp` 模式必填） | 空 |
| `GRANTFLOW_SMTP_PORT` | SMTP 連線埠 | `587` |
| `GRANTFLOW_SMTP_STARTTLS` | STARTTLS；只有 `0`/`false`/`no`/`off` 會關閉，其餘一律要求 TLS | 開啟 |
| `GRANTFLOW_SMTP_USER` | SMTP 登入帳號；留空即匿名寄送 | 空 |
| `GRANTFLOW_SMTP_PASSWORD` | SMTP 登入口令（只從環境變數讀取，不寫入版本庫、也不落日誌） | 空 |
| `GRANTFLOW_SMTP_TIMEOUT` | SMTP 連線／讀寫逾時（秒） | `30` |
| `GRANTFLOW_NOTICE_FROM` | 通知寄件人地址（`smtp` 模式必填） | 空 |
| `GRANTFLOW_OUTBOX_DIR` | 檔案型 outbox 目錄（`.eml` 落盤處；含申請人電郵與結果正文） | 資料庫同目錄 `outbox/` |
| `GRANTFLOW_WORKER` | 背景派發 worker：`1` 啟用、`0` 停用 | `1` |
| `GRANTFLOW_WORKER_INTERVAL` | worker 每輪間隔秒數（下限 `0.1`，避免緊密輪詢） | `2` |
| `GRANTFLOW_NOTICE_MAX_ATTEMPTS` | 單一通知最多嘗試次數，耗盡即判死（`dead`）待人工處理 | `5` |
| `GRANTFLOW_NOTICE_BACKOFF_BASE` | 重試退避基數（秒），實際延遲為 base × 2^(n-1) | `30` |
| `GRANTFLOW_NOTICE_BACKOFF_CAP` | 重試退避上限（秒） | `3600` |
| `GRANTFLOW_NOTICE_SEND_TIMEOUT` | 判定 `sending` 逾時的秒數；逾時由下一輪回收並算一次嘗試 | `120` |
| `GRANTFLOW_CASE_SCOPE` | 設為 `1` 才啟用個案級授權（讀寫皆過濾）；不設則授權表等於未啟用 | `false` |
| `GRANTFLOW_LOGIN_VERIFY` | 異地登入二次驗證：`off`（預設）／`new_location`（僅異地挑戰）／`always`（每次挑戰） | `off` |
| `GRANTFLOW_GEOIP_DB` | 可選離線 GeoIP 庫路徑；缺庫時粗判（loopback／私網／公網前綴），不影響 OTP 挑戰 | 空 |
| `GRANTFLOW_IP_BLACKLIST` | 可選 IP／CIDR 黑名單（逗號分隔），命中在風險分加 50 並寫審計 | 空 |

數值變數會被夾在合理範圍內，例如連線埠限制在 1 至 65535、worker 間隔下限 0.1 秒、嘗試次數下限 1、逾時下限 1 秒、退避不為負。非數字或非有限值（`inf`／`nan`）不是合法設定：worker 的間隔／次數／退避／逾時會回退到預設值（且只在 `GRANTFLOW_WORKER` 啟用時才解析，停用 worker 不會因這些變數打錯而啟動失敗）；SMTP 的 `GRANTFLOW_SMTP_PORT`／`GRANTFLOW_SMTP_TIMEOUT` 在遠端模式仍會令啟動失敗（超範圍值先夾緊、不中止），本機模式則回落 `file` 並在日誌說明。

## 二之一、通知寄送

通知派發預設是**乾跑**：`GRANTFLOW_NOTICE_TRANSPORT=file`，已簽發個案的結果通知只寫成 `.eml` 到 `GRANTFLOW_OUTBOX_DIR`（預設與資料庫同目錄的 `outbox/`），完全不對外寄信，也不需任何 SMTP 設定。這適合演示、決賽現場與本機驗收；要查看實際寄出的內容，直接以文字編輯器開啟該目錄的 `.eml`。

通知正文（簽發正文＋計劃頁腳＋免責聲明）在**預覽與派發時都會過同一個輸出閘門**：預覽顯示的就是實際寄出的文字，敏感值（例如頁腳電郵）會以 `[EMAIL_…]` 等佔位符取代；台賬外數字（例如頁腳自行寫入的金額）只標記、不修改原文，命中會記在個案審計的 `notice_queued` 詳情供人工覆核。

要真正寄信，**四個條件必須同時成立**：`GRANTFLOW_NOTICE_TRANSPORT=smtp`、`GRANTFLOW_OUTBOUND=1`、`GRANTFLOW_SMTP_HOST` 已設、`GRANTFLOW_NOTICE_FROM` 已設（寄件人）。`GRANTFLOW_SMTP_USER`/`GRANTFLOW_SMTP_PASSWORD` 可留空（匿名寄送），但多數機構 SMTP 需要認證；`GRANTFLOW_SMTP_STARTTLS` 預設要求 TLS，只有明確設為 `0`/`false`/`no`/`off` 才會關閉（此舉會令帳密走明文，僅限內網測試）。`GRANTFLOW_SMTP_PORT`/`_TIMEOUT` 必須是數字。

**遠端模式設定錯誤會啟動即失敗**：`GRANTFLOW_HOST` 非 loopback（即遠端／容器部署）時，若要求 smtp 但 `GRANTFLOW_OUTBOUND` 未設、缺 host／from，或 `_PORT`／`_TIMEOUT` 無法解析，`create_app` 會直接拋出 `ValueError` 而不啟動——避免「以為已對外寄信」。本機模式則回落 file transport，並在啟動日誌逐行印出原因。

outbox 目錄含申請人電郵與結果正文（明文 PII）：部署時請把 `GRANTFLOW_OUTBOX_DIR` 指到只有服務賬號可讀寫的位置，納入備份與保留政策，**不要**放在公開靜態目錄或版本庫內。多實例部署時，只在一個實例設 `GRANTFLOW_WORKER=1`，其餘設 `0`——同一列不會被同時寄出（領取為條件式更新），但多個 worker 只會加重 SQLite 寫鎖競爭，且崩潰回收要等 `GRANTFLOW_NOTICE_SEND_TIMEOUT`。投遞語義是「至少一次」：寄送途中崩潰或逾時回收後重試，收件人可能收到重複通知；退信（DSN）不會自動回流，須由操作員在佇列頁「登記退信」後再「重送」。

## 二之一之二、異地登入二次驗證（郵件 OTP）

`GRANTFLOW_LOGIN_VERIFY` 預設 `off`，原有登入與演示流程完全不變。要在答辯現場展示安全能力，按以下步驟開啟：

1. **給賬號登記電郵**：OTP 寄到 `accounts.email`。以管理員在本機執行：
   `python -c "from kkg.auth import AuthStore; AuthStore('output/auth.sqlite3').set_oidc_binding('admin', email='you@example.com')"`（路徑改為實際驗證庫）。沒有電郵的賬號在挑戰模式下一律 fail-closed 回 `503`，不靜默放行。
2. **設定寄信**：沿用通知寄送的 transport（預設 `file`，OTP 只寫入 outbox 的 `.eml`，適合離線演示）。要真寄 SMTP 須同時設 `GRANTFLOW_NOTICE_TRANSPORT=smtp`、`GRANTFLOW_OUTBOUND=1`、`GRANTFLOW_SMTP_HOST`、`GRANTFLOW_NOTICE_FROM`。**寄信失敗一律回 `503`，絕不直接放行**。
3. **啟動**：`GRANTFLOW_LOGIN_VERIFY=new_location python app.py`（或 OIDC 遠端部署）。以管理員先用一個公網 IP 登入建立基線，再換另一公網 IP 登入：口令正確仍回 `202`，前端彈出驗證碼對話框，輸入電郵內的 6 位碼後才拿到正式 token。
4. **後台分流**：`always` 模式每次登入都挑戰；`new_location` 只在「已知公網地點切換」時挑戰，回環（本機開發）與私網一律不挑戰，避免演示誤報。OIDC 回調同樣接入，`email_verified` 只證明郵件歸屬、不替代地點挑戰。

**私隱與暴力防護**：IP 存 SHA-256 前 16 位（以 session secret 加鹽）、OTP 存與 challenge token 綁定的摘要，明文只在判定時短暫存在內存、不落庫。challenge token 是高熵隨機值且**不是憑證**，不能以它訪問任何 API；驗證碼錯 5 次即鎖定；重發有 30 秒冷卻期；已消費的挑戰重放回 `401`。異地事件 `login_new_location`、挑戰簽發／失敗／寄信失敗都寫入審計鏈，詳情只含哈希與地點標籤，不含明文 IP、口令或 OTP。風險評分（異地 +40、非辦公時段 +10、黑名單 +50）寫入審計詳情供評審展示。

**P3 加固行為變化**：
- **challenge token 不走 URL query**：OIDC 挑戰改導向 `/login#challenge=<token>`（URL fragment 不會被瀏覽器送到伺服器，不進反向代理／伺服器存取日誌）；前端讀取後即時清掉地址欄殘留。202 JSON 路徑本來就不經 URL，行為不變。
- **每賬號活躍挑戰上限 3 個**：同一賬號名下未消費且未過期的挑戰達 3 個時，再觸發異地挑戰一律回 `401` 統一文案（與驗證碼失敗同語義，不透露是上限）並記 `challenge_limit_hit` 審計、**不再寄送新郵件**——防止持有效口令者換 IP 給目標收件匣刷驗證碼郵件。挑戰消費或過期後名額即釋放。
- **非辦公時段按賬號時區判定**：新增 `GRANTFLOW_LOGIN_TIMEZONE`（IANA 時區名，如 `Asia/Hong_Kong`），供伺服器在境外／UTC 時糾正「深夜 +10」誤判；預設空值＝伺服器本地時區，行為與先前一致，時區無效時自動降級。

## 二之二、機構單一登入（OIDC）與工作階段

企業採購與安全審查最先看的三件事是「誰能登入、誰能看到哪個計劃、事後能否證明記錄未被改動」。遠端部署請一律使用機構 IdP：

```bash
export GRANTFLOW_OIDC_ISSUER=https://login.example.edu.hk/tenant-id/v2.0
export GRANTFLOW_OIDC_CLIENT_ID=<應用程式（客戶端）ID>
export GRANTFLOW_OIDC_CLIENT_SECRET=<客戶端密鑰>          # 只從環境／密鑰管理服務注入
export GRANTFLOW_OIDC_REDIRECT_URI=https://grantflow.example.edu.hk/auth/oidc/callback
export GRANTFLOW_SESSION_SECRET=<至少 32 字元的隨機值>     # 多 worker 或重啟後仍要保留登入就必須設定
```

- **失敗即拒絕啟動**：只要設定了任何一個 `GRANTFLOW_OIDC_*`，遠端模式在設定不完整或 issuer 非 https 時直接拒絕啟動（避免一個錯字悄悄退回本地口令登入）；本機模式只警示並停用 SSO。
- **登入流程**：`GET /login` → `GET /auth/oidc/login`（state／nonce／PKCE，10 分鐘一次性簽名 Cookie）→ IdP → `GET /auth/oidc/callback` 驗簽並按 `sub`（次選已驗證 `email`）關聯**預配賬號**；未預配一律 403 並記 `login_denied`，不自動建號。因此上線前必須先在 `auth.sqlite3` 建立賬號並填好 `email`（首次登入會按已驗證電郵關聯並寫回 `oidc_subject`），或由運維以 `AuthStore.set_oidc_binding()` 預先綁定 `sub`；本階段沒有遠端綁定端點。
- **工作階段**：`grantflow_session` 為 HttpOnly、SameSite=Lax、Path=/；遠端模式或 `GRANTFLOW_HTTPS_ONLY=true` 時加 Secure。閒置 8 小時、絕對 12 小時（可用 `GRANTFLOW_SESSION_IDLE_HOURS`／`_ABSOLUTE_HOURS` 調整）。停用賬號會即時撤銷其全部會話，不必等過期。
- **CSRF**：登入時下發非 HttpOnly 的 `grantflow_csrf`；以 Cookie 認證的寫入請求（POST／PUT／DELETE）必須帶同值的 `X-CSRF-Token`，否則 403 並記 `csrf_denied`。工作台前端會自動從該 Cookie 取值，反向代理不可剝除或改寫 Cookie。
- **登出**：前端「登出」按鈕 `POST /auth/logout`（帶 `X-CSRF-Token`），伺服器撤銷會話、清 Cookie、記 `logout` 審計後導回 `/login`。
- **本地應急通道**：本地口令登入在遠端模式預設關閉（`GRANTFLOW_ALLOW_LOCAL_LOGIN=1` 才開）；admin Basic 只允許迴圈來源，非迴圈須明確 `GRANTFLOW_ALLOW_LOCAL_ADMIN=1`。這兩者都是應急開關，不應長期開啟。
- **單 worker 限制**：OIDC 一次性 state 的進程內登記與 SQLite 單寫者限制都不支援多 worker／多實例。遠端部署請以 `uvicorn app:app --workers 1`（或平台的單實例設定）運行；要水平擴展需先把會話與 state 移到外部存儲，屬下一階段工作。

## 二之三、企業信任遷移（計劃成員、會話表、審計鏈）

升級到含身份／授權／審計的版本時，**既有資料庫必須先遷移**，否則舊賬號不是任何計劃的成員（會看到空登記冊），個案庫也沒有審計鏈。遷移工具是 `scripts/migrate_enterprise.py`，預設 dry-run：

```bash
# 1) 先停服務（或至少停止寫入），並自行備份一份
python scripts/migrate_enterprise.py --db output/grantflow.sqlite3           # dry-run：只印計畫
python scripts/migrate_enterprise.py --db output/grantflow.sqlite3 --verify  # 遷移前應回 1（缺表／缺成員）

# 2) 執行遷移（--apply 預設備份兩個庫到 <db>.bak-<UTC 時間戳>）
python scripts/migrate_enterprise.py --db output/grantflow.sqlite3 --apply

# 3) 覆核通過才啟動服務
python scripts/migrate_enterprise.py --db output/grantflow.sqlite3 --verify  # 應回 0
```

- 認證庫預設是與個案庫同目錄的 `auth.sqlite3`，不同路徑時用 `--auth-db`；計劃配置目錄用 `--configs`（預設 `configs/`）。`--backup DIR` 可把備份集中到指定目錄，`--no-backup` 明確跳過（不建議）；`--report PATH` 輸出 JSON 摘要。
- 遷移做的事：建立／升級 `audit_events`、`audit_seals`（個案庫）與 `accounts`、`plan_members`、`web_sessions`（認證庫）；把每個非 admin／audit 賬號按全局角色加入每個已配置計劃（**只補缺失，不改已存在／已收窄的角色**）；寫一筆創世審計 `system_migrated`（actor=`system`，首行 `prev_hash` 全 0）。
- **冪等**：重跑 `--apply` 不會新增成員、不會重複寫創世事件；第二次的新增數為 0。若個案庫交易失敗，整批成員回填一併撤銷（跨兩個 SQLite 檔沒有原子交易，極窄情況下可能只留下創世審計，重跑一次即可補齊）。
- **退出碼**：`0` 成功／覆核通過；`1` 遷移失敗或覆核發現不一致（缺表、缺成員、鏈異常、缺創世事件）；`2` 參數或環境問題（找不到資料庫／配置）。
- **遷移後收窄權限**：遷移慣例是「全員加入所有既有計劃」以維持升級前的可見範圍；上線後應以 `GET/POST/DELETE /api/plans/{program_id}/members`（admin）逐一收窄到實際職責，並保留 `access_denied`／`plan_member_granted`／`plan_member_revoked` 審計記錄。
- 遷移**不回填歷史審計**：啟用前的操作只留在個案 `audit` 投影中；鏈從創世事件起算。

啟用 `GRANTFLOW_CASE_SCOPE=1` 時，授權表（`GET/PUT /api/access/grants`）須包含**所有需要寫操作的帳號**，不限評委：經辦要收件指派、主管要簽發、財務要登記台帳，任一角色未列入，其讀寫都會收到「找不到個案」。這是個案存在但無權查看時刻意與不存在同碼的設計，避免外界枚舉個案，不是權限故障。管理員不受白名單約束。排查時先以該帳號登入 `GET /api/auth/me` 確認 `case_scope` 為 `true`，再請管理員檢查 `PUT /api/access/grants` 是否漏登該帳號。工作台在啟用個案授權而目前帳號零可見個案時，列表頁會顯示對應提示，說明從何處查起。

**規模預算**：個案級授權下的個案清單與通知佇列，目前每請求會載入計劃內全部個案／通知後在應用層過濾（`CaseStore.list` 與 `Workspace.notices` 的 docstring 有實測數字與下推路徑）。單庫數千宗個案、萬條以下通知的機構部署不受影響；規模明顯超出時應先做 SQL 下推再上量，不要在無感知的情況下讓回應時間線性劣化。

## 三、雲端範例

`deploy/fly.toml`：香港區域、持久卷 `/data`、強制 HTTPS、`/healthz` 檢查、至少一台機器常駐。使用前把 `app` 名稱與 `GRANTFLOW_ALLOWED_HOSTS` 換成自己的域名，建立同名卷後執行 `fly deploy`。

`deploy/render.yaml`：Render Blueprint，含磁碟掛載與健康檢查路徑。需選用支援持久磁碟的方案；`GRANTFLOW_BOOTSTRAP_PASSWORD` 與 `GRANTFLOW_VAULT_PASS` 以 `sync: false` 要求在後台手動填入，不會寫入版本庫。

兩個範例都把 `GRANTFLOW_TRUST_PROXY` 設為 `true`，因為平台負載均衡器會附加轉發標頭；若改為直接在公網 IP 上運行 Python 程序，必須改回 `false`。

## 四、HTTPS 反向代理範例

以下為 Nginx 片段，讓公網流量以 HTTPS 進入，再轉發到本機 8000 埠：

```nginx
server {
    listen 443 ssl http2;
    server_name grantflow.example.edu.hk;

    ssl_certificate     /etc/letsencrypt/live/grantflow.example.edu.hk/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/grantflow.example.edu.hk/privkey.pem;

    client_max_body_size 12m;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host              $host;
        proxy_set_header X-Real-IP         $remote_addr;
        proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Host  $host;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

對應環境變數：

```bash
export GRANTFLOW_HOST=127.0.0.1
export GRANTFLOW_ALLOWED_HOSTS=grantflow.example.edu.hk
export GRANTFLOW_TRUST_PROXY=true
export GRANTFLOW_HTTPS_ONLY=true
```

Origin 檢查會以 `X-Forwarded-Proto` 與 `X-Forwarded-Host` 還原對外地址，因此瀏覽器提交的 `https://grantflow.example.edu.hk` 會被視為同源；若兩者不一致，寫入操作會被拒絶。若前端使用另一個域名，可把它加入 `GRANTFLOW_PUBLIC_ORIGINS`。

## 五、防護機制

1. **Host 與 Origin 約束**：`TrustedHostMiddleware` 擋掉偽造 Host；所有非讀取請求必須來自同源或已列出的 Origin。
2. **可選 IP 網段白名單**：`GRANTFLOW_ALLOWED_CIDRS` 適合校內或機構內網服務；不在清單的地址直接回 403。
3. **速率限制**：以單調時鐘實作滑動窗口，每地址獨立計數；超限回 429 並附 `Retry-After`。健康端點不計入。
4. **失敗封鎖**：連續 401/403 達閾值即臨時封鎖；封鎖期內即使口令正確也先回 429，期滿自動解除。
5. **安全響應頭**：CSP、`X-Content-Type-Options`、`X-Frame-Options`、`Referrer-Policy`、`Permissions-Policy`、Cross-Origin 標頭，以及HTTPS啟用時的 HSTS。
6. **安全日誌**：`output/security.log` 以 JSON 行記錄事件、時間、地址、路徑與狀態碼；不含請求本文、授權頭或口令，並對 `password=`/`token=` 等形式再遮蔽。
7. **代理標頭信任邊界**：只有 `GRANTFLOW_TRUST_PROXY=true` 才讀取 `X-Forwarded-For`，且取最右值（由最後一跳代理追加），降低客戶端偽造的風險。
8. **請求大小上限**：表單與附件沿用收件層的檔案上限，超額請求在進入業務邏輯前回 413。
9. **身份與輸出**：Basic 已驗證憑據有 5 分鐘記憶體快取以避免每請求重算 scrypt，停用賬號即時清空；所有對外物料（評審包、Excel、通知）必經 `output_gate.py` 的 `ensure_safe_output()`。注入偵測只作提示、不保證攔截，仍須人工覆核。
10. **密鑰邊界**：`vault_cli.py keys` 只列出可用憑據名稱；模型客戶端直接向密鑰環取值，明文不寫入 `os.environ`，避免從 `/proc/<pid>/environ` 外洩。

以上防護攔截的是常見的探測、暴力嘗試與資源消耗攻擊。它不是 WAF 的替代品；正式服務仍應配合防火牆、平台層 DDoS 防護與及時更新依賴。

## 六、健康檢查與事故處理

- `GET /healthz`：進程存活即回 200 與版本號；容器健康檢查與平台探測使用此端點。
- `GET /readyz`：實際執行一次資料庫讀取；失敗回 503，讓負載均衡器暫停派流量。
- 兩者都不需要登入，也不記錄業務資料；若健康檢查失敗，先查看容器日誌與資料庫掛載權限。
- 大量 429：檢查是否被反向代理還原成同一地址（例如未在代理設定 `X-Forwarded-For`），再考慮調高 `GRANTFLOW_RATE_LIMIT_PER_MIN`。
- 大量 403：確認 Host、Origin 與 CIDR 設定是否與實際域名／網段一致。
- 忘記管理員口令：停止服務後刪除 `auth.sqlite3` 並重新啟動，系統會以 `GRANTFLOW_BOOTSTRAP_PASSWORD` 重建初始帳號；此操作會清除所有本機帳號與工作階段，個案資料不受影響。
- **過期資料清理**：每次啟動會自動清一次過期登入挑戰；正式維運建議每週執行 `python cli.py cleanup --db <案例庫路徑>`，同時清理過期登入挑戰與過期 Web 會話（輸出各別刪除行數）。用 cron 例如每週日凌晨：`0 3 * * 0 cd /opt/grantflow && python cli.py cleanup --db /data/grantflow.sqlite3`。

## 七、上線檢查清單

- [ ] `GRANTFLOW_HOST` 與 `GRANTFLOW_ALLOWED_HOSTS` 已按實際部署環境設定。
- [ ] HTTPS 已由平台或反向代理強制啟用，`GRANTFLOW_HTTPS_ONLY=true`。
- [ ] 演示帳號已停用，管理員口令由環境變數提供且足夠強度。
- [ ] 持久化卷已掛載，`grantflow.sqlite3` 與 `auth.sqlite3` 有備份。
- [ ] `GRANTFLOW_VAULT_PASS` 已設定，模型憑據只經密鑰環寫入。
- [ ] `/healthz` 與 `/readyz` 在平台可達，告警已接管異常狀態。
- [ ] `output/security.log` 有輪替或集中收集機制。
- [ ] 若服務對象固定，已設定 `GRANTFLOW_ALLOWED_CIDRS`。
- [ ] 通知寄送方式已明確選定：維持 `GRANTFLOW_NOTICE_TRANSPORT=file`（乾跑）或設為 `smtp` 並同時設 `GRANTFLOW_OUTBOUND=1`、`GRANTFLOW_SMTP_HOST`、`GRANTFLOW_NOTICE_FROM` 與 SMTP 憑據，且已實測寄達。
- [ ] `GRANTFLOW_OUTBOX_DIR`（file transport）權限只限服務賬號，已納入備份、保留與清理政策（檔案含申請人電郵與結果正文）。
- [ ] 多實例部署只在一個實例設 `GRANTFLOW_WORKER=1`，其餘 `0`；`GRANTFLOW_NOTICE_MAX_ATTEMPTS` 與寄送逾時已按機構政策確認。
- [ ] `GRANTFLOW_OIDC_ISSUER／_CLIENT_ID／_CLIENT_SECRET／_REDIRECT_URI` 已在 IdP 註冊且完全一致；`GRANTFLOW_SESSION_SECRET` 至少 32 字元並由密鑰管理注入。
- [ ] 機構賬號已事先預配並以 `sub`（或已驗證 email）綁定；遠端已關閉本地口令登入與非迴圈 admin 應急通道。
- [ ] `python scripts/migrate_enterprise.py --db <個案庫> --verify` 回 0（表、成員、審計鏈一致），遷移備份已歸檔。
- [ ] 服務以單一 worker／單實例運行（`uvicorn --workers 1`）；水平擴展前先完成會話與 OIDC state 外部化。
