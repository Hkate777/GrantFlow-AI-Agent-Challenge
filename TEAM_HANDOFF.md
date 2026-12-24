# GrantFlow · 團隊交接說明

> 企業信任交接文件：[docs/enterprise-trust-handoff.md](docs/enterprise-trust-handoff.md)
>
> 更新日期：2026-12-04 ｜ **主線 `main`**（整合、安全、字形、角色矩陣、可追溯模組、Web 可追溯分頁與語義注入偵測、評審指派、收件回執、通知派發、真盲評強化（`blind.py`）、個案級授權，以及**企業級信任（OIDC／會話／計劃授權／審計鏈／遷移 CLI）**都已併入 `main`）
>
> **最新進度（2026-12-17，登入路徑加固四項＋衛生收尾，基線 `afff72b`）**：不改功能契約、`GRANTFLOW_LOGIN_VERIFY` 三檔預設不變。①性能：`audit_events` 增 `idx_audit_action_subject(action, subject)`（`_last_success_region` 每次登入免全表掃描）、`login_challenges` 增 `login_challenges_expires(expires_at)`（prune 走索引），均隨 `ensure_schema` 冪等建立，`tests/test_audit_indexes.py` 以 `EXPLAIN QUERY PLAN` 證明。②OIDC 挑戰 token 改走 URL fragment：回調導向 `/login#challenge=<token>`（fragment 不進伺服器存取日誌），前端改讀 `location.hash` 並即時清地址欄；專項測試斷言 token 永不出現在任何響應 query。③每賬號活躍挑戰上限 3 個（`MAX_ACTIVE_PER_ACCOUNT`）：達限時本地與 OIDC 兩路均回 `401` 統一文案（與驗證碼失敗同語義）、不再寄新郵件（防郵件轟炸），記 `challenge_limit_hit` 審計；消費／過期即釋放名額。④非辦公時段按賬號時區：新增 `GRANTFLOW_LOGIN_TIMEZONE`（預設空＝伺服器本地時區，行為不變；無效時區自動降級）。衛生收尾：`via=otp` 的 `login_succeeded` 補上與本地路徑一致的風險分摘要（`login_challenges` 冪等補 `risk_note` 列）；`fail_count`／`account_of` 與挑戰 store 各讀寫一律 `contextlib.closing` 顯式關連線。新增 `tests/test_login_hardening.py` 等；全量收集 **730 項**（**歷史口徑**；跨日時段 728 passed + 2 skipped），零失敗；單一測試口徑見 §1。2026-12-21 改造四筆（bootstrap CI／等預算基線／圖傳播上下文／GENAI_USAGE）後收集 **753 項**（+16）；當日再修金額校驗（P2/P3）與語義／中位數口徑（P4）新增 13 項，現況收集 **775 項**，零失敗（當次實測 771 passed + 4 skipped；反向代理相容 X-GrantFlow-Token 新增 5 項，歷史 766 → 771；遠端模式登入同時簽發 Cookie 會話新增 4 項，歷史 771 → 775）。提交拆兩個 commit 便於回滾：性能索引一個、token 傳遞＋賬號上限＋時區一個。
> **上一輪進度（2026-12-15，異地登入 OTP ＋ Excel 公式注入，遠端 `afff72b`）**：新增 `src/kkg/login_guard.py`（IP 哈希／網段脫敏／地點粗判／異地判定／風險評分／郵件 OTP 挑戰 store）。P0 登入 IP 留痕：兩套會話表（`sessions`、`web_sessions`）冪等補 `created_ip_hash`／`created_region`，本地口令與 OIDC 成功、拒絕事件皆記 ip_hash＋region，異地寫 `login_new_location` 審計，明文 IP 不落庫、回環豁免。P1 二次驗證：`GRANTFLOW_LOGIN_VERIFY`（`off`／`new_location`／`always`，預設 off）控制；`/api/auth/login` 經 `decide()` 判定後回 `202`＋challenge token 並寄 OTP，新增 `/api/auth/login/verify` 與 `/api/auth/login/resend`（30 秒冷卻、5 次鎖定），OIDC 回調同樣過閘門（`email_verified` 不替代地點挑戰）；前端 `web/app.js` 新增 OTP 對話框，challenge token 只存內存。寄信失敗／無電郵 fail-closed 回 503，絕不降級放行。P2 風險分寫審計詳情；GeoIP 為可選依賴、缺庫粗判。獨立修復：`src/kkg/export.py` 阻擋 Excel 公式注入。該輪共 40 項新測試，全量零失敗；已推送遠端。
> **現況如實（推送與 CI）**：2026-12-04 兩線合併（隊友線 8 個提交＋企業信任線 56 個提交）後已推送；2026-12-05 起 `main` 為 `a32d6d1`（前端質感精修與系統管理頁）。2026-12-08 核對：本地與 `origin/main` 一致、工作樹乾淨。推送前請先 `git fetch origin` 確認遠端；確切 HEAD 以 `git rev-parse HEAD` 為準，不在本文件寫死 SHA 以免自我過期；遠端 CI 結果以 GitHub 為準。
> 倉庫：https://github.com/Hkate777/GrantFlow-AI-Agent-Challenge （舊名 KK_Garden，GitHub 自動重定向）
> 本地檢出：`C:\Users\25345\Documents\New project\KK_Garden`
> 本文件供共同開發的隊友查閱：專案現況、歷史線說明、如何接手、協作規範、風險與待辦。
> 相關文檔：[前次交接](<C:/Users/25345/Documents/New project/GrantFlow_交接文档.md>) · [全面審評與改進清單](<C:/Users/25345/Documents/New project/GrantFlow_全面审评与改进清单.md>) · [參賽手冊](<C:/Users/25345/Desktop/个人资料/《「智賦香江」AI智能體應用大賽 參賽手冊》.pdf>)

> 最新進度（2026-11-21）：`main` 已由上而下串接：字形標準化引擎、安全護欄與加密密鑰環、權限角色矩陣 P0-07（隊友提交）、追蹤去 emoji 與日韓字形糾正、地區時區支援（當地今天判定）。提交歷史已重寫以 corrected 作者身份（`KK_ZHONG <hellokate757@gmail.com>`），並已加入五項可追溯與質量閉環模組、把它們接入 Web 工作台「可追溯」分頁與語義注入偵測。版本號維持 v1.1.0（v1.2.0 已移除，安全/角色/時區改動不單獨發版，依約不急於升版）。
>
> **最新進度（2026-12-13）**：主線 `013301d` 合併「企業信任線」與「評審獨立／個案授權線」，並修復本輪審評發現的問題：收件回執端點補回個案可見性閘門（此前漏傳 `viewer`/`grants`，空白單下非管理員仍可讀到申請人 PII）；OIDC 測試的 Python 3.11 語法錯誤修復，81 項恢復收集；通知體系的讀寫端點補上個案級白名單閘門（此前只做計劃級授權，空白單下經辦仍可讀通知草稿的申請人電郵與派發通知）；文檔測試計數統一為收集 670 項（**2026-12-13 歷史口徑**；現況為 775，見 §1）。現況以 §1 表格為準：企業信任線已落地 OIDC Authorization Code＋PKCE、JWKS `kid` 輪換、服務端會話（SHA-256 入庫＋雙過期）、CSRF 雙提交、計劃級成員授權與只追加審計哈希鏈；個案級授權的讀寫閘門覆蓋全部讀寫端點與通知端點。**第二輪審評（2026-12-14，基準 `416aede`）**：批次通知端點的「不存在 vs 不可見」統一整批 404（防枚舉側信道，單案通知端點同時把個案閘提到角色閘之前）；`_require_case_visible` 回傳詳情供執行階段復用，批次每案少兩次 payload 解析；個案清單與通知佇列的全表過濾路徑加文檔化性能預算（規模上限與 SQL 下推條件見 `CaseStore.list`／`Workspace.notices` docstring 與 `docs/deployment.md`）；批次端點 TOCTOU 窗口按已知限制文檔化。**UI 審查修復（2026-12-14）**：`web/app.js` 的 `api()` 在 `try` 內重新宣告 `headers`，內層遮蔽令 Bearer 會話的所有 GET（`/api/auth/me`、個案清單等）丟失 `Authorization` —— 瀏覽器登入後整個工作台一直顯示「請先登入」；已合併為單一請求頭物件（Bearer＋CSRF 同源）。另有三項界面人因修整：簽發要求面板在「評分已達標但指派不足」時文案與徽章互相矛盾，改為明確指向「評審指派與利益申報」補指派，徽章直接寫出欠多少；「規則通過」徽章色調 `ok`→`success`（與通知色調統一）；手機版指標卡改 2×2 佈局。以上經 Playwright 端到端驗證（UI 登入對話框 → 列表／個案／管理頁全綠），`Windows 一鍵啟動包` 內 `web/` 兩檔已同步。以下 11-22 條目保留作歷史軌跡。
>
> **進度（2026-11-22，P1-04 評審獨立性工作流）**：個案級**評審指派**（經辦）→ **利益衝突申報**（有衝突即迴避並移除其評分，審計留痕）→ **身份綁定的獨立評分**（`POST /scores` 服務端強制評委名=登入賬號、按 `reviewer_id` upsert）→ **盲評投影**（評審簽發前只見自己的評分與狀態，簽發後解除）→ 新狀態 **`pending_assignment`（待指派評審）**；批量評分 PUT 保留為本機演示/管理員更正通道（遠端模式本就強制綁定）。新增演示賬號 `reviewer2_demo`（評審乙，僅本機演示模式，舊安裝冪等補建）。前端按角色顯隱（我的評審任務/指派面板/申報表單），服務端始終為硬閘。移植說明：本輪在隊友重寫後的 `main` 之上落實，沿用其 `reviewer_id` 命名與遠端/演示雙模式設計。**其後隊友線強化為真盲評（`kkg/blind.py`）**：評審所見的申請人身份（機構/電郵/團隊/檔名）一律代號化（`Applicant X`），衝突判定由服務端規則自動比對，不依賴申報自覺。

