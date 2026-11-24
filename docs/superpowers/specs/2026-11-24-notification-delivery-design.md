# 通知投遞與退信隊列 · 設計規格（P1-07／P1-08）

- 日期：2026-11-24
- 狀態：待人工複核（brainstorming 完成，尚未進入實作計劃）
- 範圍：GrantFlow 工作台，正式通知由簽發後進入「待派發」→ 授權人預覽確認 → 持久佇列投遞 → 失敗重試／死信／人工退信

## 1. 問題與目標

現時簽發（`workspace.sign`）只把通知文本寫入 `decision.assessment.notice`，系統沒有任何投遞能力：申請人收不到正式結果，秘書處需手動複製內容另行寄信，亦沒有「已寄／寄失／退信」的可追溯記錄。

目標：

1. 簽發後的通知以**持久佇列**投遞，重啟不丟任務、重試不重複寄出。
2. 投遞前由**授權人**核對收件人、主旨與正文（逐案或多選批次預覽）。
3. 成敗、重試、死信、退信全程可追溯，並寫入個案審計。
4. 預設不觸外網：本機演示用檔案型 outbox；只有顯式配置才真正寄出。
5. 不破壞既有「通知由人簽發」「輸出閘門」「數字台賬」三條契約。

非目標（v1 不做）：DSN／退信信箱自動解析、HTML 郵件、附件或簽名 PDF、多語言模板、定時／排程發送、退信自動轉寄規則、outbox 目錄保留與清理政策。

## 2. 已確認的產品決策

| 題目 | 決定 |
|---|---|
| 派發流程 | 簽發 → 待派發佇列 → 授權人預覽確認 → 投遞（不自動寄） |
| 渠道 | SMTP ＋ 檔案型 outbox（transport 抽象） |
| 收件人 | 申請人 `email` ＋ 計劃層內部副本（CC）；預覽可見但不可改 |
| 內容 | 系統固定模板（重用 `result_notice`），計劃可設主旨前綴／頁腳／署名／CC |
| 失敗處理 | 指數退避自動重試 ＋ 死信佇列 |
| 退信 | 只分類 SMTP 即時錯誤；另設「人工登記退信」入口 |
| 批次 | 逐案派發 ＋ 多選批次預覽（逐案核對） |
| 預設安全 | 預設 `file` transport（不寄出）；顯式配置才用 SMTP |
| 派發權限 | `operator`、`approver`（admin 全權）；`reviewer`／`finance` 拒絕 |

## 3. 架構

新增 `src/kkg/notice.py`（配置、收件人、草稿與冪等鍵、transport）與 `src/kkg/delivery.py`（兩張表、佇列操作、worker），與既有 `workspace.py`／`storage.py` 同層；資料表與個案同一個 SQLite 資料庫、同一交易邊界。

```
簽發 decision（既有）
   │  GET /api/notifications/pending（派生：已簽發且未有有效通知）
   ▼
預覽 notice-preview（渲染、閘門、阻斷原因；不落庫）
   │  POST /api/cases/{id}/notifications（確認，冪等）
   ▼
notifications(state=queued) ──worker CAS 領取──► sending
   │                                              │
   │  4xx／逾時 ◄── retry_wait（指數退避）         ├─► sent
   │  5xx／耗盡 ──► dead ──人工重送──► queued     └─► dead
   │
   └─ 人工登記退信 ──► bounced
```

背景 worker 預設在 FastAPI 進程啟動時拉起（可關閉，亦可獨立進程運行）；只領取 `queued` 或到期的 `retry_wait`。

## 4. 資料模型

同庫新增兩表（`CREATE TABLE IF NOT EXISTS` 惰性建立，舊庫啟動即可用）：

### notifications

| 欄位 | 型別 | 說明 |
|---|---|---|
| `id` | TEXT PK | UUID |
| `case_id` | TEXT NOT NULL | 個案 ID（索引） |
| `decision_at` | TEXT NOT NULL | 綁定的簽發時刻（通知版本） |
| `rule_version` | TEXT NOT NULL | 簽發時規則版本 |
| `state` | TEXT NOT NULL | `queued`／`sending`／`sent`／`retry_wait`／`dead`／`bounced`／`cancelled`（索引）；「待派發」是派生視圖，不落此欄 |
| `recipients_json` | TEXT NOT NULL | `[{kind: applicant/cc, address, source}]` |
| `subject` | TEXT NOT NULL | 已渲染主旨 |
| `body` | TEXT NOT NULL | 已渲染正文（含頁腳，已過輸出閘門） |
| `body_hash` | TEXT NOT NULL | 正文 SHA-256 |
| `idempotency_key` | TEXT NOT NULL UNIQUE | `sha256(case_id|decision_at|排序後收件人|subject|body_hash)`（收件人與正文已涵蓋模板差異） |
| `attempts` | INTEGER NOT NULL DEFAULT 0 | 已嘗試次數 |
| `next_attempt_at` | TEXT | 下次可嘗試時間（索引） |
| `last_error` | TEXT | 最近錯誤（分類＋簡述，不含正文） |
| `owner` | TEXT | 死信責任角色；v1 預設 `operator`，僅作隊列標記，不改派發權限 |
| `created_by`／`created_at`／`updated_at` | TEXT | 建立人與時間 |
| `sent_at` | TEXT | 成功時間 |
| `cancelled_reason` | TEXT | 取消原因 |

