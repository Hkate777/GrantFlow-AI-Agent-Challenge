# 企業級信任與治理 · 設計規格（身份／授權／審計）

- 日期：2026-12-02
- 狀態：設計完成，待實作（使用者已授權由代理自主推進）
- 範圍：GrantFlow 工作台第一段企業級交付：OIDC 單一登入、Cookie 會話與 CSRF、計劃成員與每計劃角色、獨立哈希鏈審計與校驗。

## 1. 問題與目標

目前系統是「單一機構、本機演示級」：本地賬號 + HTTP Basic/Bearer；角色是全局的；審計事件寫在個案 JSON 的 `audit` 陣列；沒有獨立、可自證的審計記錄。機構採購與安全審查最先卡的三件事——**誰能登入、誰能看到哪個計劃、事後能否證明記錄未被改動**——目前只完成了一部分。

本階段目標：

1. **OIDC 單一登入**：授權碼 + PKCE，JWKS 驗簽，服務端會話，HttpOnly Cookie，CSRF 防護；本地 admin 僅作應急通道。
2. **計劃級授權**：計劃成員 + 每計劃角色；列表、詳情、寫入、簽發、台帳、通知派發全部按計劃隔離；admin 全權、audit 跨計劃只讀。
3. **可自證審計**：獨立、只追加的 `audit_events` 表，全局序號 + 前序哈希 + 事件哈希；按日/手動 seal；校驗與 JSONL 導出端點；個案 `audit` 保留為展示投影。
4. **可遷移**：現有賬號與行為不因升級中斷；一次遷移把現有角色映射為既有計劃的成員。
5. **不新增運行時依賴**：JWT/JWKS 驗簽用已安裝的 `cryptography` 與標準庫實作。

非目標（本階段不做）：SAML、SCIM、MFA（交由 IdP）、多機構租戶隔離、外部 WORM/SIEM 實時轉發、審計歷史回填。

## 2. 已確認決策

| 題目 | 決定 |
|---|---|
| SSO | OIDC Authorization Code + PKCE；SAML 留接口後續 |
| 會話 | 服務端會話 + HttpOnly/Secure/SameSite=Lax Cookie + CSRF 雙提交 |
| 授權 | 計劃成員 + 每計劃角色；admin 全權；audit 跨計劃只讀；評審另需個案指派 |
| 審計 | 同庫 `audit_events` 哈希鏈 + `audit_seals` + 校驗/導出端點；只從啟用後開始，不回填歷史 |
| 賬號 | 管理員預配；首次 OIDC 登入按 `sub`（次選 verified email）關聯；未預配拒絕 |
| 應急 | 本地 admin Basic 僅 loopback，遠端需 `GRANTFLOW_ALLOW_LOCAL_ADMIN=1` |

## 3. 架構與檔案

```
src/kkg/oidc.py        OIDC discovery、JWKS 快取、JWT 驗簽、授權碼換 token（cryptography/標準庫）
src/kkg/session.py     Web 會話：隨機 token、SHA-256 存庫、Cookie、CSRF、撤銷
src/kkg/access.py      計劃成員模型與授權判斷（有效角色、列表過濾、越權審計）
src/kkg/audit.py       只追加審計表、哈希鏈、seal、verify、export
src/kkg/auth.py        （改）accounts 增加 oidc_subject/email；Web 會話表；停用撤銷
app.py                 （改）OIDC 端點、Cookie/CSRF 認證、計劃過濾、成員管理與審計端點
src/kkg/workspace.py   （改）計劃過濾、審計雙寫、計劃成員檢查委派
web/app.js             （改）登入入口、登出、使用者/角色顯示、403 提示
scripts/migrate_enterprise.py  一次性遷移：建表、為現有賬號建立計劃成員、建立審計鏈起點
docs/                  部署、環境變數、運維與安全說明
```