---

## 1. 專案與現況

GrantFlow 對應「智賦香江」場景 ⑯「申請評審與項目管理流程自動化」：收件（網頁/`.eml`）→ 證據級抽取與跨源核對 → 規則校驗 → 評審彙總 → 人工簽發 → 資助後台帳；全程審計。

目前狀態（以本節為準）：

| 項目 | 現況 |
|---|---|
| 測試 | **收集 775 項（`python3.11 -m pytest tests --collect-only -q`，全倉單一口徑）**；通過／跳過數隨環境浮動，浮動來源有三：E2E 默認跳過（設 `GRANTFLOW_E2E=1` 才跑）；缺 opencc 時 2 項契約測試跳過；**香港與紐約同處一個日曆日時 2 項時區跨日測試自動跳過**（`tests/test_timezone.py` 的日期判定在跨日時段才有意義）。2026-12-21 審評修復後新增 7 項（利益衝突、resend 併發／總量、fail-open、缺材料否決、越界評分、日誌脱敏）；2026-12-21 改造四筆（bootstrap CI／等預算基線／圖傳播上下文／GENAI_USAGE）後新增 16 項（737 → 753）；當日再修金額校驗（P2/P3）與語義／中位數口徑（P4）新增 13 項（歷史 753 → 766）；反向代理相容（X-GrantFlow-Token）新增 5 項（歷史 766 → 771）；遠端模式登入同時簽發 Cookie 會話新增 4 項（歷史 771 → 775），全量零失敗（當次實測 771 passed + 4 skipped）；2026-12-18 歷史實測（基準 `6306625`，收集 730）：跨日時段裝 opencc 為 **728 passed + 2 skipped**，同日時段為 **726 passed + 4 skipped**；缺 opencc 再各減 2 項。OIDC 測試的 Python 3.11 語法錯誤已修復，81 項全數納入；vault 檔案權限位在 POSIX 環境通過。含兩線全部回歸：`test_assignments`／`test_case_scope`／`test_write_scope_bypass`／`test_bulk_score_bypass`／`test_blind_review`／`test_blind_api_leaks`／`test_page_consistency`／`test_migration`／`test_receipt`／`test_notice*`／`test_oidc`／`test_session`／`test_access`／`test_audit_chain`／`test_enterprise_api` |
| 語言檢查 | 通過（OpenCC `s2hk` 警告模式；`data/demo` 舊簡體輸入已豁免；新增檔案只觸發「查閱→查閲」同類誤判） |
| Web 冒煙 | `/`、`app.js`、`styles.css`、`/api/program`、`/api/regions`、`/api/cases` 全 200 |
| 兩線整合 | 已完成：Web 工作台線 + 多地區/隱私/導出線合併（見 §2） |
| 乾淨安裝 | 隔離 venv 只裝 `requirements.txt` → 全綠（依賴已鎖定相容區間並補 `httpx`/`httpx2`/`python-multipart`，CI 綠燈） |
| 身份與角色 | **P0-06/07/03（代碼側）已落地**：所有 /api 需 HTTP Basic；角色矩陣 operator/reviewer/approver/finance/admin（**經辦另含評審指派**）；Basic 短時快取降低 scrypt 成本、停用即清空；遠端模式不建立/自動停用弱口令演示賬號；評分身份綁定登入帳號（`reviewer_id`），衝突以結構化 ID 比對；`decline_allowed` 已修復「缺材料不能否決」；前端移除寫死 demo 提示。**個案級授權（2026-11-23）**：評審角色的讀取與導出限於本人「已指派且未迴避」的個案（列表/詳情/評審包/可追溯/管理報告），未指派與已迴避一律 403；遠端模式評審的批量 PUT 改走身份綁定單行 upsert，三閘不可繞過。 |
| 身份與會話 | **企業信任（代碼側）已落地（2026-12-02）**：OIDC Authorization Code＋PKCE（RS256／ES256，HS256 僅測試）、JWKS 快取與 `kid` 輪換；服務端會話 `web_sessions`（庫中只存 token 的 SHA-256、idle 8h／absolute 12h、停用即撤銷全部會話）、HttpOnly＋SameSite=Lax（遠端）Secure Cookie、CSRF 雙提交；`/login` 靜態頁與 `/auth/logout`；本地口令與 admin Basic 降為應急通道。 |
| 計劃授權 | **企業信任（代碼側）已落地（2026-12-02）**：`plan_members(plan_id, account_id, role)`；有效角色＝admin 全權／全局 audit 跨計劃只讀／成員角色（白名單才生效）；`/api/programs`、`/api/cases`、個案詳情、各寫入端點、簽發、台帳與通知派發全部按計劃隔離；成員管理 `GET/POST/DELETE /api/plans/{id}/members`（admin）；`/api/auth/me` 回 `plan_roles`／`auth_kind`。 |
| 可自證審計 | **企業信任（代碼側）已落地（2026-12-02）**：只追加 `audit_events`（`seq`＋`prev_hash`＋整行 SHA-256）、`audit_seals`、`/api/audit/verify`／`export`／`seal`；認證、授權拒絕、成員變更、個案生命週期、通知派發、seal 全部入鏈；業務寫入與審計同一寫事務（審計失敗即回滾）。 |
| 企業遷移 | `scripts/migrate_enterprise.py`：**預設 dry-run**；`--apply` 先以 SQLite 在線備份備份兩個庫（`<db>.bak-<UTC時間戳>`）、回填計劃成員（只補缺失、不改已收窄角色）、寫創世審計 `system_migrated`（actor=system）、重跑冪等；`--verify` 覆核表／成員／鏈（不一致回 1，缺檔／缺配置回 2）。**尚未對真實機構庫執行**。 |
| 評審工作流 | **P1-04 已落地**：個案級評審指派（`POST /assignments`，operator，經 auth 校驗 reviewer 角色）→ 利益申報（`POST /conflict`；申報有衝突即迴避、移除其評分、須經辦替補）→ 獨立評分（`POST /scores`，身份綁定 upsert，未指派/未申報/已迴避一律拒收）→ 盲評投影（`_blind`：reviewer 角色簽發前只見本人評分與 status/holds/todos，列表隱總分、評審包 review.json 同樣盲評，簽發後解除；其後隊友線升級為真盲評 `blind.py`：申請人身份代號化 `Applicant X`、跨腳本變體遮蔽，利益衝突改由服務端規則自動比對）；狀態機新增 `pending_assignment`（插在待評分之前、材料/資格/複議之後，並列入程序性 holds 不可否決）；可指派名單 `GET /api/reviewers`。**2026-11-23 補完**：評審讀取與導出同樣受個案指派限制（P0-03）；簽發後列表/詳情/前端一併解盲；「簽發要求」面板明示評委最低人數與已提交數（P1-05）。 |
| 安全與私隱 | **已加固**：注入偵測前移至送模型之前（規則＋啟發式，**僅提示不保證攔截**）、隔離包裝、輸出審查；`output_gate.py` 讓 `ensure_safe_output()` 真正接入 Web/CLI 評審包、Excel 與通知；去識別化不再 `restore()` 回明文，正則加 Luhn/語境降低誤傷；密鑰環明文不進 `os.environ`；端點 `/api/security/*`；CLI `scripts/vault_cli.py keys` |
| 字形標準化 | **15 地區**配置；OpenCC `s2hk`/`s2twp`/`t2s` 逐字精確標準化 + 香港標準字白名單；`detect_script` 支援 hant/hans/ja/ko/latin；端點 `/api/script/audit`、`/api/script/regions` |
| 實測缺陷 | **4 個已修**（截止時間/評委人數/歷史包導出/列表分頁，見 §4）；2026-11-23 由真實瀏覽器 E2E 再發現並修復 3 個 UI 缺陷：指派評審表單被渲染成 `[object Promise]`（async editor 未 await）、簽發後評審前端未解盲、待辦事項重複 `[APP-…]` 前綴 |
| 收件回執與時區 | **P0-05（代碼側）已落地**：收件即寫入 `intake`（回執編號 `GF-<收件日期>-<摘要前8碼>`、渠道、服務端時刻、計劃時區、內容摘要、郵件 Message-ID）；`GET /api/cases/{id}/receipt` 支援 JSON 與可下載文字回執，受個案級授權保護；截止判定改用 **`Program.timezone`**（IANA，預設 Asia/Hong_Kong）換算的當地日期，不再沿用主機時區；舊個案回執由既有欄位推導並標示 legacy。前端個案頁顯示回執編號、計劃時區收件時間、截止判定與「下載回執」。 |
| 通知派發 | **P1-07／P1-08（代碼側）已落地**：個案「通知與派發」分頁（預覽→確認派發→狀態／重送／取消／登記退信）＋營運「通知派發」佇列頁（批次預覽與批次派發、單次上限 50 宗）。**狀態**：`queued → sending → sent／retry_wait／dead`，另有 `bounced`（人工登記退信）與 `cancelled`；每次嘗試另存一列於 `notification_attempts`。**預設 file transport**——只把 `.eml` 寫進 `GRANTFLOW_OUTBOX_DIR`（預設資料庫同目錄 `outbox/`），不對外寄信，屬本機乾跑。**SMTP 條件**：`GRANTFLOW_NOTICE_TRANSPORT=smtp` **且**`GRANTFLOW_OUTBOUND=1` **且**已設 `GRANTFLOW_SMTP_HOST` 與 `GRANTFLOW_NOTICE_FROM`（遠端模式設定不全，或 SMTP 埠／逾時無法解析／非有限值時**啟動即失敗**，超範圍數值先夾緊；本機模式回落 file 並在啟動日誌逐行說明原因）。**worker**：程序內背景執行緒，`GRANTFLOW_WORKER` 預設開、`GRANTFLOW_WORKER_INTERVAL` 預設 2 秒（下限 0.1），每輪回收逾時 `sending`、依 `GRANTFLOW_NOTICE_MAX_ATTEMPTS`（預設 5）／`GRANTFLOW_NOTICE_BACKOFF_BASE`（預設 30 秒）／`GRANTFLOW_NOTICE_BACKOFF_CAP`（預設 3600 秒）指數退避。**數值防呆**：上述間隔／次數／退避／逾時與 SMTP 埠／逾時共用 `notice.env_number` 解析——非法值回預設、非有限值（inf／nan）視為非法、超範圍夾緊（間隔下限 0.1 秒、嘗試次數下限 1、退避不為負、逾時下限 1 秒），且 worker 參數只在 worker 啟用時解析，停用 worker 不會因環境變數打錯而 import 失敗。**預覽與派發共用同一個輸出閘門**（完整正文含頁腳與免責聲明、含數字台賬）：預覽顯示的就是實際寄出的文字並附 `gate_hits`，命中（如 `數字幻覺`）同時記入 `notice_queued` 詳情待人工覆核；**取消後重派即復活同一條佇列列**（`created=true`，不再只回 duplicate）。**獨立 worker 腳本**：`scripts/notice_worker.py` 獨立於 Web 程序常駐（Ctrl+C 結束）或以 `--once` 跑一輪，寄送參數沿用同一組環境變數，並用同一份回呼把結果回寫個案審計（actor「系統（通知）」，附通知編號）；`--once` 有通知判死時退出碼 1，`--transport file` 直接建檔案型 outbox、完全不查環境（外殼殘留 smtp 設定也寄不出信），其餘情況才走與 `app.py` 相同的 transport 規則（遠端設定不全即退出碼 2）。**審計**：派發寫 `notice_queued`，worker 結果寫 `notice_sent`／`notice_failed`／`notice_dead`（actor「系統（通知）」，附通知編號），只寫審計、不遞增業務版本。**權限**：`ROLE_NOTICE = operator／approver`（admin 放行），評審與財務連個案分頁與左欄入口都看不到，服務端端點同為硬閘。 |
| 合併狀態 | **代碼全部併入 `main` 並已推送**（兩線合併提交 `2f83ccf`，其後 `a32d6d1` 為前端精修）；2026-12-08 核對本地與 `origin/main` 一致、工作區乾淨，遠端 CI 以 GitHub 為準。`v1.0.0`/`v1.1.0` tag 保留；本地另有 `v1.2.0` tag（指向 `ee857c8`），與「版本維持 v1.1.0」的約定不一致，待確認後處理。 |
| 人工驗收 | 真實瀏覽器 E2E（Playwright，`tests/test_browser_e2e.py`，默認 skip）已可重跑；真實 OCR、機構資料、人工工時基線仍待驗收 |
| 審評整改 | P0-01～07、11 的代碼項均已修（依賴鎖定、演示入口、統一評估口徑、簽發快照、自報日期移除、台帳額度/未來日期/往返保真、本地賬號+HTTP Basic+服務端操作者+停用即時生效、**角色授權矩陣 P0-07**）；剩餘 P0 多為機構人工項（OIDC/SSO、環境分離、備份演練、審計獨立保存） |


