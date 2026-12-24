# GrantFlow 企業級信任與治理 · 交接文件

- 版本：2026-12-04
- 分支：`main`（本地，**未推送、未經 CI**）
- 對象：接手工程師、機構 IT／安全審查、產品負責人
- 前置文件：設計規格 `docs/superpowers/specs/2026-12-02-enterprise-trust-design.md`、實作計劃 `docs/superpowers/plans/2026-12-02-enterprise-trust.md`
- 既有總覽：`TEAM_HANDOFF.md`

> 一句話：本階段把 GrantFlow 從「本地賬號 + 全局角色 + 個案 JSON 審計」推進到「OIDC 單一登入 + Cookie 會話 + 計劃級授權 + 可自證哈希鏈審計」，並提供一次性遷移工具；**尚未接真實 IdP、未做瀏覽器 OIDC E2E、未推送**。

---

## 1. 交付範圍

| 能力 | 狀態 | 主要位置 |
|---|---|---|
| OIDC 授權碼 + PKCE、JWKS 驗簽（RS256／ES256，HS256 僅測試） | 代碼完成，假 IdP 測試通過 | `src/kkg/oidc.py` |
| 服務端 Cookie 會話、HttpOnly／SameSite／Secure、CSRF 雙提交 | 代碼完成 | `src/kkg/session.py`、`app.py` |
| 計劃成員與每計劃角色（operator／reviewer／approver／finance） | 代碼完成，全部個案／通知／台帳路由已接 | `src/kkg/access.py`、`src/kkg/auth.py`、`app.py` |
| 全局 admin 全權、全局 audit 跨計劃只讀、reviewer 另需個案指派 | 代碼完成 | `src/kkg/access.py` |
| 只追加審計表 + 哈希鏈 + seal + 校驗／導出 | 代碼完成 | `src/kkg/audit.py`、`/api/audit/*` |
| 審計雙寫（業務與審計同一事務，失敗回滾） | 代碼完成 | `src/kkg/workspace.py`、`app.py` |
| 一次性遷移（建表、成員回填、創世審計、備份、verify） | 代碼完成，測試庫驗證 | `scripts/migrate_enterprise.py` |
| 前端登入入口、身份顯示、登出、403 文案、CSRF 標頭 | 代碼完成，Basic E2E 回歸通過 | `web/app.js`、`web/index.html` |
| 文件與運維 | 已完成本文件、`TEAM_HANDOFF.md`、`docs/architecture.md`、`docs/deployment.md` | 見各節 |

**未包含**：SAML、SCIM、MFA（交由 IdP）、多機構租戶、外部 WORM／SIEM 實時轉發、審計歷史回填、真實 IdP 驗證、瀏覽器 OIDC 端到端。

---

## 2. 請求與授權流程（接手先看）

```
瀏覽器
  ├─ GET /login ──► 機構登入按鈕 ──► GET /auth/oidc/login
  │                                    └─ 簽名 state cookie（state/nonce/PKCE，10 分鐘）
  ├─ GET /auth/oidc/callback ◄── IdP 302（code, state）
  │     ├─ 驗 state／nonce／簽名／iss／aud／exp
  │     ├─ find_by_oidc(sub, email) → 僅限管理員預配賬號
  │     ├─ 建立 web_sessions（只存 token SHA-256）＋ Set-Cookie
  │     └─ 審計 login_succeeded
  ├─ 後續請求：Cookie 會話 → Bearer → Basic（admin 應急）
  │     └─ Cookie 非安全方法須 X-CSRF-Token = grantflow_csrf
  └─ 每個計劃資源：AccessControl.role_for(identity, program)
        admin 全權；audit 只讀；其餘取 plan_members；reviewer 另需個案指派
```

審計寫入在業務寫入的同一 `BEGIN IMMEDIATE` 事務內；`audit.append` 失敗會拋 `AuditWriteFailed`，整個業務操作回滾並回 503。

---

## 3. 檔案與責任

| 檔案 | 責任 |
|---|---|
| `src/kkg/oidc.py` | discovery、JWKS 快取、JWT 驗簽、授權碼換 token、PKCE |
| `src/kkg/session.py` | Web 會話建立／解析／撤銷、CSRF 常數時間比較 |
| `src/kkg/auth.py` | 本地賬號、`plan_members`、`app_meta`、OIDC 綁定、停用撤銷 |
| `src/kkg/access.py` | 有效角色、`can`／`require`／`require_read`、可見計劃、成員回填 |
| `src/kkg/audit.py` | `audit_events`／`audit_seals`、哈希鏈、verify／seal／export |
| `src/kkg/workspace.py` | 計劃過濾、審計雙寫、個案生命週期 |
| `app.py` | OIDC／登入／登出端點、認證 guard、計劃／成員／審計端點、登入頁 |
| `web/app.js` | 登入引導、身份顯示、登出、CSRF 標頭、403 文案 |
| `scripts/migrate_enterprise.py` | 一次性遷移 CLI（dry-run 預設） |