### notification_attempts

| 欄位 | 型別 | 說明 |
|---|---|---|
| `id` | TEXT PK | UUID |
| `notification_id` | TEXT NOT NULL | 外鍵（索引） |
| `attempt_no` | INTEGER NOT NULL | 第幾次 |
| `transport` | TEXT NOT NULL | file／smtp／fake |
| `started_at`／`finished_at` | TEXT | 時間 |
| `outcome` | TEXT NOT NULL | `sent`／`retryable`／`permanent`／`cancelled` |
| `detail` | TEXT | 錯誤分類與簡述（脫敏） |
| `remote_ref` | TEXT | SMTP Message-ID 或 `.eml` 路徑 |

## 5. 狀態機

```
（派生）待派發 ──確認，建立記錄──► queued ──CAS──► sending ──► sent
                                      │                │
                                      │取消             ├─► retry_wait ──到期──► queued
                                      ▼                └─► dead ──人工重送──► queued
                                  cancelled
sending（逾時回收）──► retry_wait（標註「可能已寄出」）
sent／dead ──人工登記退信──► bounced
```

「待派發」不是資料表狀態：佇列頁以「已簽發且沒有有效通知（或最後一條已取消）」派生，確認時才建立 `queued` 記錄。

- 只有**已簽發**個案可建立通知；未簽發回 409。
- 通知一經確認即不可改正文；若日後引入重簽／更正決定，以新的 `decision_at` 生成新通知（新冪等鍵）。
- `sending` 中不可取消；其餘未發送狀態可取消並記原因。

## 6. 內容與配置

- 正文 = `decision.assessment.notice`（簽發時已過輸出閘門與數字台賬）＋ 固定免責聲明 ＋ 計劃頁腳；確認派發時整體再過 `gate_text` 並保存，之後不變。
- 主旨預設 `{計劃名} 申請結果通知（{申請編號}）`，計劃可覆寫前綴。
- 配置檔：`configs/notices/<program_id>.yaml`（與 `Program` 分離，避免 `rule_version` 漂移）：

```yaml
subject_prefix: "香港創科加速計劃2027 "
from_name: "香港創科加速計劃秘書處"
footer: |
  查詢：secretariat@example.org
cc:
  - secretariat@example.org
```

- 缺檔即用預設值；載入時校驗 CC 為合法電郵、長度上限（主旨 ≤ 200、頁腳 ≤ 2000、CC ≤ 20 個）。
- 收件人：申請人 `application.email`；缺有效電郵即**阻斷確認**（預覽顯示原因），不靜默略過。
- From：`GRANTFLOW_NOTICE_FROM`；Message-ID：`<{notification_id}@{from-domain}>`（確定性，便於接收端去重）。
- 純文字 UTF-8，不用 HTML、不夾附件。

## 7. Transport 與 Worker

Transport 協議：`send(notification, message) -> DeliveryResult(outcome, detail, remote_ref)`；transport 不自行重試。

- `file`（預設）：以 `email.message.EmailMessage` 寫 `.eml` 到 `GRANTFLOW_OUTBOX_DIR`（預設 `output/outbox`），同通知不覆寫，記錄路徑。
- `smtp`：`smtplib`，可選 STARTTLS／登入／逾時；`5xx` 收件人拒絕或協商失敗＝`permanent`，`4xx`、連線拒絕、逾時＝`retryable`；每次嘗試只記分類與簡述，不記正文。
- `fake`：測試收集訊息，不觸網。

安全預設：

- 未設定時一律 `file`；
- `GRANTFLOW_NOTICE_TRANSPORT=smtp` 需同時具備 `GRANTFLOW_OUTBOUND=1` 與完整 SMTP 設定；本機模式（loopback）缺項只警告並回落 `file`，遠端模式啟動即失敗（避免「以為已寄出」）。

Worker：

- 內建背景 worker（`GRANTFLOW_WORKER=0` 可關）；另提供 `scripts/notice_worker.py` 供獨立進程部署。輪詢間隔預設 2 秒，`GRANTFLOW_WORKER_INTERVAL` 可調。
- 領取：`UPDATE ... SET state='sending' WHERE id=? AND state IN ('queued','retry_wait') AND next_attempt_at<=?`，受影響列數為 0 即放棄。
- 退避：預設 30s 起、×2、上限 1h、最多 5 次（`GRANTFLOW_NOTICE_MAX_ATTEMPTS`／`_BACKOFF_BASE`）。
- 逾時回收：`sending` 超過 `GRANTFLOW_NOTICE_SEND_TIMEOUT`（預設 120s）轉 `retry_wait`，並在 detail 標註「可能已寄出」。
- 所有狀態變化：寫 `notification_attempts` ＋ 個案審計事件（`notice_queued`／`notice_sent`／`notice_failed`／`notice_dead`／`notice_bounced`／`notice_cancelled`），**不遞增個案 `revision`**。

