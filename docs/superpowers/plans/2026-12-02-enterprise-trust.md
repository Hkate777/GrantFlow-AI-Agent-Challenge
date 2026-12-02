# 企業級信任與治理 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 為 GrantFlow 加上 OIDC 單一登入與 Cookie 會話、計劃成員與每計劃角色、獨立哈希鏈審計與校驗，使系統可通過機構安全審查。

**Architecture:** 四個獨立模組（`oidc.py` 協議/驗簽、`session.py` 會話/CSRF、`access.py` 授權決策、`audit.py` 哈希鏈），由 `app.py` 與 `workspace.py` 組合；賬號與計劃成員存於 `auth.sqlite3`，審計鏈與個案同庫；一次遷移腳本把現有賬號映射到既有計劃。

**Tech Stack:** Python 3.11+（本機 3.14 跑測試）、FastAPI/SQLite、`cryptography`（已安裝）與標準庫實作 JWT/JWKS、pytest + TestClient、Playwright E2E。

**Spec:** `docs/superpowers/specs/2026-12-02-enterprise-trust-design.md`

## Global Constraints

- 不新增第三方依賴；JWT/JWKS 用 `cryptography` + 標準庫。
- 使用者可見文字繁體中文、無 emoji；commit 用繁體中文補英文前綴。
- 測試用 `tmp_path`；不得觸網（假 IdP／替身）；不得改動真實 DB。
- OIDC 算法白名單 RS256/ES256（HS256 僅測試）；驗 `iss/aud/exp/nbf/nonce`，時鐘偏差 60s。
- Cookie：`HttpOnly; SameSite=Lax; Path=/`；HTTPS/遠端加 `Secure`；變更請求需 CSRF 雙提交；OIDC 回調豁免。
- 審計只追加：同一寫入事務內追加，鏈 `hash = sha256(規範化欄位 + prev_hash)`；業務寫入與審計同成敗。
- 計劃授權：admin 全權、全球 audit 只讀、其餘按 `plan_members`；評審另需個案指派。
- 本地 admin Basic 僅 loopback；遠端需 `GRANTFLOW_ALLOW_LOCAL_ADMIN=1`。
- 遷移 dry-run 預設、單一交易、自動備份、冪等；不遞增個案 revision。
- 現有基線：`python -m pytest tests -q` → 341 passed + 9 skipped + 1 個 Windows vault 權限位已知失敗；E2E 1 passed。
- 只做本地 commit，不 push（未獲授權）。

---

## File Structure

| 檔案 | 責任 |
|---|---|
| `src/kkg/audit.py`（新） | 審計 schema、追加、哈希鏈、seal、verify、export |
| `src/kkg/access.py`（新） | 計劃成員 CRUD、有效角色、列表過濾、授權檢查 |
| `src/kkg/oidc.py`（新） | discovery/JWKS、JWT 驗簽、授權碼換 token、state/nonce/PKCE |
| `src/kkg/session.py`（新） | Web 會話、Cookie、CSRF |
| `src/kkg/auth.py`（改） | accounts 新欄位、web_sessions 接線、OIDC 綁定、停用撤銷 |
| `src/kkg/workspace.py`（改） | 計劃過濾、審計雙寫、按計劃角色委派 |
| `app.py`（改） | OIDC/會話端點、認證 guards、計劃/成員/審計端點、登入頁 |
| `scripts/migrate_enterprise.py`（新） | 建表、成員回填、創世審計、verify |
| `web/app.js`、`web/index.html`（改） | 登入/登出、角色與計劃顯示、403 提示 |
| `tests/test_audit_chain.py`、`test_access.py`、`test_oidc.py`、`test_session.py`、`test_enterprise_api.py`、`test_migration.py` | 各層回歸 |
| `tests/test_browser_e2e.py`（改） | 假 IdP 登入、Cookie、登出、跨計劃 |
| `TEAM_HANDOFF.md`、`docs/*` | 同步 |

---

### Task 1: 審計哈希鏈

**Files:**
- Create: `src/kkg/audit.py`
- Test: `tests/test_audit_chain.py`

**Interfaces:**
- `ensure_schema(connection) -> None`
- `append(connection, *, actor_id, actor_name, action, subject="", detail="", request_id="", at=None) -> dict`
- `verify(connection) -> dict`（`{ok,count,last_seq,first_bad,seals_checked}`）
- `seal(connection, *, at=None) -> dict`
- `export_rows(connection, *, after_seq=0, limit=None) -> list[dict]`
- `last_hash(connection) -> tuple[int, str]`