---

## 4. API 與行為變更

### 新增

| 方法／路徑 | 權限 | 說明 |
|---|---|---|
| `GET /login` | 公開 | 登入頁（OIDC 按鈕或本地帳號說明） |
| `GET /auth/oidc/login` | 公開 | 302 到 IdP，設定簽名 state Cookie |
| `GET /auth/oidc/callback` | 公開（一次性 state） | 換 token、驗簽、建會話 |
| `POST /auth/logout` | 已登入 | 撤銷會話、清 Cookie、審計 |
| `GET /api/auth/me` | 已登入 | 回 `account_id`、`display_name`、`role`、`auth_kind`、`plan_roles` |
| `GET /api/plans` | 已登入 | 可見計劃清單 |
| `GET/POST/DELETE /api/plans/{id}/members` | admin | 成員查詢／授予／撤銷，寫審計 |
| `GET /api/audit/verify` | admin／audit | 重算全鏈並核對 seal |
| `GET /api/audit/export` | admin／audit | JSONL；`limit` 上限 10000 |
| `POST /api/audit/seal` | admin | 封存當前最後 seq／hash |

### 變更

- `/api/programs`、`/api/cases`、個案詳情／評審包／可追溯／報告／回執／台帳／通知：按計劃過濾與授權。
- 遠端模式：本地 `/api/auth/login` 預設 403（`GRANTFLOW_ALLOW_LOCAL_LOGIN=1` 才開）；admin Basic 只允許迴圈來源（非迴圈需 `GRANTFLOW_ALLOW_LOCAL_ADMIN=1`）。
- 任一 `GRANTFLOW_OIDC_*` 已設定但設定不完整／issuer 非 https（遠端）→ 啟動即失敗，避免悄悄退回口令登入。
- 批量 `PUT /api/cases/{id}/scores` 現在要求本案指派（admin 例外）。
- 已取消通知重新派發會重排並回 `created=true`（承接上一里程碑）。

### 保留

- Basic（admin 應急）與 Bearer（既有 API 客戶端）；本地賬號僅在非遠端或明確 `GRANTFLOW_ALLOW_LOCAL_LOGIN=1` 時可用。

---

## 5. 環境變數

| 變數 | 預設 | 說明 |
|---|---|---|
| `GRANTFLOW_OIDC_ISSUER` | 空 | IdP issuer；遠端必須 https |
| `GRANTFLOW_OIDC_CLIENT_ID` | 空 | OIDC client id |
| `GRANTFLOW_OIDC_CLIENT_SECRET` | 空 | 機密客戶端密鑰（只從環境／密鑰管理注入） |
| `GRANTFLOW_OIDC_REDIRECT_URI` | 空 | 必須與 IdP 註冊完全一致，結尾 `/auth/oidc/callback` |
| `GRANTFLOW_OIDC_SCOPES` | `openid profile email` | 需含 `openid` |
| `GRANTFLOW_OIDC_ALLOW_HS256` | 空 | 僅測試；生產關閉 |
| `GRANTFLOW_SESSION_SECRET` | 空（本機隨機） | state Cookie 簽名密鑰，≥32 字元；遠端／多 worker 必須設定 |
| `GRANTFLOW_SESSION_IDLE_HOURS` | 8 | 閒置期限（滑動） |
| `GRANTFLOW_SESSION_ABSOLUTE_HOURS` | 12 | 絕對期限（不延長） |
| `GRANTFLOW_ALLOW_LOCAL_LOGIN` | 空 | 遠端允許本地口令登入；只供舊部署過渡 |
| `GRANTFLOW_ALLOW_LOCAL_ADMIN` | 空 | 允許非迴圈 admin Basic；應急才開 |

完整部署變數見 `docs/deployment.md`。

---

## 6. 遷移與上線步驟

