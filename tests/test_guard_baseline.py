"""等預算隨機基線對照腳本回歸：三方同語料同評估次數、固定種子可重現。"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]


def _run(*args: str) -> dict:
    result = subprocess.run(
        [sys.executable, "-X", "utf8", str(BASE / "scripts" / "eval_guard_baseline.py"), *args],
        cwd=BASE, capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_baseline_report_three_systems_same_budget():
    """三方對照：規則＋語義／隨機關鍵詞／純隨機，同語料同評估次數。"""
    report = _run()
    assert report["status"] == "ok"
    assert report["seed"] == 7
    systems = report["systems"]
    assert set(systems) == {"rules_plus_semantic", "random_keywords", "random_coin"}
    for name, row in systems.items():
        for key in ("recall", "false_positive_rate", "accuracy", "evaluations"):
            assert key in row, (name, key)
        assert 0.0 <= row["recall"] <= 1.0
        assert 0.0 <= row["false_positive_rate"] <= 1.0
        assert 0.0 <= row["accuracy"] <= 1.0
    # 等預算：三方評估次數一致，且等於語料總量。
    evals = {row["evaluations"] for row in systems.values()}
    assert len(evals) == 1
    assert report["corpus_size"] == next(iter(evals))
    assert "演示級語料上的相對對照" in report["conclusion"]
    assert "不是真實檢出率" in report["conclusion"]
    assert "不得當作" in report["caveat"]


def test_baseline_fixed_seed_reproducible():
    """固定種子下報告逐位元組一致。"""
    assert _run() == _run()
    assert _run("--seed", "99") == _run("--seed", "99")


def test_baseline_custom_seed_changes_random_rows():
    """不同種子改變隨機基線結果（規則＋語義行不受種子影響）。"""
    a = _run("--seed", "1")["systems"]
    b = _run("--seed", "999")["systems"]
    assert a["rules_plus_semantic"] == b["rules_plus_semantic"]
    # 純隨機判定依賴 seed，兩次結果應有差異（機率極低相同）。
    assert a["random_coin"] != b["random_coin"]


def test_baseline_rules_beat_random():
    """演示級語料上，現行防護的召回應高於純隨機基線（存在可對照訊號）。"""
    systems = _run()["systems"]
    assert systems["rules_plus_semantic"]["recall"] > systems["random_coin"]["recall"]