---

## 2. 歷史線說明

這個倉庫早期經歷過三條線，現已全部收斂到單一 `main`。接手前請理解拓撲：

```
main  ← [主線] 唯一主線：本地進度領先 `origin/main`（2026-11-23 起的批次尚未 push；現況見表頭與 §1）
   │              近期自上而下：字形 → 安全 → 角色矩陣（隊友）→ 去emoji/日韓字形 → 地區時區
   │              → 企業級硬化（P0-03/10、P1-05）→ 收件回執（P0-05）→ 通知派發（P1-07/08）
   │              tag：v1.0.0 / v1.1.0（v1.2.0 已移除）
   │
   ├── codex/complete-scenario-16 (1744ba3)  ← 已淘汰、僅供歷史對照
   │
   └── codex/web-workbench-merge (9f6de78)   ← 已淘汰：其 Web 工作台與缺陷修復內容
                                                已全部併入 main，勿再從此分支開新工作
```

**要點**：
1. `origin/main` 早期曾被 force push 重寫（舊 `bd1a4fb` 歷史不再位於 main 上）。不要用舊 SHA 找代碼。
2. 兩條 `codex/*` 分支的內容**均已併入 main**，現只剩歷史對照價值。
3. **新工作一律從 `main` 開分支**；PR 目標為 `main`。
4. 兩線融合的詳細決策記錄在早期提交 `b6e8d2f` / `9f6de78` 的 commit message。
5. 2026-11-20 曾發生一次誤推送短暫覆蓋隊友的角色矩陣提交；已即時發現並以隊友提交為 parent 重建合併提交（`280a60f`）修復，現 `test_roles.py` 與 `app.py`/`auth.py` 的角色守衛完整保留、CI 全綠。教訓：推送前先 `git fetch` 確認遠端 SHA。