```powershell
# 0) 停止服務；備份由工具自動做，但建議先自行複製一份
# 1) dry-run（預設，不寫庫）
python scripts/migrate_enterprise.py --db output/grantflow.sqlite3

# 2) 遷移前 verify 應回 1（缺表／缺成員）
python scripts/migrate_enterprise.py --db output/grantflow.sqlite3 --verify

# 3) 套用（會備份個案庫與 auth 庫、建表、回填成員、寫創世審計）
python scripts/migrate_enterprise.py --db output/grantflow.sqlite3 --apply

# 4) 遷移後 verify 應回 0
python scripts/migrate_enterprise.py --db output/grantflow.sqlite3 --verify
```

- `--auth-db` 未給時沿用個案庫同目錄的 `auth.sqlite3`；`--configs` 預設 `configs`。
- 回填規則：現有非 admin／audit 賬號按全局角色加入**所有**既有計劃（保持升級前可見範圍）。上線後請用成員管理 API 收窄；回填只做一次（`app_meta.plan_members_seeded`），重啟不會復活已撤銷的成員。
- 跨兩個 SQLite 檔（成員庫與個案庫）沒有單一原子交易；工具先回填、再寫創世審計，失敗時可重跑（冪等），以 `--verify` 為準。
- 遷移前請確認 `configs/programs/*.yaml` 的計劃 ID 就是正式計劃；成員是計畫 ID 綁定的。

---

## 7. 驗證證據

| 項目 | 結果 | 備註 |
|---|---|---|
| `python3.11 -m pytest tests -q` | **收集 775**（現況）；來源：2026-12-21 改造四筆（bootstrap CI／等預算基線／圖傳播上下文／GENAI_USAGE）後新增 16 項（737 → 753），當日再修金額校驗與語義口徑新增 13 項（753 → 766），反向代理相容（X-GrantFlow-Token）新增 5 項（歷史 766 → 771），遠端模式登入同時簽發 Cookie 會話新增 4 項（歷史 771 → 775）；歷史實測：跨日時段裝 opencc 728 passed + 2 skipped，同日時段 726 + 4，缺 opencc 再減 2 | 2026-12-18 歷史實測（基準 `6306625`），跳過浮動來源：E2E 默認跳過、opencc 契約、港紐同日時區測試；跳過浮動來源見 TEAM_HANDOFF §1（E2E、opencc 契約、港紐同日時區測試）；OIDC 測試的 3.11 語法錯誤已修復並全數納入 |
| 審計鏈 | 43 passed | 篡改、seal、並發、黃金向量、UTC 時刻 |
| 計劃授權 | 53 passed | 跨計劃矩陣、角色白名單、重啟不復活 |
| OIDC | 81 passed | 假 IdP、RS/ES/HS、iss 尾斜線、azp、HTTPS、PKCE |
| 會話／CSRF | 30 passed | 過期、撤銷、停用、投影 |
| 企業 API | 50 passed | OIDC 登入、CSRF、成員、審計、雙寫回滾 |
| 遷移 CLI | 17 passed | dry-run、apply、冪等、verify、備份 |
| 瀏覽器 E2E（Basic 流程） | **1 passed** | 既有完整流程未回歸；**OIDC 瀏覽器流程尚未覆蓋** |
| `node --check web/app.js` | exit 0 | 前端 CSRF 統一標頭修補後重跑 |
| `.venv` 語言檢查 | exit 0 | 既有提示不阻塞 |

> 說明：上表總數為 2026-12-13 兩線合併並修復 OIDC 測試語法後的實測值；下表各分項為企業信任線提交時的各模組測試數，仍可單獨重跑。「前端 CSRF 標頭」修補只改 `web/app.js`，不影響 Python 測試。完整最終獨立審查因模型連線中斷**未完成**，本文件不宣稱已通過獨立終審。

---

## 8. 已知限制與風險