邊界原則：`oidc.py` 只做協議與驗簽；`session.py` 只做會話/Cookie/CSRF；`access.py` 只做授權決策；`audit.py` 只做記錄與校驗。上層（app/workspace）組合它們，不重複實作安全規則。

## 4. 身份與會話

### 4.1 OIDC 流程

- `GET /auth/oidc/login`：生成 `state`、`nonce`、PKCE verifier（簽名短時 Cookie，10 分鐘），302 到授權端點。
- `GET /auth/oidc/callback`：校驗 state Cookie 與 nonce，`POST` token 端點換取 ID Token（`httpx`，逾時 10s，禁用重定向），按 discovery 的 `jwks_uri` 取 JWKS（快取 1 小時，`kid` 輪換容忍）。
- 驗簽與聲明：算法白名單 `RS256`/`ES256`/`HS256`（HS256 僅供測試）；校驗 `iss`、`aud`、`exp`、`nbf`、`nonce`（時鐘偏差 60s）。`sub` 必填；`email` 與 `email_verified` 用於關聯。
- 賬號關聯：預配賬號的 `oidc_subject` 或 `email` 匹配；匹配後寫回 `oidc_subject`（首次）；無匹配 → 403 + 審計 `login_denied`。不自動建號。
- 成功：建立 Web 會話，Set-Cookie，302 到 `/`；失敗：302 `/login?error=...` 並審計。
- `POST /auth/logout`：撤銷會話、清 Cookie、審計 `logout`。

### 4.2 Web 會話

- 32 字節隨機 token；庫中存 SHA-256；`web_sessions(token_hash, account_id, created_at, expires_at, last_seen, revoked, csrf_secret)`。
- Cookie：`grantflow_session`，`HttpOnly`、`SameSite=Lax`、`Path=/`；HTTPS 或遠端模式加 `Secure`；idle 8h、absolute 12h（`GRANTFLOW_SESSION_IDLE_HOURS`/`_ABSOLUTE_HOURS`）。
- 每次請求校驗賬號存在且未停用；停用/角色變更撤銷全部會話。
- CSRF：登入時下發非 HttpOnly `grantflow_csrf`；非 GET/HEAD/OPTIONS 且以 Cookie 認證時，要求 `X-CSRF-Token` 與 Cookie 常數時間相等；OIDC 回調豁免；保留 Origin 檢查。
- 認證優先序：Cookie 會話 → Bearer（既有 API 客戶端）→ Basic（僅 admin 應急）。`request.state.auth_kind` 供審計。
- 瀏覽器登入頁：`GET /login` 返回靜態頁（機構登入按鈕、錯誤提示）；未配置 OIDC 時顯示本地帳號說明。`/` 與靜態資源保持公開。

## 5. 計劃成員與授權

### 5.1 模型

- `plan_members(plan_id, account_id, role, granted_by, granted_at)`，`UNIQUE(plan_id, account_id)`，`role ∈ operator/reviewer/approver/finance`。
- 全局角色：`accounts.role ∈ admin/audit/operator/...`。`admin` 全權；`audit` 全計劃只讀；其餘以計劃成員為準（保留全局角色僅為遷移與顯示兼容）。
- 有效角色：admin → 全部；audit → 只讀；否則 `plan_members` 該計劃角色。
- 評審：計劃成員（reviewer）+ 個案指派（現有 `assignments`）雙閘。

### 5.2 授權面

- `/api/programs` 只返回可訪問計劃（admin/audit 全部）。
- `/api/cases`：operator/approver/finance 只返回成員計劃；reviewer 仍只返回被指派且未迴避個案（並要求計劃成員）。
- 個案詳情/導出/可追溯/報告：要求計劃訪問；reviewer 另需個案指派（現有規則）。
- 寫入：收件/補件/指派＝operator（該計劃）；評分＝reviewer（指派）；簽發＝approver（該計劃）；台帳＝finance（該計劃）；通知派發＝operator/approver（該計劃）。
- 成員管理 API（admin）：`GET/POST/DELETE /api/plans/{program_id}/members`；寫審計 `plan_member_granted`/`plan_member_revoked`。
- 越權：403 + 審計 `access_denied`（帳號、計劃、所需角色、方法、路徑；不含正文）。