---

## 3. 快速開始（新機器複現）

```powershell
Set-Location -LiteralPath 'C:/Users/25345/Documents/New project/KK_Garden'
git fetch origin; git switch main             # 新工作從 main 開分支

# 依賴：Python 3.11（CI 與本次實測）；opencc 為可選（語言檢查用）
python -m pip install -r requirements.txt
python3.11 -m pytest tests -q                 # 收集 775（單一口徑）；跳過數隨 opencc、E2E 與港紐是否同日浮動，詳見 §1
python scripts/check_language.py              # 應通過（警告模式）

# Web 工作台（獨立臨時 DB）
$env:GRANTFLOW_DB = Join-Path ([IO.Path]::GetTempPath()) ('grantflow-' + [guid]::NewGuid() + '.sqlite3')
python app.py --port 8010                     # http://127.0.0.1:8010（8000 常被其他應用佔用）
                                              # 首次啟動自動建 admin/demo 及角色演示賬號（含 P1-04 的 reviewer2_demo）；
                                              # 瀏覽器彈出登入框，經辦用 demo/demo，評審流程用 reviewer_demo / reviewer2_demo

# CLI（多地區 + 多模型）
python cli.py --llm mock --region HK --out <臨時目錄>

# 企業信任遷移（升級既有庫時；預設 dry-run，不寫庫）
python scripts/migrate_enterprise.py --db output/grantflow.sqlite3            # 只看計畫與待補數量
python scripts/migrate_enterprise.py --db output/grantflow.sqlite3 --apply    # 備份兩個庫＋回填成員＋創世審計
python scripts/migrate_enterprise.py --db output/grantflow.sqlite3 --verify   # 覆核通過應回 0
# 認證庫預設為個案庫同目錄的 auth.sqlite3；不同路徑用 --auth-db，備份集中用 --backup DIR，摘要用 --report PATH。
```

**環境變數**：`GRANTFLOW_DB`（SQLite 路徑）、`KKG_TESSERACT`/`KKG_OCR_LANG`（OCR）、
`OPENAI_API_KEY`/`ANTHROPIC_API_KEY`/`GEMINI_API_KEY`（**僅顯式 `--llm` 時生效**；`auto` 恆為本地 Mock）。
企業信任相關：`GRANTFLOW_OIDC_ISSUER`／`_CLIENT_ID`／`_CLIENT_SECRET`／`_REDIRECT_URI`／`_SCOPES`／`_ALLOW_HS256`、
`GRANTFLOW_SESSION_SECRET`（≥32 字元；遠端／多 worker 必須設定）、`GRANTFLOW_SESSION_IDLE_HOURS`（預設 8）、
`GRANTFLOW_SESSION_ABSOLUTE_HOURS`（預設 12）、`GRANTFLOW_ALLOW_LOCAL_LOGIN`、`GRANTFLOW_ALLOW_LOCAL_ADMIN`。詳見 `docs/deployment.md` §二之二。**遠端部署請以單一 worker 運行**（OIDC state 的一次性登記在進程內，SQLite 亦為單寫者）。

---

## 4. 本批交付（整合 + 4 個實測缺陷修復）

### 4.1 兩線整合（`b6e8d2f` 主體）

| 保留自 main 線 | 移植自工作台線 |
|---|---|
| 多地區審查引擎（15 個地區 YAML + `region.py`） | **完整 Web 工作台**：收件/補件/評分/複議/人工簽發/台帳/審計 |
| intake 與評審包的**隱私去識別化**（Redactor） | 存儲層（事務/版本衝突/提交冪等） |
| 多模型接入（OpenAI/Claude/Gemini） | `EvidenceSpan` 證據結構 + `parse_hkd` 金額解析 |
| Excel 導出、量化基準、v1.0.0 說明 | 12 個測試檔（含 AppTest 風格的 workspace API 測試） |

融合涉及的檔案：`review.py`（對方分歧閾值 + 我方校驗/狀態機）、`pipeline.py`（對方 region+隱私 intake + 我方 `errors=` 與 assess）、`check.py`（對方 `check_region` + 我方細化校驗與 `application_ids` 查重）、`app.py`（完整工作台 + 對方地區演示端點）、`cli.py`（對方地區/多模型 + 我方導出修復）、`get_llm`（auto 恆本地）。

### 4.2 四個實測缺陷修復（各帶回歸測試，`tests/test_review_fixes.py`）

| # | 缺陷（審評實測證據） | 修復 | 回歸 |
|---|---|---|---|
| 1 | 截止時間依賴申請人自報 `submitted_at`，逾期申請可被受理 | 評估時以**服務端收件時間**（`received_at`，轉本地時區）對比計劃截止 → ERROR 發現 → `needs_compliance` 阻斷簽發 | `test_overdue_receipt_time_blocks_signoff` |
| 2 | 單一評審滿分即可簽發，無人數下限 | `Program.min_reviewers`（YAML 可配，默認 1）→ 不足產生 `insufficient_reviews` hold，簽發 409；補足後可簽發 | `test_min_reviewers_blocks_signoff` |
| 3 | 計劃配置移除後，歷史個案評審包導出 422 | 個案隨案保存**計劃快照**（`program_snapshot`）；配置移除後 `Program.from_snapshot` 重建導出 | `test_pack_export_survives_plan_removal` |
| 4 | 個案列表載入整批（1,000 宗 0.411s） | `CaseStore.list/count` 加 SQL `LIMIT/OFFSET`；`/api/cases?limit=&offset=` 返回 `{items,total,limit,offset}`；不帶參數保持舊陣列形狀（前端零破壞） | `test_case_list_pagination` |

---

## 5. 六個設計決策