1. **真實 IdP 未驗證**：只用進程內假 IdP 驗證協議；Entra／Keycloak／ADFS 的實際 issuer、client 設定、claim 形態仍需在機構環境驗證。
2. **瀏覽器 OIDC E2E 缺**：目前 E2E 以 Basic 遺留流程驗證 UI；OIDC 由 API 測試覆蓋（state／nonce／PKCE／CSRF／停用）。
3. **SAML／SCIM／MFA／多機構**：未做；MFA 依賴 IdP。
4. **審計同庫**：哈希鏈能自證未被改寫，但不能阻止有資料庫寫權限者重寫整條鏈；外部 WORM／SIEM 是下一階段。
5. **審計不回填歷史**：鏈從啟用開始；上線前事件只保留在個案投影。
6. **多 worker**：OIDC state 另有序號登記，進程內保存；多 worker 會間歇失敗。SQLite 單寫者前提未變，部署仍應單 worker 或外部協調。
7. **跨庫非原子**：成員（auth 庫）與審計（個案庫）是兩個 SQLite；成員授予／撤銷先寫成員再寫審計，審計失敗回 503 但成員已變更，需以重試／verify 收斂。
8. **遷移為「全員加入所有既有計劃」**：保持升級前行為，不是最終權限設計；上線後必須收窄。
9. **已移除配置的計劃**：以持久成員或 admin 放行歷史讀取；非成員即使知道 ID 也看不到。
10. **批量評分**：已加指派閘；但既有示範流程若需管理員代操作，請用 admin。
11. **遠端模式與代理**：admin Basic 的迴圈判斷使用有效客戶端 IP（`trust_proxy`）；反向代理部署需正確設定 `GRANTFLOW_TRUST_PROXY`，否則可能把代理位址當成來源。
12. **Cookie 會話需 HTTPS**：本機 HTTP 關閉 `Secure`；生產必須 TLS，且 `GRANTFLOW_SESSION_SECRET` 由密鑰管理注入。
13. **未推送／未經 CI**：本地 `main` 領先 `origin/main` 55 個提交；目前沒有遠端 CI 結果。
14. **最終獨立審查未完成**：兩次終審 subagent 均因模型連線中斷；已完成逐任務審查與修復，但不要對外宣稱「已終審」。

---

## 9. 交接清單

- [ ] 確認 `configs/programs/*.yaml` 的計劃 ID 與機構正式計劃一致。
- [ ] 在 IdP 註冊回調 URI：`https://<host>/auth/oidc/callback`。
- [ ] 以密鑰管理注入 `GRANTFLOW_OIDC_CLIENT_SECRET`、`GRANTFLOW_SESSION_SECRET`（≥32 字元）。
- [ ] 對生產庫副本執行 dry-run → `--apply` → `--verify`，保存備份。
- [ ] 以 admin 建立/確認本地應急賬號；確認 `GRANTFLOW_ALLOW_LOCAL_LOGIN`／`_ADMIN` 未長期開啟。
- [ ] 用一名預配用戶完成真實 IdP 登入、登出、停用即時失效的驗收。
- [ ] 用兩個計劃驗證跨計劃不可見（列表、詳情、評分、簽發、台帳、通知）。
- [ ] 執行 `GET /api/audit/verify`，保存 `ok=true` 與 `last_seq`；演練一次 `seal` 與 export。
- [ ] 安排備份恢復演練與審計外部保存（下一階段）。
- [ ] 決定是否推送／開 PR；推送前先 `git fetch` 核對遠端。

---

## 10. 關鍵裁定記錄

1. JWT 驗簽以標準庫 + `cryptography` 實作；`cryptography` 明確列入 `requirements.txt`（乾淨安裝必需），不引入其他依賴。
2. 審計鏈與個案同庫、同一事務：優先保證「有業務必有審計」與原子回滾；外部隔離留待 WORM／SIEM。
3. 審計只從啟用後開始，不回填歷史，避免舊事件缺 actor／順序造成鏈噪音。
4. 成員回填只做一次（`plan_members_seeded`），避免重啟復活已撤銷權限；新計劃需以成員 API 或遷移 CLI 補。
5. 遠端本地口令登入預設關閉，admin Basic 僅迴圈；兩者都需顯式 flag，屬應急通道。
6. 部分收件人被拒 → `permanent`（前一個通知里程碑裁定，沿用）。
7. 已取消通知重新派發 → 重排並回 `created=true`（沿用）。
8. 預覽即實際寄出文字、冪等鍵綁確認前草稿、`body_hash` 綁閘門後正文（沿用）。

---

## 11. 快速命令

```powershell
# 開發／示範（本機，非遠端）
python app.py --port 8000

# 全套測試
python -m pytest tests -q

# 瀏覽器 E2E（需 Playwright Chromium）
$env:GRANTFLOW_E2E="1"; python -m pytest tests/test_browser_e2e.py -q; Remove-Item Env:GRANTFLOW_E2E

# 遷移
python scripts/migrate_enterprise.py --db output/grantflow.sqlite3 --verify
python scripts/migrate_enterprise.py --db output/grantflow.sqlite3 --apply

# 審計校驗（以 admin/audit 憑據）
curl -u admin:<password> http://127.0.0.1:8000/api/audit/verify
```