## 6. 審計哈希鏈

### 6.1 表

```
audit_events(
  seq INTEGER PRIMARY KEY,        -- 全局遞增，單寫者由 SQLite 保證
  at TEXT NOT NULL,               -- UTC ISO
  actor_id TEXT, actor_name TEXT,
  action TEXT NOT NULL,
  subject TEXT,                   -- case_id / plan_id / account_id
  detail TEXT,                    -- 已脫敏摘要
  request_id TEXT,
  prev_hash TEXT NOT NULL,
  hash TEXT NOT NULL UNIQUE
)
audit_seals(seq INTEGER PRIMARY KEY, hash TEXT NOT NULL, count INTEGER NOT NULL, sealed_at TEXT NOT NULL)
```

- `hash = sha256(seq|at|actor_id|actor_name|action|subject|detail|request_id|prev_hash)`（JSON 規範化、UTF-8；整行除 hash 外全部入帳）。
  `at` 必須帶時區並正規化為 UTC ISO，裸本地時間拒絕入庫（否則跨機器無法重算）。
- 追加：在同一寫入事務中 `SELECT MAX(seq), hash`，寫入新行；`prev_hash` 為前一行 hash，首行用 64 個 `0`。追加／seal 需呼叫方的寫事務（`BEGIN IMMEDIATE`）；讀事務內追加在併發寫者存在時以 `database is locked` 失敗，不得排隊後亂序。
- 只追加：不提供 UPDATE/DELETE API；資料庫層可加觸發器阻止改寫。
- 可證明範圍：中間插入／刪除或改寫任一欄位必被 `verify` 發現；**尾端截斷留下的前綴自身自洽**，只有覆蓋該位置的 seal 能證明，且 seal 本身被刪只能令 `seals_checked` 下降。`sealed_at` 不入哈希。
- seal：`POST /api/audit/seal`（admin）把當前最後 seq/hash/count 寫入 `audit_seals`；`GET /api/audit/verify` 重算全鏈並核對 seals，回傳 `{ok,count,last_seq,first_bad,seals_checked}`。`first_bad` 只為 `None` 或 ≥ 1 的整數，消費者以 `is None` 判斷。
- 導出：`GET /api/audit/export`（admin/audit）輸出 JSONL（每行含全部欄位與 hash），附 `Content-Disposition`；`export_rows` 本身不設上限，端點層必須夾 `limit`。
- 審計事件：認證（成功/拒絕/登出）、授權拒絕、計劃成員變更、個案生命週期、評分/簽發、通知派發、審計 seal/export/verify（verify 本身也記錄）。
- 個案 `audit` 保留為投影：`workspace._event` 同時寫入個案與鏈；若鏈寫入失敗，業務寫入回滾（同一事務），避免「有業務無審計」。

## 7. 遷移與兼容

`scripts/migrate_enterprise.py`（dry-run 預設、單一交易、備份）：

1. 建 `plan_members`、`web_sessions`、`audit_events`、`audit_seals`、accounts 新欄位（`oidc_subject`、`email`）。
2. 為現有每個計劃（configs 中的 program_id）建立成員：現有 operator/approver/finance/reviewer 賬號按全局角色加入所有計劃；demo 賬號同樣。admin 不建成員；audit 若存在則全局。
3. 寫一條創世審計 `system_migrated`（actor=system），作為鏈首。
4. 不修改個案資料、不遞增 revision；重跑冪等。
5. `--verify` 檢查表/成員/鏈完整性。

兼容：未遷移庫啟動時偵測缺表 → 僅記錄警告並回退到「全局角色、無鏈」模式？為避免半遷移風險，**啟動時若 OIDC 已配置但遷移未完成則拒絕啟動**；本機演示模式可自動建表並建立成員（`ensure_defaults` 後）。