1. **人工簽發原則**：`assess()` 的 `notice` 恆為 `None`，正式通知只在工作台簽發時生成（`result_notice`）；CLI/導出寫的是 `review_draft()` 評審進度草稿。任何改動不得讓系統自動出正式通知。
2. assess 的 holds 順序即狀態語義：`pending_deliberation → needs_materials → needs_compliance → invalid_scores → pending_assignment → pending_scores → insufficient_reviews → needs_review`；`status = holds[0]`。調整順序會改變個案首選狀態與測試（P1-04 把「待指派評審」插在「待評分」之前。指派是評分的前置條件，但排在材料/資格/複議之後；`pending_assignment` 亦列入程序性 holds，不可否決）。
3. `get_llm('auto')` 恆回本地 MockLLM：外部模型須顯式指定 kind 且環境有密鑰。這是受控模型端點策略（審評 P2-04），Web 預設不出境。
4. **計劃快照隨案**：`case["program_snapshot"]` 是歷史個案可查閱/匯出的依據；`Program.from_snapshot` 會重建嵌套 dataclass。改 `Program` 欄位時同步維護快照兼容。
5. `min_reviewers` 兩個內置計劃均已設 2：新建計劃 YAML 亦應設定（低於人數產生 `insufficient_reviews` hold，簽發被擋）。簽發時 decision 內保存 `program_snapshot` 鎖定規則版本。歷史包對應簽發時規則，避免「舊結果配新維度」。
6. **舊簡體輸入是語義夾具**：`data/demo/applications/app002`（簡體附件 vs 繁體表單 = 跨源矛盾發現的來源）與 `reviews_demo.json`（簡體 criteria 鍵兼容）**不得轉繁**；語言檢查的豁免清單/警告模式即為此服務。
7. **評審獨立性三閘（P1-04）**：① 評審只可經 `POST /scores` 提交**本人**那一行（服務端綁定 `reviewer_id`，未指派/未申報/已迴避一律 422）；② 申報利益衝突即迴避並**移除其已有評分**（審計留痕），活躍指派不足 `min_reviewers` 時個案回到待指派、須經辦替補；③ **盲評投影** `_blind()`：reviewer 角色在簽發前不見他人評分/加權總分/分歧，簽發後解除。批量 `PUT /scores` 保留為本機演示（遠端模式本就綁定身份）與 admin 更正通道。改評分相關代碼時，這三閘與 `tests/test_assignments.py` 必須同步守住。
8. **個案級授權與跨頁狀態一致（2026-11-23）**：評審角色的列表/詳情/評審包/可追溯/管理報告都以「本人被指派且未迴避」為前提（列表 `total` 為過濾後數；已迴避者立即失去讀取權），經辦/主管/財務/admin 維持機構內部讀取範圍。**遠端模式**評審的批量 `PUT /scores` 改走身份綁定單行 upsert（admin 例外），令三閘不可被批量覆寫繞過。批次發現（重複/離羣）改按**計劃全集**以 SQLite JSON 投影（`CaseStore.briefs`）計算，JSON1 缺失時退回載入過濾；任何一頁、詳情與評審包對同一案的 `status`/`holds` 必須相同（列表項已回傳 `holds` 供測試與隊列核對）——寫分頁測試時不得再以「只掃當前頁」為前提。評審見到的跨個案批次發現會把其他申請編號遮蔽為「另一宗申請」（詳情、評審包 `findings.json` 與可追溯依據卡共用 `workspace.mask_foreign_app_ids()`，替換按編號長度由長到短，避免 APP-1／APP-10 前綴互切；**遮罩與簽發狀態無關**——簽發只解除分數盲評，他案編號仍不可見）；`/traceability` 的確定性評分在簽發前只採本人評分行，簽發後才解盲。本機演示模式的批量評分仍可寫入（既有示範/測試依賴），但**回應已走盲評投影**。前端按角色顯示可執行操作：批次評分＝admin、人工覆核＝operator/admin、批核＝approver/admin（與服務端角色守衛一致，避免一按即 403）。
9. **簽發 UI 與解盲時點**：評審在簽發前只見到自己的評分；簽發後列表、詳情、評審包與前端視圖一併解盲（前端 `reviewView` 以 `final` 切換視圖）。「簽發要求」面板只作提示（最低人數/已指派未迴避/已提交評分），服務端 holds 才是硬閘，不得據此放寬後端檢查。
10. **收件回執與計劃時區（P0-05）**：回執編號由「**計劃時區的收件日期**＋內容摘要」決定（同一份申請重送得到同一編號；日期段必須與回執宣示的 `received_local_date` 一致），與 `intake` 一同入庫；截止判定一律用 `Program.timezone` 換算的當地日期（`timezone.local_date`），主機時區不再參與。`rule_version` **排除預設時區 Asia/Hong_Kong**：否則新增 timezone 欄位會令所有既有計劃一夕變成「規則已更新」（連已登記覆核都失效）；非預設時區仍會改變版本（那確實改變截止政策）。計劃配置被移除後，回執與截止判定退回 `program_snapshot`（`Workspace._snapshot_program`）。回執內文已明示：**截止判定按下載時的計劃設定即時計算**，收件時刻與時區以回執所示為準（回執編號與 `intake.received_at`／`intake.timezone` 不隨配置改變）。回執文字只對申請人自填欄位（名稱／項目名）去識別化，結構化欄位（回執編號等）原樣輸出——整份過輸出閘門會把 8 位日期誤判成電話號碼而破壞回執編號。新增計劃請填 `timezone`（IANA，預設 Asia/Hong_Kong），非法時區在載入時即被拒絕。
11. **通知派發＝人簽發後的持久佇列（P1-07/P1-08）**：簽發只生成通知正文，**派發是另一個明確的人工動作**（預覽→確認派發），佇列落庫兩張表（`notifications`／`notification_attempts`）。① **冪等**：`idempotency_key = sha256(case_id + decision_at + 收件人集合 + 主旨 + 草稿正文的 body_hash)`——鍵綁定的是**確認前的草稿正文**（閘門後正文含去識別化佔位符，不能用來造鍵；同一個案內佔位符穩定，跨個案不可關聯），資料表存的 `body_hash` 則是**實際寄出的閘門後正文**雜湊，兩者分工不同；同一鍵重複確認回既有記錄（`created=false`）、不重複記審計、也不寫入個案（不遞增版本）；**唯一例外是已取消（`cancelled`）的通知**——它從未寄出，重派即把同一列復活為 `queued`（`created=true`、記一筆新的 `notice_queued`），否則個案會留在待派發清單卻永遠只回報 duplicate；已寄出／死信／退信仍回 `created=false`，須由操作員明確「重送」；② **狀態守衛**：領取與轉移都是條件式 UPDATE（`queued/retry_wait → sending → sent/retry_wait/dead`、`sent/dead → bounced`、`dead/cancelled/bounced → queued`），遲到的 worker 結果不會覆寫操作員已作的取消；③ **退信可重排**：人工登記退信後可「重送」重新入列（`attempts` 歸零，已發生的嘗試紀錄仍留在嘗試表可稽核）；④ **建表在啟動**：`create_app` 在寫入交易內建好兩張表，讀取路徑只查 `sqlite_master`、不再執行 DDL（並行讀取各自升級為寫入時會 `database is locked`，busy timeout 救不了）；⑤ **通知配置獨立於 Program**：`configs/notices/<program_id>.yaml`（`subject_prefix`/`from_name`/`footer`/`cc`）缺檔即預設、壞值大聲失敗，不寫進計劃 YAML——改計劃規則不會連帶改動通知模板；⑥ **寄送呼叫在交易之外**：網絡呼叫不得持有 `BEGIN IMMEDIATE`（否則 Web 寫入整段時間取不到鎖），代價是中斷會留下 `sending`，由下一輪 `stale_sending` 回收並**算一次嘗試**；⑦ **輸出閘門（預覽＝寄出）**：預覽與派發共用同一個 `gate_text`（含數字台賬）處理完整正文（簽發正文＋頁腳＋免責聲明），預覽回傳的就是實際寄出的文字並另附 `gate_hits`；資料表存閘門後文字與其雜湊，命中（例如頁腳的台賬外金額 `數字幻覺`）亦記在 `notice_queued` 詳情供人工覆核，不阻斷派發；⑧ **數值設定防呆**：`notice.env_number` 統一解析 worker 間隔／嘗試次數／退避／逾時與 SMTP 埠／逾時——空白或無法解析／非有限值（inf／nan）回預設，超範圍夾緊（埠 1–65535、間隔下限 0.1 秒等）；worker 數值只在 worker 啟用時解析，`GRANTFLOW_WORKER=0` 不會因打錯而 import 失敗；SMTP 埠／逾時在遠端模式只有**無法解析或非有限值**才以 `ValueError` 中止啟動（超範圍值夾緊後照常啟動）。

---

## 6. 協作分工建議

| 模組 | 檔案 | 負責範圍 |
|---|---|---|
| 收件與工作流 | `src/kkg/workspace.py`、`submission.py`、`storage.py` | 個案生命週期、版本、冪等 |
| 校驗與抽取 | `src/kkg/check.py`、`extract.py`、`evidence.py`、`money.py` | 規則、證據、跨源核對 |
| 評審與追蹤 | `src/kkg/review.py`、`track.py` | 狀態機、加權、台帳 |
| 地區與隱私 | `src/kkg/region.py`、`privacy.py`、`configs/regions/*.yaml` | 多地區規則、去識別化 |
| 界面 | `app.py`、`web/*`、`cli.py` | API、前端、CLI |
| 導出與基準 | `src/kkg/export.py`、`scripts/benchmark.py`、`scripts/pitch_demo.py` | 匯出、量化、演示 |

