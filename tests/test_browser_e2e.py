"""GrantFlow 真實瀏覽器端到端驗收（P1-16 基礎）。

執行方式（默認不跑，避免拖慢日常 pytest）：

    $env:GRANTFLOW_E2E = '1'
    python -m pytest tests/test_browser_e2e.py -q

邊界：
- 未設 ``GRANTFLOW_E2E=1`` 或未安裝 playwright 時整個模組 skip。
- 自行以真實子行程啟動 ``python app.py --port <空閒埠>``；``GRANTFLOW_DB`` 指向
  臨時目錄，teardown 一定終止子行程。不使用 8000/8010，也不觸碰已在跑的工作台。
- 只走真實 UI：HTTP Basic 由 browser context 的 http_credentials 提供，導航用 hash
  路由，示範個案經左欄「匯入示範個案」按鈕載入；斷言以使用者可見文字為主。
- 失敗時把每個角色頁面的截圖寫到 ``output/e2e/``（該目錄已在 .gitignore）並印出路徑。
- 通知派發段（P1-07/P1-08）以**檔案型 outbox** 驗證背景 worker：伺服器子行程顯式
  ``GRANTFLOW_WORKER=1``（conftest 為單元測試把 worker 關成 0）、
  ``GRANTFLOW_WORKER_INTERVAL=0.2``、``GRANTFLOW_OUTBOX_DIR=<臨時目錄>/outbox``；
  UI 出現「已寄出」後再檢查 outbox 真的寫出了 ``.eml``，全程不對外寄信。
"""

from __future__ import annotations

import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from email import policy as email_policy
from email.parser import BytesParser
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SHOTS = REPO / "output" / "e2e"

# 示範資料（data/demo）中的個案：初始狀態「待人工覆核」（有 needs_human 核查發現），
# 因此經辦須先登記人工覆核，主管才可簽發；本測試照真實流程走完，不改資料。
APP_ID = "APP-2027-001"
CASE_TITLE = "面向中小企的AI合規文書助手"
# 示範個案申請人電郵（data/demo/applications/app001/meta.json）：通知的收件人。
APPLICANT_EMAIL = "contact@qiming-tech.hk"

# 演示賬號口令一律 demo（src/kkg/auth.py ensure_defaults）。
REVIEWERS = (
    {
        "user": "reviewer_demo",
        "display": "評審員（演示）",
        "scores": {"創新性": 26, "可行性": 27, "團隊能力": 17, "社會價值": 16},
        "comment": "E2E：資料完整、路徑可行。",
    },
    {
        "user": "reviewer2_demo",
        "display": "評審乙（演示）",
        "scores": {"創新性": 24, "可行性": 26, "團隊能力": 18, "社會價值": 15},
        "comment": "E2E：同意，建議補數據合規細節。",
    },
)
CRITERIA_MAX = {"創新性": 30, "可行性": 30, "團隊能力": 20, "社會價值": 20}
MIN_REVIEWERS = 2  # configs/program_demo.yaml
# P0-05 收件回執編號：GF-YYYYMMDD-<8 位大寫十六進位>（舊個案才是 LEGACY-…）
RECEIPT_ID = re.compile(r"GF-\d{8}-[A-F0-9]{8}")


def _playwright_api():
    try:
        from playwright.sync_api import expect, sync_playwright
    except Exception:  # pragma: no cover - 環境缺套件時走 skip
        return None
    return sync_playwright, expect


PW = _playwright_api()

pytestmark = [
    pytest.mark.skipif(
        os.environ.get("GRANTFLOW_E2E") != "1",
        reason="未設 GRANTFLOW_E2E=1：略過真實瀏覽器 E2E（會啟動真實伺服器與 Chromium）。",
    ),
    pytest.mark.skipif(PW is None, reason="未安裝 playwright：略過真實瀏覽器 E2E。"),
]


# ---------- 測試夾具：真實伺服器與瀏覽器 ----------