## 8. API 變更摘要

- 新增：`/auth/oidc/login`、`/auth/oidc/callback`、`/auth/logout`、`/login`、`/api/plans`、`/api/plans/{id}/members`（GET/POST/DELETE）、`/api/audit/verify`、`/api/audit/export`、`/api/audit/seal`。
- 修改：`/api/auth/me` 返回 `plan_roles` 與 `auth_kind`；`/api/programs`、`/api/cases` 按計劃過濾；所有個案寫入按計劃角色檢查；`/api/notifications*` 按計劃角色。
- 保留：Basic/Bearer 認證路徑（admin 應急/既有 API 客戶端）；舊本地登入僅非遠端模式可用。

## 9. 前端

- `/login` 靜態頁：機構登入按鈕（`/auth/oidc/login`）、錯誤訊息；未配置 OIDC 時顯示本地帳號提示。
- 已登入：頂欄顯示姓名/角色/計劃數與「登出」；`loadMe` 失敗且 OIDC 啟用時導向 `/login`。
- 403：顯示「無此計劃權限」而非通用錯誤；列表/計劃下拉只顯示可訪問計劃。
- 管理員：計劃成員管理面板（列出/授予/撤銷）；審計頁面（verify/seal/export）可選，至少提供 API。

## 10. 錯誤處理與安全

- IdP 不可達/超時：503 + 可讀訊息；不記錄 token/secret。
- 驗簽失敗/重放/過期：401 + `login_denied` 審計；state/nonce 一次性。
- Cookie 缺失/過期：401 JSON（API）或 302 /login（瀏覽器 `Accept: text/html`）。
- CSRF 缺失/不匹配：403 + 審計 `csrf_denied`。
- 審計寫入失敗：整個業務事務回滾，回 503。
- 日誌：認證與授權事件不含 token、Cookie、口令、正文。

## 11. 測試與驗收

- 單元：JWT 驗簽（RS256/ES256/HS256、`iss/aud/exp/nbf/nonce`、`kid` 輪換、壞簽名）、JWKS 解析、會話過期/撤銷、CSRF 常數比較、哈希鏈（順序、篡改檢測、seal、併發追加單寫）、計劃有效角色、列表過濾。
- 假 IdP：進程內 HTTP 服務提供 discovery/JWKS/authorize/token；測試走完整 302 流程（TestClient 跟隨/不跟隨重定向）。
- API：未登入 401、未預配 403、跨計劃 403、每個寫入端點的計劃角色矩陣、admin/audit 邊界、成員管理審計、verify 檢測篡改、export 格式。
- 瀏覽器 E2E：`/login` 按鈕、OIDC 假 IdP 登入、Cookie 會話、登出、跨計劃個案不可見、CSRF 負例（用 API）、既有通知派發流程不回歸。
- 遷移：舊庫副本 dry-run/apply/verify、成員映射、冪等、備份。
- 驗收：遷移後既有 341 項測試仍綠（1 個 Windows 權限位已知失敗）；新增測試全綠；E2E 1 passed；語言/JS 檢查通過。

## 12. 風險與限制

- 自製 JWT 驗簽（無 PyJWT）需嚴格測試；算法白名單與 `kid` 缺失時的行為必須明確。
- OIDC 依賴外部 IdP；本階段用假 IdP 驗證協議，不證明特定機構（Entra/Keycloak）配置。
- 審計鏈同庫存儲：能自證未被改寫，但不能阻止有資料庫寫權限者重寫整條鏈；外部 WORM/SIEM 屬下一階段。
- 計劃成員遷移預設「全員加入所有既有計劃」以保持行為；機構需在啟用後收窄。
- Cookie 會話要求 HTTPS；本機 HTTP 僅 `Secure` 關閉，生產必須 TLS。
- SQLite 單寫者限制不變；多實例部署仍需單一 worker/寫入協調。
- 審計不回填歷史：上線前事件只保留在個案投影中。