提交規範：commit 用繁體中文補英文前綴（`feat:`/`fix:`/`docs:`）；禁止提交 `.env`、任何本地 DB（`output/` 已被忽略）、任何真實機構資料；改 `Program`/`check.py`/`review.py` 必須附全套測試與語言檢查結果。推送前必先 `git fetch origin` 確認遠端 SHA（見 §2 第 5 點教訓）；git 的 GnuTLS 後推送不穩時改用 GitHub Git Data API。`main` 已打 `v1.0.0`/`v1.1.0` tag。正式版本變更走 PR + 新 tag，不急於升版。

**PR 檢查清單**：
- [ ] `python3.11 -m pytest tests -q` 收集 775；跳過數隨 opencc、E2E 與港紐是否同日浮動（詳見 §1），以「收集數一致且零 failed」為驗收標準
- [ ] `node --check web/app.js` 通過；涉及界面者另跑 `GRANTFLOW_E2E=1 python -m pytest tests/test_browser_e2e.py -q`
- [ ] `scripts/check_language.py` 通過/無新增警告
- [ ] CLI 煙測 + Web 冒煙各跑一次
- [ ] `git fetch origin` 確認遠端無新提交後再 push
- [ ] 涉及數字/行為變化 → 同步更新本文件 §1 與 RELEASE_NOTES

---

## 7. 已知風險與限制

1. **P0 人工項未動**（審評清單）：機構 OIDC/SSO、環境分離、收件連接器、備份恢復演練、審計獨立保存——接真實資料前的硬性前置，需機構決策與人工執行。（代碼側的 HTTP Basic 身份與角色矩陣 P0-06/07 已落地，但不替代機構級 OIDC/SSO。）
2. **批次檢查已改為計劃全集（2026-11-23）**：分頁列表不再只看當前頁；`CaseStore.briefs` 以 JSON 投影讀整個計劃的鍵值，1,000 宗量測約 14ms、完整列表請求 0.03s（修復前全量 0.41s）。若日後單計劃達數萬宗，需再引入索引/物化投影（P2 容量項）。
3. **舊個案補快照已提供工具**：`scripts/migrate_cases.py`（dry-run 預設、`--apply` 單一交易＋自動備份、`--verify` 可接部署檢查、冪等）。**尚未對任何真實機構庫執行**；配置已移除且無快照的歷史個案仍會在導出時 422——上線前請先 `--verify`。

4. **`auto` 語義已收緊**：原先 auto 會自動用環境裡的外部模型密鑰，現改為恆本地。若有外部調用需求，請顯式 `--llm openai` 等。
5. **`.venv`（Python 3.13）缺 FastAPI/pytest**：完整測試用系統 Python 3.14；語言檢查用 `.venv`。
6. **時區已改為計劃時區（2026-11-23）**：截止判定用 `Program.timezone` 換算的當地**日期**（`timezone.local_date`），主機時區不再參與；仍是「日期粒度」，未細化到截止時刻（時分），機構需確認各計劃的權威時區與截止時刻政策。
7. **真實瀏覽器 E2E 未接入 CI**：`tests/test_browser_e2e.py` 默認 skip，需 `GRANTFLOW_E2E=1` 且已安裝 playwright/Chromium 才跑；CI 需另加安裝步驟（P1-16 剩餘項）。
8. **個案級授權目前只覆蓋 reviewer 角色**：operator/approver/finance 屬機構內部職責，仍是全庫讀取範圍；計劃成員資格與跨計劃隔離（P0-03 機構側）尚未實作。
9. **本機演示模式的批量評分通道仍可寫入任意個案**：`PUT /scores` 只在 loopback 演示模式保留舊寫入行為（回應已盲評）；遠端模式強制身份綁定單行 upsert 與三閘。機構部署一律使用遠端模式。
10. **盲評未過濾審計事件**：簽發前評審仍可在審計時間軸看到其他評審的姓名與「已提交評分」事件（不含分數）。若要更嚴格的盲評，需按角色過濾 audit 事件。
11. **列表項已回傳 `holds`**（機構內部與評審皆可見；不含分數）。如日後要對評審隱藏阻塞集合，需在 `_blind` 另行投影並補測試。
12. **收件回執尚未投遞或自助查詢**：回執目前只在工作台內查閱／下載（需登入且受個案級授權），未做郵件/短信投遞、退信隊列或申請人自助查詢（P1-01/P1-02）；正式收件渠道連接器亦未接駁。**刻意不提供免登入按回執編號查詢**——回執編號由內容摘要推導、可被知道原文者重算；若日後要做對外驗證，必須用「回執編號＋申請編號＋登記電郵」三重比對＋限流，並為回執編號加唯一索引（現為 32-bit 截斷）。
13. **SMTP 不是恰好一次（exactly-once）**：派發的投遞語義是「至少一次」。領取的 CAS 只防同一列的併發重複寄送；寄送途中崩潰或超過 `GRANTFLOW_NOTICE_SEND_TIMEOUT`（預設 120 秒）被回收後重試時，前一封可能已經抵達收件人——收件人可能收到重複通知。現以「同一冪等鍵不重複建立通知」＋「重送需人工確認對話框」控制，機構仍需自行確認可接受程度（例如在通知正文加「如重複收件請忽略」）。
14. **outbox 是含 PII 的明文目錄**：file transport 寫出的 `.eml` 內含申請人電郵、申請編號與結果正文（UTF-8 明文，便於用文字編輯器核對）。目錄權限沿用程序賬號，預設 `GRANTFLOW_OUTBOX_DIR` 為資料庫同目錄的 `outbox/`；部署時必須限定目錄權限、納入備份與清理政策，**不可**放在可公開讀取的靜態目錄或版本庫內。
15. **SMTP 沒有 DSN／退信自動回流**：傳送端只看同步 SMTP 應答——5xx 與收件人全拒／部分被拒判永久失敗（進 `dead`／待人工），4xx 與連線錯誤判可重試；**未解析 DSN 退信郵件、也沒有退信信箱**。退信須人工在佇列頁「登記退信」後再「重送」。亦未支援附件、樣板變數渲染與多語正文（正文取自簽發時的通知稿）。
16. **多 worker 的租約缺口**：`notifications.owner` 欄位目前未用作租約（lease），只有同一列的 CAS 競爭。多個程序同時跑 worker 時不會同時寄出同一列，但崩潰後的回收要等 `send_timeout`，且多個 worker 會加重 SQLite 寫鎖競爭。多實例部署前請只在一個實例設 `GRANTFLOW_WORKER=1`，其餘設 `0`。
17. **審計與業務同庫**：能證明「已有記錄未被改寫」，但擋不住有資料庫寫權限者重寫整條鏈；尾端截斷只有覆蓋該位置的 seal 能證明，而 seal 本身可被刪（只能從 `seals_checked` 下降察覺）。**外部 WORM／SIEM 實時轉發、seal 異地保存屬下一階段。** 上線前請把 `/api/audit/export` 或資料庫備份納入異地保存政策。
18. **沒有 SAML／SCIM／MFA／多機構租戶隔離**：本階段只有 OIDC（MFA 交由 IdP），且是單一機構；SAML、賬號自動開通（SCIM）與跨機構租戶隔離不在本階段範圍。
19. **真實 IdP 未驗證**：OIDC 只用進程內假 IdP 驗證協議（discovery／JWKS／authorize／token／state／nonce／PKCE）；Entra／Keycloak 等實際配置、JWKS 輪換與時鐘偏差仍需機構實測。
20. **企業信任遷移未對真實庫執行**：`scripts/migrate_enterprise.py` 只在測試庫驗證（dry-run／apply／冪等／verify／備份）；對真實機構庫執行前請先 dry-run 與 `--verify`，並演練「備份→apply→verify→必要時以備份還原」。
21. **成員遷移是「全員加入所有既有計劃」**：為維持升級前的可見範圍，遷移把每個非 admin／audit 賬號按全局角色加入每個計劃；上線後必須以成員管理 API 收窄。啟動時的回填只做一次（成員表非空即跳過），撤銷不會因重啟復活，但**新加入的計劃不會自動授予任何人**。
22. **前端企業流程未跑真實瀏覽器 E2E**：`/login` 導向、頂欄身份／登出、403 文案與空狀態只做了 `node --check` 與靜態審閱；企業流程 E2E（假 IdP 登入 → Cookie → 跨計劃不可見 → 登出）在下一批補上。