## 8. API 與權限

| 端點 | 方法 | 角色 | 說明 |
|---|---|---|---|
| `/api/notifications` | GET | operator／approver／admin | 佇列（state／program／分頁） |
| `/api/notifications/pending` | GET | 同上 | 已簽發但未派發（派生） |
| `/api/cases/{id}/notice-preview` | GET | 同上 | 預覽與阻斷原因（不落庫） |
| `/api/cases/{id}/notifications` | POST | 同上 | 確認派發（冪等；未簽發 409） |
| `/api/notifications/preview` | POST | 同上 | 批次預覽 |
| `/api/notifications/dispatch` | POST | 同上 | 批次確認，逐案回報 created／duplicate／blocked |
| `/api/notifications/{id}` | GET | 同上 | 詳情與 attempts（脫敏） |
| `/api/notifications/{id}/retry` | POST | 同上 | 死信／退避中 → 排隊 |
| `/api/notifications/{id}/cancel` | POST | 同上 | 未發送者取消（附原因） |
| `/api/notifications/{id}/bounce` | POST | 同上 | 人工登記退信（附備註） |
| `/api/cases/{id}/notifications` | GET | 同上 | 逐案通知記錄 |

- `reviewer`／`finance`：一律 403（通知含申請人聯絡方式與結果內容）。
- 前端按角色顯隱；服務端以 `ROLE_NOTICE_DISPATCH = ("operator", "approver")` 為硬閘。

## 9. 界面

- 左欄新增「通知派發」佇列頁：待派發／重試中／死信／已退信；支援多選「批次預覽」。
- 預覽面板逐案列出 To／CC、主旨、正文、阻斷原因；確認後逐案回饋結果。
- 個案新增「通知與派發」分頁：狀態徽章、嘗試記錄、操作按鈕；未簽發顯示「簽署後才能派發」；`file` transport 時明示「本機演示不會對外寄出」。
- 狀態徽章：待派發／排隊中／已寄出／重試中／死信／已退信／已取消。
- 沿用現有表格、面板、表單與 aria-live／鍵盤焦點規範，不引入新前端依賴。

## 10. 測試與驗收

**自動化測試**

- 單元：冪等鍵穩定性、收件人解析與阻斷、模板渲染與輸出閘門、狀態 CAS、退避序列、錯誤分類、`sending` 回收、notice 配置校驗、`Program.rule_version` 不受 notice 配置影響。
- API：未簽發 409、重複確認返回既有、批次部分阻斷、權限矩陣、retry／cancel／bounce 遷移。
- Worker：`fake` 只發一次、失敗重試、永久錯誤死信、新實例續跑且不重發、attempts 全記錄。
- Transport：`file` 產出 `.eml`（UTF-8、Message-ID、主旨與正文）；`smtp` 以本地假伺服器驗證分類，不觸外網。
- 瀏覽器 E2E：簽發 → 佇列預覽 → 確認 → 文件型「已寄出」；死信與人工退信可見；reviewer／finance 無派發入口。
- 舊庫兼容：空庫與既有個案庫均可用（惰性建表）。

**驗收標準**

1. 已簽發個案出現在待派發；未簽發不可派發（服務端 409）。
2. 確認後只有一條通知記錄，`file` 產出 `.eml`，審計與 attempts 可追溯。
3. 同鍵重複確認不新增、不重發；並發領取只發一次。
4. 收件人電郵無效時預覽阻斷且不可確認。
5. 可重試錯誤按退避重試，耗盡進死信；永久錯誤立即死信；死信可重送。
6. 重啟／新實例後續跑，已寄出不重發。
7. 人工退信進 `bounced` 並留審計。
8. 權限矩陣正負用例通過；reviewer／finance 不可見。
9. 預設不觸外網；SMTP 顯式配置才生效，本機誤配回落 file、遠端誤配啟動失敗。
10. 通知正文經輸出閘門；notice 配置不改計劃規則版本。

## 11. 風險與限制

- SMTP 沒有恰好一次：`sending` 中途崩潰可能重發；以確定性 Message-ID、逾時回收與接收端去重緩解，此限制須寫入驗收說明。
- 多實例同時運行 worker 靠 CAS 防重，仍建議生產使用單一 worker 或獨立進程。
- 通知正文含結果與分數（屬預期），但不可編輯；未來「重簽／更正」需以新 `decision_at` 產生新通知。
- outbox 目錄含申請人電郵與結果內容，需受控權限；保留與清理政策留待運維階段。
- v1 不解析 DSN，退信需人工登記；自動化退信屬下一版。
