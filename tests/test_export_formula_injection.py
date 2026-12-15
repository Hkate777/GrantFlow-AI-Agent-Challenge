"""Excel 公式注入防護：申請人可控欄位不得以公式寫入試算表（先紅後綠）。"""
from __future__ import annotations

from pathlib import Path

import openpyxl

from kkg.export import export_workbook
from kkg.models import Application
from kkg.program import Program

BASE = Path(__file__).resolve().parent.parent
PAYLOADS = ["=1+1", "+SUM(1,2)", "-1+1", "@SUM(A1)", "\t=1+1", "\r=1+1"]


def _workbook(tmp_path, titles):
    prog = Program.load(BASE / "configs" / "program_demo.yaml")
    apps = [Application(app_id=f"APP-{i:03d}", program=prog.program_id, title=t,
                        applicant="測試申請者", email="a@example.test")
            for i, t in enumerate(titles, 1)]
    out = export_workbook(prog, apps, {}, {}, tmp_path / "summary.xlsx")
    return openpyxl.load_workbook(out)


def test_malicious_title_not_written_as_formula(tmp_path):
    wb = _workbook(tmp_path, PAYLOADS)
    # 逐一檢查所有 sheet 的所有儲存格：不得有任何 cell 的 data_type 是 'f'。
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                assert cell.data_type != "f", (
                    f"{ws.title}!{cell.coordinate} 被寫成公式：{cell.value!r}")


def test_full_calc_on_load_disabled(tmp_path):
    wb = _workbook(tmp_path, ["正常項目名稱"])
    assert wb.calculation is not None
    assert wb.calculation.fullCalcOnLoad is False


def test_benign_numeric_score_still_numeric(tmp_path):
    """防護不得把合法數值欄位（問題數等）變成文字。"""
    wb = _workbook(tmp_path, ["正常項目名稱"])
    ws = wb["申請總覽"]
    # F 欄（問題數）應仍為整數 0。
    assert ws["F2"].value == 0
    assert ws["F2"].data_type != "s"