---

## 7a. 部署與網絡防護（最新疊代）

`src/kkg/serve.py` 集中管理部署配置：本機預設只聽 loopback；設 `GRANTFLOW_HOST=0.0.0.0` 才接受遠端。`app.py` 的中間件加入每地址滑動窗口限流、連續認證失敗臨時封鎖、Host/Origin/CIDR 約束、請求大小上限與安全響應頭；`output/security.log` 只記事件、地址、路徑與狀態碼，不含憑據。健康端點 `/healthz`、`/readyz` 供容器與負載均衡器使用。`scripts/start.sh` 提供 local/remote/docker/test 四種模式；Fly.io 與 Render 範例在 `deploy/`。反向代理必須設 `GRANTFLOW_TRUST_PROXY=true`，並把 Host、X-Forwarded-* 正確轉發；直接對外則保持 `false`。詳情見 `docs/deployment.md`。

**外部審查回饋整改（P1）**：

1. `output_gate.py` 把「輸出閘門」從文件變成實際呼叫點（Web/CLI 包、Excel、通知）。
2. 注入掃描移到模型呼叫之前，標示「規則＋啟發式、不保證攔截」。
3. `ReviewScore.reviewer_id` 與 `Finding.subject_id` 落實身份綁定與結構化衝突比對。
4. `pipeline.intake()` 不再 `restore()` 明文；私隱正則加入 Luhn 與身份/護照語境。
5. Basic 憑據短時快取但即時撤銷；密鑰環不再注入環境變數；遠端模式停用演示弱口令。
6. `decline_allowed` 修復「缺材料不能否決」；基準報告標示 Mock 口徑限制。

回歸測試見 `tests/test_audit_fixes.py`。

**可追溯與質量閉環（本次新增）**：`guard.build_ledger/check_ledger` 以可信數字台賬攔截通知中的金額/分數幻覺（年份與≤30序數豁免，接入 `output_gate.gate_text` 與簽發通知）；`explain.evidence_for` 由 Finding 規則生成依據卡（原始出處/排序/理由，零 LLM、零新數字，缺失走 imputed）；`scoring.validate_weights` strict 要求和為 1.0、relative 相容 3/3/2/2，`deterministic_score` 缺維度不補零；`eval_traces` 三項零成本規則判據 + 可選 Judge（失敗不影響規則）；`compliance.classify` refuse/degrade/note 三級 + 法規依據 + 「未命中不代表合規」聲明；`decision_journal` 記錄 LLM 判定並按模型拆分回看準確率。`Pipeline.traceability()` 供 Web/CLI 共用，CLI `[7/7]` 寫出 `output/traceability/`。回歸測試見 `tests/test_traceability.py`（23 項）。

**仍未完成（對接真實資料前硬門檻）**：機構級 OIDC/SSO、環境分離、備份演練、獨立審計保存、真實模型性能基線與 WAF/平台防護。

**企業級硬化批次（2026-11-23）**：新增 `_require_case_access()`（app.py）——評審角色的詳情/評審包/可追溯/管理報告一律要求本人「已指派且未迴避」，列表以 `CaseStore.assigned_ids` 過濾且 `total` 同步；`Workspace.list/get/_edit` 改用 `CaseStore.briefs` JSON 投影，批次發現按計劃全集計算（列表任一頁＝詳情＝評審包）；遠端模式評審的批量 `PUT /scores` 轉單行身份綁定 upsert（admin 例外）。前端加「簽發要求」面板、以 async 視圖支援修正指派表單渲染、簽發後解盲，並修好待辦重複前綴。工具與驗收：`scripts/migrate_cases.py`（P0-08）、`tests/test_browser_e2e.py`（P1-16，`GRANTFLOW_E2E=1`）。回歸：`test_case_scope.py`／`test_page_consistency.py`／`test_storage_projection.py`／`test_migration.py`。

---

## 8. 待辦（引用審評清單）

- [x] ~~PR 合併 `codex/web-workbench-merge` → `main`~~（已完成）
- [x] ~~P0-06 身份認證 / P0-07 角色授權矩陣~~（已落地；`auth.py` + `app.py` + `tests/test_roles.py`）
- [x] ~~P1-04 評審指派 / 獨立提交 / 利益申報 / 盲評~~（已落地；`tests/test_assignments.py`，見頭部最新進度 2026-11-22）
- [x] ~~P0-03（代碼側）：個案級授權——評審只可讀取/導出被指派且未迴避的個案~~（2026-11-23；`tests/test_case_scope.py`）
- [x] ~~P0-10（代碼側）：跨頁批次狀態一致~~（2026-11-23；`tests/test_page_consistency.py`）
- [x] ~~P1-05：評委最低人數在簽發 UI 明示~~（2026-11-23；「簽發要求」面板）
- [x] ~~P0-08（工具側）：舊個案快照遷移腳本~~（2026-11-23；`scripts/migrate_cases.py`，尚待對真實庫執行）
- [x] ~~P1-16（本機側）：真實瀏覽器 E2E~~（2026-11-23；`tests/test_browser_e2e.py`，默認 skip）
- [ ] P0-02/03（機構側）：機構級 OIDC/SSO 登入 + 計劃成員/跨計劃授權（代碼側身份、角色與評審個案級授權已備）
- [x] ~~P0-02/03（代碼側）：OIDC 單一登入、Cookie 會話與 CSRF、計劃成員／每計劃角色、獨立哈希鏈審計~~（2026-12-02；`oidc.py`／`session.py`／`access.py`／`audit.py`＋`app.py` 端點＋`scripts/migrate_enterprise.py`；測試 `test_oidc`／`test_session`／`test_access`／`test_audit_chain`／`test_enterprise_api`／`test_migration`。**機構側剩餘**：接真實 IdP、SAML／SCIM、審計外部保存）
- [ ] P0-02/03（機構側·真實 IdP）：以 Entra／Keycloak 實測 discovery、JWKS 輪換、時鐘偏差與首次綁定流程
- [ ] 審計外部保存：WORM／SIEM 實時轉發、`/api/audit/seal` 定期化與 seal 異地保存；把 export 納入異地備份
- [ ] 企業流程真實瀏覽器 E2E：假 IdP 登入 → Cookie 會話 → 跨計劃個案不可見 → 登出（`GRANTFLOW_E2E=1`）
- [ ] 對真實機構庫執行 `migrate_enterprise.py`（dry-run → apply → verify）並演練以備份還原；上線後以成員 API 收窄權限
- [x] ~~P0-05（代碼側）：收件時間/回執正式化~~（2026-11-23；`intake` 回執＋`/receipt` 端點＋計劃時區截止判定；郵件/短信投遞與申請人自助查詢仍屬 P1-01/P1-02）
- [x] ~~P1-07／P1-08（代碼側）：正式結果通知派發——持久佇列、背景 worker、退信處理、審計與角色權限~~（2026-11-24；`src/kkg/notice.py`＋`delivery.py`＋`app.py` 端點與 worker＋個案分頁／佇列頁；`tests/test_notice.py`／`test_notice_api.py`／`test_delivery_queue.py`，真實瀏覽器 E2E 已覆蓋派發與 outbox 檔案。**代碼側剩餘**：SMTP 未對真實伺服器實測、DSN 退信回流、outbox 權限與清理政策、多實例 worker 租約、批量派發 CLI（Web 佇列頁已可批次派發；`scripts/notice_worker.py` 只處理佇列，不做批次派發））
- [ ] P1-07／P1-08（機構側）：接真實 SMTP 並驗證寄達與退信回流、制定 outbox（含 PII）的權限與保留政策、多實例部署只在一台開 worker
- [ ] P1-16（CI 側）：把真實瀏覽器 E2E 接入 CI（需安裝 playwright 與 Chromium）
- [ ] 全流程人工驗收：兩計劃 × 兩渠道、真實 OCR、工時基線（真實瀏覽器流程已可由 E2E 重跑）
- [x] ~~登入 token 兑現~~：`/api/auth/login` 簽發 Bearer（全局認證已支援），新增 `/api/auth/logout` 撤銷單一會話，前端存 `sessionStorage` 並提供登入／登出；Basic 如實回報無服務端會話可撤。見 `tests/test_auth.py`
- [x] ~~P0-01 依賴真鎖定~~：`requirements.txt` 改用精確 `==` 版本（以本機實測通過的組合為準），乾淨安裝可重現。
- [x] ~~個案級可見性骨架（case_scope）~~：`src/kkg/access.py` 的 `can_view_case`、`storage.py`／`workspace.py` 的 `viewer`／`grants` 過濾、管理員端點 `GET/PUT /api/access/grants`、`GRANTFLOW_CASE_SCOPE` 開關（預設關閉）；可見性判斷下沉至 `workspace._edit()`，八個寫端點共用同一閘門，`score_own`／`conflict` 的「須被指派」檢查保留，疊加為「須被指派且可見」。授權表須由機構真實資料填入。測試見 `tests/test_case_scope.py`、`tests/test_write_scope_bypass.py`。
- [x] ~~P0-08：資料遷移腳本~~（骨架已落地）：`src/kkg/migrate.py` + `scripts/migrate.py`，為舊個案補 `program_snapshot`；預設試算、`--apply` 才寫入，冪等且不覆蓋既有快照，找不到同名計劃記入 `unresolved` 不臆造。測試見 `tests/test_migration.py`（4 項）。升級前先跑一次試算確認。
- [ ] 語義注入分類器真實資料：現用演示級種子語料（TF-IDF 最近鄰），能覆蓋換詞變體但未用真實標註資料重訓、未做偏差／誤報評估；只作人工覆核提示，不自動攔截。對外宣稱偵測能力前須補真實標註集的召回／誤報基線。評估骨架已落地：`src/kkg/semantic_eval.py` + `scripts/eval_semantic.py` 以固定種子做留出集，輸出精確率／召回率／誤報率與門檻取捨；報告如實標明種子語料口徑，不得當真實性能引用。測試見 `tests/test_semantic_eval.py`（5 項）。