- [ ] **Step 1: 寫失敗測試**（設計要點：創世 prev=64×"0"；篡改任一欄位 verify ok=False 並指出 first_bad；seal 後篡改 seal 前資料可檢測；export 行數/JSONL；同日多事件 seq 嚴格遞增；事務回滾不留下半條鏈）
- [ ] **Step 2: 跑測試確認失敗**
- [ ] **Step 3: 實作 `audit.py`**（`CREATE TABLE IF NOT EXISTS audit_events/audit_seals`；`_hash(row)` 用 `json.dumps(sort_keys=True,separators=(",",":"))` 規範化；append 在同一 connection 內 `SELECT seq,hash ORDER BY seq DESC LIMIT 1`；`verify` 逐行重算並比較 seals；export 按 seq）
- [ ] **Step 4: 跑測試轉綠**
- [ ] **Step 5: 提交** `feat: 審計哈希鏈與校驗`

### Task 2: 計劃成員與授權

**Files:**
- Create: `src/kkg/access.py`、`scripts/migrate_enterprise.py`
- Modify: `src/kkg/auth.py`（accounts 加 `email`/`oidc_subject`；`plan_members` 表與 CRUD；停用撤銷）
- Test: `tests/test_access.py`

**Interfaces:**
- `AuthStore.ensure_plan_members(program_ids: list[str]) -> int`（冪等回填：非 admin/audit 的現有賬號按全局角色加入所有計劃）
- `AuthStore.list_plan_members(plan_id) -> list[dict]`
- `AuthStore.grant_plan_member(plan_id, account_id, role, granted_by) -> dict`
- `AuthStore.revoke_plan_member(plan_id, account_id) -> bool`
- `AccessControl(AuthStore, programs: dict[str, Program])`：`role_for(identity, program_id) -> str | None`、`can(identity, program_id, *roles) -> bool`、`require(identity, program_id, *roles) -> str`（raise `Forbidden`）、`visible_plans(identity) -> list[str]`
- 有效角色：admin→`admin`；全局 audit→`audit`（只讀）；否則成員角色。

- [ ] **Step 1: 寫失敗測試**（跨計劃矩陣、admin/audit、成員 CRUD 與唯一鍵、停用撤銷、遷移映射、冪等）
- [ ] **Step 2: 跑測試確認失敗**
- [ ] **Step 3: 實作 auth 擴充 + access + migration 核心函數**（遷移 CLI 在 Task 7 補齊；本任務先做可測的 `migrate_members(store, program_ids, dry_run)`）
- [ ] **Step 4: 跑測試轉綠**
- [ ] **Step 5: 提交** `feat: 計劃成員與每計劃授權`

### Task 3: OIDC 協議與 JWT 驗簽

**Files:**
- Create: `src/kkg/oidc.py`
- Test: `tests/test_oidc.py`

**Interfaces:**
- `OIDCConfig(issuer, client_id, client_secret="", redirect_uri, scopes="openid profile email", allow_hs256=False)`
- `OIDCClient(config, http=None, clock=None)`：`discover() -> dict`、`jwks(force=False) -> dict`、`authorization_url(state, nonce, code_verifier) -> str`、`exchange(code, code_verifier, nonce, state) -> dict`、`verify_id_token(token, nonce) -> dict`
- `verify_jwt(token, jwks, *, issuer, audience, nonce, now=None, leeway=60, allow_hs256=False) -> dict`（純函數，便於測試）
- `pkce_pair() -> tuple[str, str]`、`new_state() -> str`

- [ ] **Step 1: 寫失敗測試**（以 `cryptography` 生成 RSA/EC/HS 密鑰簽 JWT；覆蓋正確簽名、錯誤簽名、alg=none/不在白名單、iss/aud/exp/nbf/nonce、kid 輪換、JWKS 快取、discovery/token 用 `httpx.MockTransport`）
- [ ] **Step 2: 跑測試確認失敗**
- [ ] **Step 3: 實作 `oidc.py`**（base64url、`cryptography.hazmat.primitives.asymmetric.rsa/ec` 驗簽、HS256 `hmac.compare_digest`、JWKS 解析、httpx client 可注入）
- [ ] **Step 4: 跑測試轉綠**
- [ ] **Step 5: 提交** `feat: OIDC 授權碼流程與 JWT/JWKS 驗簽`

### Task 4: Web 會話、Cookie 與 CSRF

**Files:**
- Create: `src/kkg/session.py`
- Modify: `src/kkg/auth.py`（`web_sessions` 表、`identity_from_session`、`revoke_sessions`）、`app.py`（guard）
- Test: `tests/test_session.py`

**Interfaces:**
- `WebSessionStore(path)`：`create(account_id, *, csrf_secret) -> tuple[token, csrf]`、`resolve(token) -> dict | None`、`touch(token)`、`revoke(token)`、`revoke_account(account_id)`、`purge_expired()`
- Cookie 名稱/屬性由 app 設定；`session.py` 只產生 token 與查詢
- `identity_from_session(raw_token, auth_store) -> Identity`（檢查賬號存在/停用）
- CSRF：`compare(value, secret) -> bool`（`hmac.compare_digest`）