def _free_port() -> int:
    """取一個空閒埠；明確避開 8000/8010（常被其他工作台佔用）。"""
    for _ in range(20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        if port not in {8000, 8010}:
            return port
    raise RuntimeError("找不到可用的空閒埠。")


def _tail(path: Path, limit: int = 4000) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[-limit:]
    except OSError:
        return "（無法讀取伺服器日誌）"


def _wait_until_ready(process: subprocess.Popen, base_url: str, log_path: Path,
                      timeout: float = 30.0) -> None:
    """輪詢 /healthz，最多 30 秒；子行程提早結束時帶上日誌尾部。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(
                f"GrantFlow 伺服器提早結束（退出碼 {process.returncode}）：\n{_tail(log_path)}")
        try:
            with urllib.request.urlopen(base_url + "/healthz", timeout=2) as response:
                if response.status == 200:
                    return
        except (urllib.error.URLError, OSError):
            time.sleep(0.2)
    raise RuntimeError(f"/healthz 於 {timeout:.0f} 秒內未就緒：\n{_tail(log_path)}")


@pytest.fixture(scope="module")
def live_server():
    workdir = Path(tempfile.mkdtemp(prefix="grantflow-e2e-"))
    log_path = workdir / "server.log"
    port = _free_port()
    env = {
        **os.environ,
        "GRANTFLOW_DB": str(workdir / "cases.sqlite3"),
        "GRANTFLOW_BOOTSTRAP_PASSWORD": "e2e-bootstrap-pass",
        # 通知派發：worker 明確開啟（conftest 為單元測試設 0），0.2 秒一輪，
        # 寄送端固定為檔案型 outbox——不觸外網、也不依賴 SMTP 設定。
        # transport 必須在這裡覆寫（不是 setdefault）：開發機殼層可能已設
        # GRANTFLOW_NOTICE_TRANSPORT=smtp 與 GRANTFLOW_OUTBOUND=1，沿用就會真的寄信。
        "GRANTFLOW_NOTICE_TRANSPORT": "file",
        "GRANTFLOW_OUTBOUND": "",
        "GRANTFLOW_OUTBOX_DIR": str(workdir / "outbox"),
        "GRANTFLOW_WORKER": "1",
        "GRANTFLOW_WORKER_INTERVAL": "0.2",
        "PYTHONIOENCODING": "utf-8",
    }
    base_url = f"http://127.0.0.1:{port}"
    with log_path.open("wb") as log:
        process = subprocess.Popen(
            [sys.executable, "app.py", "--port", str(port)],
            cwd=str(REPO), env=env, stdout=log, stderr=subprocess.STDOUT,
        )
        try:
            _wait_until_ready(process, base_url, log_path)
            print(f"[e2e] 真實伺服器已啟動：{base_url}（資料庫：{workdir / 'cases.sqlite3'}）")
            yield {"base_url": base_url, "workdir": workdir, "log_path": log_path}
        finally:
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=15)
            print(f"[e2e] 伺服器已終止（退出碼 {process.returncode}）；日誌：{log_path}")


@pytest.fixture(scope="module")
def browser():
    sync_playwright, _expect = PW
    with sync_playwright() as playwright:
        try:
            engine = playwright.chromium.launch()
        except Exception as error:  # pragma: no cover - 環境層失敗要高調
            pytest.fail(f"無法啟動 Chromium（playwright 已安裝但瀏覽器不可用）：{error}")
        try:
            yield engine
        finally:
            engine.close()


# ---------- 真實瀏覽器操作輔助 ----------

def _open_role(browser, base_url: str, username: str, password: str = "demo"):
    """以 HTTP Basic 憑據建立獨立 browser context（前端沒有登入表單）。"""
    context = browser.new_context(
        base_url=base_url,
        http_credentials={"username": username, "password": password},
        viewport={"width": 1366, "height": 960},
    )
    page = context.new_page()
    page.set_default_timeout(20000)
    return context, page


def _open_demo_case(page, expect) -> None:
    """由個案登記冊點入示範個案（等工作表載入完成）。"""
    page.goto("/")
    register = page.get_by_role("region", name="個案列表")
    expect(register).to_be_visible()
    row = page.locator("tr", has_text=APP_ID).first
    expect(row).to_be_visible()
    row.get_by_role("link", name=CASE_TITLE).click()
    expect(page.get_by_role("heading", name=CASE_TITLE, level=1)).to_be_visible()


def _open_review_tab(page, expect) -> None:
    tab = page.get_by_role("tab", name="評審與批核")
    tab.click()
    expect(tab).to_have_attribute("aria-selected", "true")


def _wait_for_notice_state(page, expect, label: str, *, timeout_ms: int = 15000) -> None:
    """等背景 worker 推進通知狀態：個案頁不會自己刷新，故輪詢重載並重開分頁。

    單用 ``expect(...).to_be_visible(timeout=…)`` 只會等 DOM 變化；「已寄出」是伺服器端
    worker（``GRANTFLOW_WORKER_INTERVAL=0.2``）非同步寫入的結果，頁面必須重新取資料
    才看得到，因此在期限內反覆「重載 → 開分頁 → 檢查狀態」。
    """
    deadline = time.monotonic() + timeout_ms / 1000
    while True:
        badge = page.get_by_text(label)
        if badge.count():
            expect(badge.first).to_be_visible()
            return
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"{timeout_ms / 1000:.0f} 秒內未見通知狀態「{label}」；"
                f"頁面文字（節錄）：{page.locator('body').inner_text()[:800]}")
        page.reload()
        _open_demo_case(page, expect)
        page.get_by_role("tab", name="通知與派發").click()
        # 分頁是非同步載入：先等面板真的畫出來，下一輪的狀態檢查才有意義。
        expect(page.get_by_role("heading", name="通知與派發")).to_be_visible()


def _panel_by_heading(page, expect, title: str):
    """以使用者可見的面板標題框定區塊（section 只是版面結構，不是內部 class）。"""
    heading = page.get_by_role("heading", name=title)
    expect(heading).to_be_visible()
    return page.locator("section", has=heading)


def _expect_signoff_requirement(page, expect, badge_text: str | None = None) -> None:
    """P1-05「簽發要求」面板：批核前後都應顯示評委最低人數。"""
    panel = _panel_by_heading(page, expect, "簽發要求")
    expect(panel.get_by_text(re.compile(rf"評委最低人數：\s*{MIN_REVIEWERS}\s*名"))).to_be_visible()
    if badge_text:
        expect(panel.get_by_text(badge_text, exact=True)).to_be_visible()


def _pair_value(panel, expect, label: str):
    """pairs() 產生的 dt/dd 配對：取指定標籤右邊的使用者可見值。"""
    term = panel.get_by_text(label, exact=True)
    expect(term).to_be_visible()
    return term.locator("xpath=following-sibling::dd[1]")


def _download_receipt(page, expect, workdir: Path, receipt_id: str, label: str) -> None:
    """按「下載回執」取得真實 HTTP 附件，檢查檔名與內容（回執不代表受理）。"""
    target = workdir / f"receipt-{label}.txt"
    with page.expect_download() as downloading:
        page.get_by_role("link", name="下載回執").click()
    download = downloading.value
    assert download.suggested_filename.endswith(".txt"), download.suggested_filename
    assert download.suggested_filename == f"{receipt_id}.txt", download.suggested_filename
    download.save_as(str(target))
    body = target.read_text(encoding="utf-8")
    assert receipt_id in body, body[:400]
    assert "不代表受理" in body, body[:400]
    print(f"[e2e] 已下載回執（{label}）：{target}（{len(body)} 字元）")


def _assign_reviewer(page, expect, reviewer: dict) -> None:
    """經辦在「評審與批核」以指派表單指派一名評審。"""
    page.get_by_role("button", name="指派評審").click()
    try:
        expect(page.get_by_role("heading", name="指派評審")).to_be_visible(timeout=5000)
    except AssertionError:
        if page.get_by_text("[object Promise]").count():
            pytest.fail("「指派評審」表單未渲染：頁面出現 [object Promise]（async editor 被當成 DOM 節點），無法指派評審。")
        raise
    select = page.get_by_label("評審賬號")
    expect(select).to_be_visible()
    select.select_option(label=f"{reviewer['display']}（{reviewer['user']}）")
    page.get_by_role("button", name="確認指派").click()
    expect(page.locator("#notices")).to_contain_text("已指派評審")
    expect(page.get_by_role("cell", name=reviewer["display"])).to_be_visible()


def _submit_review(page, expect, reviewer: dict) -> None:
    """被指派評審：申報無利益衝突 → 填寫並提交本人評分。"""
    expect(page.get_by_text("我的評審任務")).to_be_visible()
    expect(page.get_by_text("你尚未被指派此個案")).to_have_count(0)
    task_panel = _panel_by_heading(page, expect, "我的評審任務")
    expect(task_panel.get_by_text("已指派", exact=True)).to_be_visible()  # 狀態須顯示實際值，不是「—」

    page.get_by_role("button", name="申報無利益衝突").click()
    expect(page.get_by_role("heading", name="申報無利益衝突")).to_be_visible()
    page.get_by_role("button", name="確認申報").click()
    expect(page.locator("#notices")).to_contain_text("已記錄利益申報")
    expect(page.get_by_role("cell", name="已申報無衝突")).to_be_visible()
    expect(task_panel.get_by_text("已申報無衝突", exact=True)).to_be_visible()
    expect(task_panel.get_by_text("—", exact=True)).to_have_count(0)

    page.get_by_role("button", name="填寫我的評分").click()
    expect(page.get_by_role("heading", name="我的評分")).to_be_visible()
    for criterion, value in reviewer["scores"].items():
        label = re.compile(rf"^{re.escape(criterion)}（滿分 {CRITERIA_MAX[criterion]}）$")
        page.get_by_label(label).fill(str(value))
    page.get_by_label("評審意見（選填）").fill(reviewer["comment"])
    page.get_by_role("button", name="提交評分").click()
    expect(page.locator("#notices")).to_contain_text("已提交本人評分")
    expect(page.get_by_role("cell", name="已評分").first).to_be_visible()
    expect(page.get_by_role("cell", name=reviewer["display"]).first).to_be_visible()
    expect(task_panel.get_by_text("已評分", exact=True)).to_be_visible()
    expect(task_panel.get_by_text("—", exact=True)).to_have_count(0)
    _save_screenshot(page, f"{reviewer['user']}-after-submit")


def _save_screenshot(page, label: str) -> Path | None:
    SHOTS.mkdir(parents=True, exist_ok=True)
    path = SHOTS / f"{time.strftime('%Y%m%d-%H%M%S')}-{label}.png"
    try:
        page.screenshot(path=str(path), full_page=True)
    except Exception as error:  # pragma: no cover - 截圖失敗不應掩蓋原錯誤
        print(f"[e2e] 截圖失敗（{label}）：{error}")
        return None
    print(f"[e2e] 截圖：{path}")
    return path


# ---------- 端到端流程 ----------

def test_grantflow_review_to_signed_decision(live_server, browser):
    """operator 收件/指派 → 兩名評審申報與評分 → 經辦覆核 → 主管簽發 → 通知派發 → 盲評解除。"""
    expect = PW[1]
    base_url = live_server["base_url"]
    contexts: list = []
    pages: dict[str, object] = {}

    def open_as(label: str, username: str):
        context, page = _open_role(browser, base_url, username)
        contexts.append(context)
        pages[label] = page
        return page

    try:
        # 1. operator：首頁載入 + 匯入示範個案
        operator = open_as("operator", "demo")
        operator.goto("/")
        expect(operator).to_have_title(re.compile("GrantFlow"))
        expect(operator.get_by_role("link", name="GrantFlow 個案登記冊")).to_be_visible()
        expect(operator.get_by_role("heading", name="申請個案", level=1)).to_be_visible()
        expect(operator.get_by_role("region", name="個案列表")).to_be_visible()
        expect(operator.get_by_text("登記冊未有個案")).to_be_visible()

        # 左欄導覽的「匯入示範個案」按鈕（空狀態另有一個同名按鈕，故以導覽區定位）
        operator.get_by_role("complementary", name="工作台導覽").get_by_role(
            "button", name="匯入示範個案").click()
        expect(operator.locator("#notices")).to_contain_text("已匯入")
        register = operator.get_by_role("region", name="個案列表")
        expect(register).to_contain_text(APP_ID)
        expect(register).to_contain_text(CASE_TITLE)

        # 2. operator：開啟個案 → 概覽「申請內容」的收件回執（P0-05）→ 下載回執
        _open_demo_case(operator, expect)
        expect(operator.get_by_text("待人工覆核").first).to_be_visible()
        overview = _panel_by_heading(operator, expect, "申請內容")
        receipt_cell = _pair_value(overview, expect, "回執編號")
        expect(receipt_cell).to_have_text(RECEIPT_ID)  # 臨時 DB 新種子應為 GF-…，不是 LEGACY-…
        receipt_id = receipt_cell.inner_text().strip()
        received_cell = _pair_value(overview, expect, "收件時間（計劃時區）")
        expect(received_cell).to_have_text(re.compile(
            r"\d{4}年\d{1,2}月\d{1,2}日\s*(?:上午|下午)?\d{1,2}:\d{2}（Asia/Hong_Kong）"))
        deadline_cell = _pair_value(overview, expect, "截止判定")
        expect(deadline_cell).to_have_text(re.compile(
            r"(?:截止前收到|已過截止日|無法判定收件日期|計劃未設定截止日)"
            r"（截止 \d{4}-\d{2}-\d{2}，Asia/Hong_Kong）"))
        _download_receipt(operator, expect, live_server["workdir"], receipt_id, "operator")
        _save_screenshot(operator, "operator-receipt-overview")

        # 3. operator：「評審與批核」→ 指派兩名評審
        _open_review_tab(operator, expect)
        expect(operator.get_by_text("評審指派與利益申報")).to_be_visible()
        expect(operator.get_by_role("button", name="指派評審")).to_be_visible()
        for reviewer in REVIEWERS:
            _assign_reviewer(operator, expect, reviewer)
        expect(operator.get_by_text("已指派", exact=True)).to_have_count(len(REVIEWERS))

        # 4. reviewer_demo：看到「我的評審任務」→ 申報無衝突 → 提交評分；同樣可下載本案回執
        reviewer_page = open_as("reviewer_demo", REVIEWERS[0]["user"])
        _open_demo_case(reviewer_page, expect)
        _open_review_tab(reviewer_page, expect)
        expect(reviewer_page.get_by_text("加權總分")).to_have_count(0)  # 簽發前盲評
        _submit_review(reviewer_page, expect, REVIEWERS[0])
        _download_receipt(reviewer_page, expect, live_server["workdir"], receipt_id, "reviewer_demo")

        # 5. reviewer2_demo：同樣申報與提交（第二份有效評分）
        reviewer2_page = open_as("reviewer2_demo", REVIEWERS[1]["user"])
        _open_demo_case(reviewer2_page, expect)
        _open_review_tab(reviewer2_page, expect)
        _submit_review(reviewer2_page, expect, REVIEWERS[1])

        # 6. operator：狀態推進；既有 needs_human 發現須先登記人工覆核
        operator.reload()
        expect(operator.get_by_role("heading", name=CASE_TITLE, level=1)).to_be_visible()
        _open_review_tab(operator, expect)
        expect(operator.get_by_role("cell", name="已評分")).to_have_count(len(REVIEWERS))
        expect(operator.get_by_text("加權總分（滿分 100）")).to_be_visible()
        expect(operator.get_by_role("cell", name="Prof. Chan")).to_be_visible()
        expect(operator.get_by_role("cell", name="Dr. Lee")).to_be_visible()
        for reviewer in REVIEWERS:
            expect(operator.get_by_role("cell", name=reviewer["display"]).first).to_be_visible()
        _expect_signoff_requirement(operator, expect)  # 批核前可見「評委最低人數」
        expect(operator.get_by_text("待人工覆核").first).to_be_visible()

        operator.get_by_role("button", name="登記人工覆核").click()
        expect(operator.get_by_role("heading", name="登記人工覆核")).to_be_visible()
        operator.get_by_label("覆核人").fill("本機演示員")
        operator.get_by_label("覆核結果及理由").fill("E2E：已覆核名稱矛盾與疑似重複，維持原判。")
        operator.get_by_role("button", name="確認覆核").click()
        expect(operator.locator("#notices")).to_contain_text("已登記人工覆核")
        expect(operator.get_by_text("待批核").first).to_be_visible()
        expect(operator.get_by_text("人工覆核記錄")).to_be_visible()

        # 7. approver_demo：作出批核 → 簽發成功
        approver = open_as("approver_demo", "approver_demo")
        _open_demo_case(approver, expect)
        _open_review_tab(approver, expect)
        expect(approver.get_by_text("評審摘要")).to_be_visible()
        expect(approver.get_by_text("加權總分（滿分 100）")).to_be_visible()
        _expect_signoff_requirement(approver, expect)  # 批核前斷言
        expect(approver.get_by_role("button", name="作出批核")).to_be_visible()

        approver.get_by_role("button", name="作出批核").click()
        expect(approver.get_by_role("heading", name="作出批核")).to_be_visible()
        approve_choice = approver.get_by_label("批核申請")
        expect(approve_choice).to_be_enabled()
        approve_choice.check()
        approver.get_by_label("批核人").fill("主管（演示）")
        approver.get_by_label("批核理由").fill("E2E：評分達標，同意批核。")
        approver.get_by_role("button", name="確認批核結果").click()
        expect(approver.locator("#notices")).to_contain_text("已登記批核結果")
        expect(approver.get_by_text("已批核").first).to_be_visible()
        expect(approver.get_by_text("批核記錄")).to_be_visible()
        expect(approver.get_by_text("E2E：評分達標，同意批核。")).to_be_visible()
        expect(approver.get_by_text("結果通知稿")).to_be_visible()
        _expect_signoff_requirement(approver, expect, badge_text="已簽發")  # 批核後斷言
        expect(approver.get_by_text("個案已簽發，評審記錄已鎖定。")).to_be_visible()

        # 8. operator：簽發後「通知與派發」→ 預覽草稿 → 確認派發（檔案型 outbox，不觸外網）
        operator.reload()
        expect(operator.get_by_role("heading", name=CASE_TITLE, level=1)).to_be_visible()
        notice_tab = operator.get_by_role("tab", name="通知與派發")
        expect(notice_tab).to_be_visible()
        notice_tab.click()
        expect(notice_tab).to_have_attribute("aria-selected", "true")
        expect(operator.get_by_text("尚未派發")).to_be_visible()

        operator.get_by_role("button", name="預覽並派發").click()
        preview = _panel_by_heading(operator, expect, "派發預覽")
        # 收件人必須是示範申請人的真實電郵，不是佔位文字（預覽＝實際將寄出的草稿）
        expect(_pair_value(preview, expect, "收件人")).to_have_text(APPLICANT_EMAIL)
        subject = _pair_value(preview, expect, "主旨")
        expect(subject).to_contain_text("申請結果通知")
        expect(subject).to_contain_text(APP_ID)
        operator.get_by_role("button", name="確認派發").click()
        expect(operator.locator("#notices")).to_contain_text("已排入派發佇列")
        _save_screenshot(operator, "operator-notice-queued")

        # 9. 背景 worker 把佇列寫進檔案型 outbox：UI 出現「已寄出」（非同步，最多等 15 秒）
        _wait_for_notice_state(operator, expect, "已寄出")
        _save_screenshot(operator, "operator-notice-sent")
        # 狀態是 API 端可見的結果；這裡另外證明 worker 真的寫出了 .eml（不只是排隊）
        outbox = live_server["workdir"] / "outbox"
        emls = sorted(outbox.glob("*.eml"))
        assert emls, f"檔案型 outbox 沒有寫出任何 .eml：{outbox}"
        parsed = {path.name: BytesParser(policy=email_policy.default).parsebytes(path.read_bytes())
                  for path in emls}
        matched = [name for name, message in parsed.items()
                   if APPLICANT_EMAIL in str(message["To"] or "")
                   and APP_ID in str(message["Subject"] or "")]
        assert matched, (
            "outbox 的 .eml 不含申請人電郵與申請編號："
            + "；".join(f"{name} To={message['To']!r} Subject={message['Subject']!r}"
                       for name, message in parsed.items()))
        sent_mail = parsed[matched[0]]
        assert "申請結果通知" in str(sent_mail["Subject"] or ""), sent_mail["Subject"]
        assert "不代表受理" in sent_mail.get_content(), "通知正文缺回執聲明"
        print(f"[e2e] 通知已寫入檔案型 outbox：{outbox}（{len(emls)} 個 .eml，含 {matched[0]}）")

        # 10. reviewer_demo：簽發後再看同一個案 → 盲評解除；派發入口按角色隱藏
        reviewer_page.reload()
        expect(reviewer_page.get_by_role("heading", name=CASE_TITLE, level=1)).to_be_visible()
        # 這裡只驗證 UI 可見性（分頁與左欄入口都不渲染）；服務端 403 的角色矩陣由
        # tests/test_notice_api.py 覆蓋（本測試不重複打 API 權限）。
        expect(reviewer_page.get_by_role("tab", name="通知與派發")).to_have_count(0)
        expect(reviewer_page.get_by_role("link", name="通知派發")).to_have_count(0)
        _open_review_tab(reviewer_page, expect)
        expect(reviewer_page.get_by_text("已批核").first).to_be_visible()
        expect(reviewer_page.get_by_text("加權總分（滿分 100）")).to_be_visible()
        expect(reviewer_page.get_by_text("個別評分")).to_be_visible()
        for name in ("Prof. Chan", "Dr. Lee", REVIEWERS[0]["display"], REVIEWERS[1]["display"]):
            expect(reviewer_page.get_by_role("cell", name=name).first).to_be_visible()
        # 個案頁的 cleanTodo 會移除編號前綴，避免重複顯示。
        duplicate_prefix = re.compile(rf"\[{re.escape(APP_ID)}\]\s*\[{re.escape(APP_ID)}\]")
        expect(reviewer_page.get_by_text(duplicate_prefix)).to_have_count(0)
        expect(reviewer_page.get_by_text("歸檔評審資料包與審計日誌",
                                        exact=True)).to_be_visible()

        # operator 的頁面此時停在「通知與派發」分頁（已寄出），截圖標籤照實命名。
        _save_screenshot(operator, "operator-after-notice-dispatch")
        _save_screenshot(approver, "approver-signed-case")
        _save_screenshot(reviewer_page, "reviewer-after-sign")
    except BaseException:
        for label, page in pages.items():
            try:
                print(f"[e2e] 失敗頁面：{label} → {page.url}")
                print(f"[e2e] 頁面文字（節錄）：{page.locator('body').inner_text()[:1200]}")
            except Exception:
                pass
            _save_screenshot(page, f"FAIL-{label}")
        raise
    finally:
        for context in contexts:
            context.close()

def test_bearer_login(browser, live_server):
    _, expect = PW
    page = browser.new_page(extra_http_headers={"X-GrantFlow-Auth": "bearer"})
    page.set_default_timeout(5000)
    try:
        with page.expect_response("**/api/auth/me") as anonymous:
            page.goto(live_server["base_url"])
        assert anonymous.value.status == 401
        assert anonymous.value.headers["www-authenticate"].startswith("Bearer")
        page.locator("#auth-toggle").click()
        page.get_by_placeholder("賬號").fill("admin")
        page.get_by_placeholder("口令").fill("e2e-bootstrap-pass")
        with page.expect_response("**/api/auth/me") as me:
            page.locator("#login-backdrop button.primary").click()
        assert me.value.status == 200
        expect(page.get_by_role("button", name="登出", exact=True)).to_be_visible()
        expect(page.locator(".result-count")).to_be_visible()
        requests = []
        page.on("request", lambda req: requests.append(req.url))
        page.reload()
        expect(page.get_by_role("button", name="登出", exact=True)).to_be_visible()
        expect(page.locator(".result-count")).to_be_visible()
        assert sum(url.endswith("/api/cases") for url in requests) == 1
        page.locator("#identity button").click()
        expect(page.locator("#auth-toggle")).to_be_visible()
    finally:
        page.close()