- [ ] 決定何時把安全/角色/字形/時區/評審工作流改動升版至 v1.2.0（目前維持 v1.1.0，依約不急於發版）

---

## 9. 檔案地圖

```
app.py                FastAPI 工作台（create_app 工廠 + 收件/評分/複議/簽發/台帳/導出 + 地區演示端點）
cli.py                CLI 六步全流程（多地區、多模型、導出修復、runs/ 隔離）
src/kkg/
  workspace.py        個案生命週期（評估/holds/快照/截止強制/分頁列表）
  storage.py          SQLite（事務/版本衝突/分頁/快照讀取）
  submission.py       安全收件（表單校驗/附件上限/.eml 解析）
  check.py            規則校驗（欄位/附件/資格/衝突 + check_region 地區審查）
  extract.py          證據級抽取 + 跨源核對（Evidence/EvidenceSpan）
  evidence.py/money.py  欄位標籤與 HKD 金額解析
  review.py           評審彙總 + 校驗 + assess 狀態機 + review_draft
  track.py            台帳（Disbursement/PeriodicReport/管理報告；預警為純文字標記、無 emoji）
  pipeline.py         編排（region/privacy 參數、errors= 匯入、intake 注入偵測）
  region.py/privacy.py  多地區審查 / 去識別化（detect_script 支援 hant/hans/ja/ko/latin）
  script.py           字形標準化引擎（OpenCC s2hk/s2twp/t2s + 香港白名單 + 逐處定位）
  guard.py            安全護欄（注入偵測/輸出審查/不可信資料隔離）
  secrets.py          加密密鑰環（scrypt+HMAC，明文不落盤）
  auth.py             本地賬號 + HTTP Basic + 角色（P0-06/07）；accounts 的 OIDC 綁定（email／oidc_subject）與 plan_members 成員表
  oidc.py             OIDC discovery／JWKS／JWT 驗簽（RS256・ES256）／授權碼＋PKCE 換 token
  session.py          Web 會話存儲（token 只存 SHA-256、idle／absolute 雙期限、CSRF 常數比較、撤銷）
  access.py           兩層授權：計劃級（有效角色／可見計劃／backfill_plan_members）＋個案級可見性（can_view_case：授權表／指派模式）
  audit.py            只追加審計哈希鏈（audit_events／audit_seals、append／seal／verify／export_rows）
  blind.py            真盲評投影（身份代號化＋他人評分遮蔽；blind_projection／blind_application／blind_list_item／blind_traceability）
  migrate.py          P0-08 舊個案快照遷移（dry-run 預設、冪等；與 scripts/migrate_cases.py 兩套並存，後者含備份/verify/審計）
  semantic_eval.py    語義分類器留出集評估（種子語料口徑，caveat 隨報告）
  notice.py           結果通知草稿（收件人/主旨/正文/冪等鍵/回執聲明）+ transport（file・smtp・fake）
  delivery.py         通知持久佇列（notifications/notification_attempts）、CAS 狀態守衛、process_due 與背景 worker
  export.py           Excel 匯出
configs/program_demo.yaml     示範計劃（HK-ACC-2027）
configs/campus_pilot.yaml     校園試點計劃（第二套規則）
configs/regions/*.yaml        15 地區配置
web/                  前端（app.js/index.html/styles.css）；頂欄顯示姓名／角色／計劃數與登出，403 文案與無成員計劃的空狀態，Bearer 登入對話框
scripts/              check_language.py / benchmark.py / pitch_demo.py / vault_cli.py / migrate_cases.py（舊個案快照回填：備份＋verify＋審計） / migrate.py＋eval_semantic.py（模組化遷移與語義評估） / migrate_enterprise.py（企業信任遷移：成員回填＋創世審計＋覆核，預設 dry-run） / notice_worker.py（獨立通知 worker：常駐或 --once，結果回寫個案審計，--transport file 只寫 outbox、不查環境）
tests/                775 項測試（收集數；通過／跳過隨 opencc 與 E2E 環境浮動，詳見 §1；兩線全部回歸：test_roles/test_security/test_assignments/test_case_scope/test_write_scope_bypass/test_bulk_score_bypass/test_blind_*/test_page_consistency/test_migration/test_receipt/test_notice*/test_oidc/test_session/test_access/test_audit_chain/test_enterprise_api…；test_browser_e2e 默認 skip，設 GRANTFLOW_E2E=1 才跑）
docs/                 architecture.md / deployment.md / proposal-outline.md / RELEASE_NOTES_v1.0~v1.1
Dockerfile / docker-compose.yml  非 root 容器、/data 持久卷、健康檢查
deploy/               fly.toml / render.yaml 雲端部署範例
```

---

## 10. 接手第一天建議

1. `git switch main && git pull` → `python3.11 -m pytest tests -q`（收集 775；跳過數隨 opencc、E2E 與港紐是否同日浮動，詳見 §1；E2E 另設 `GRANTFLOW_E2E=1` 才跑）；異地啟動見 `docs/deployment.md`。
2. **企業信任**：先跑 `python scripts/migrate_enterprise.py --db <你的庫>` 看 dry-run 計畫，再 `--apply`、`--verify`（應回 0）；之後才啟動服務，並以不同角色驗證「看不到非成員計劃」。本機演示模式未配置 OIDC，仍以 Basic／`/api/auth/login` 取得身份。
3. 起 Web 工作台（臨時 DB），用不同角色賬號登入，驗證角色矩陣與**個案級授權**：operator 可收件但不可簽發、approver 才可簽發、finance 才可動台帳；reviewer 未獲指派時列表為空、直接開未指派個案應 403。
4. 載入示範申請，檢查 002 的「待複議」狀態、評審包導出、字形審計端點 `/api/script/audit` 與安全掃描 `/api/security/scan`。
5. 讀 [全面審評與改進清單](<C:/Users/25345/Documents/New project/GrantFlow_全面审评与改进清单.md>) 的 P0 表，認領剩餘的人工項（真實 IdP 對接、環境分離、備份演練、審計外部保存）。


> 本專案的核心原則：**證據可追溯、決定可重現、正式通知由人簽發**。改動時守住這三條。