- [ ] **Step 1: 寫失敗測試**（過期/撤銷/停用、token 只存 hash、CSRF 比較、Cookie 屬性由 app 測試覆蓋）
- [ ] **Step 2: 跑測試確認失敗**
- [ ] **Step 3: 實作 `session.py` + auth 方法**
- [ ] **Step 4: 跑測試轉綠**
- [ ] **Step 5: 提交** `feat: Web 會話與 CSRF`

### Task 5: OIDC/會話 API 與認證 guard

**Files:**
- Modify: `app.py`（`/login`、`/auth/oidc/login`、`/auth/oidc/callback`、`/auth/logout`、guard 優先序、Set-Cookie/CSRF、錯誤處理）
- Test: `tests/test_enterprise_api.py`（假 IdP）

**Interfaces:**
- `create_app(..., oidc: OIDCConfig | None = None)`；OIDC 由環境變數建立（缺少 issuer/client_id/redirect_uri 即視為未配置）
- `GET /api/auth/me` 回 `{account_id, display_name, role, plan_roles, auth_kind}`
- 假 IdP 測試夾具：進程內 HTTP 服務或 `httpx.MockTransport`；完整 302 → callback → Cookie → `/api/auth/me`；state/nonce 重放、未預配拒絕、停用即時 401/403、CSRF 負例、登出

- [ ] **Step 1: 寫失敗測試**
- [ ] **Step 2: 跑測試確認失敗**
- [ ] **Step 3: 實作認證整合**
- [ ] **Step 4: 跑測試轉綠**
- [ ] **Step 5: 提交** `feat: OIDC 登入、Cookie 會話與 CSRF 防護`

### Task 6: 計劃過濾、按計劃授權與審計雙寫

**Files:**
- Modify: `app.py`、`src/kkg/workspace.py`
- Test: `tests/test_enterprise_api.py`（追加）

**Interfaces:**
- `workspace` 增加 `visible_plans(identity)`、`list(..., plan_ids)`、`get` 前檢查；`_event` 改為 `_event(case, action, actor, detail, *, request_id="")` 同時寫個案與 `audit.append`
- app：`/api/programs`、`/api/cases` 按計劃；每個寫入端點呼叫 `access.require`；`/api/plans/{id}/members`、`/api/audit/{verify,export,seal}`
- 403 統一 `Forbidden` + 審計 `access_denied`

- [ ] **Step 1: 寫失敗測試**（跨計劃讀寫、主管/財務/評審矩陣、admin/audit、成員管理、審計 verify/export、雙寫回滾）
- [ ] **Step 2: 跑測試確認失敗**
- [ ] **Step 3: 實作**
- [ ] **Step 4: 跑測試轉綠**
- [ ] **Step 5: 提交** `feat: 計劃授權、成員管理與審計雙寫`

### Task 7: 前端、遷移 CLI、E2E 與文件

**Files:**
- Modify: `web/app.js`、`web/index.html`、`TEAM_HANDOFF.md`、`docs/architecture.md`、`docs/deployment.md`
- Create: `scripts/migrate_enterprise.py`（CLI 包裝 Task 2 的函數）、`tests/test_migration.py` 追加
- Test: `tests/test_browser_e2e.py`

- [ ] **Step 1: 前端**：`/login` 提示、`loadMe` 401→`/login`、頂欄姓名/角色/登出、403 文案、計劃下拉過濾
- [ ] **Step 2: 遷移 CLI**：`--db --auth-db --configs --apply/--verify/--backup/--report`，dry-run 預設，單交易，備份，冪等
- [ ] **Step 3: E2E**：假 IdP 登入 → Cookie → 跨計劃不可見 → 登出；既有通知流程不回歸
- [ ] **Step 4: 文件**：環境變數（OIDC/Session/CSRF/本地 admin）、部署清單、風險
- [ ] **Step 5: 全套驗收**：`pytest tests -q`（基線 + 新增）、`GRANTFLOW_E2E=1`、`node --check`、語言檢查；提交

---

## Self-Review

- Spec §4→Task 3/4/5；§5→Task 2/6；§6→Task 1/6；§7→Task 2/7；§8→Task 5/6；§9→Task 7；§10→各任務；§11→各測試。
- 無佔位符；介面名稱前後一致（`AccessControl.require`、`OIDCClient.verify_id_token`、`WebSessionStore.create`、`audit.append`）。
- 風險：自製 JWT 驗簽是本計劃最高風險，Task 3 必須以生成密鑰的負例測試覆蓋；若驗簽測試無法穩定，降級為「僅支援 HS256 + 反向代理」需重新設計（不在本計劃）。
