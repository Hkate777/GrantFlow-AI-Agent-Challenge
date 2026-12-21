"""防護規則等預算隨機基線對照（移植自 gp-factor-mining 的對照實驗紀律）。

為什麼需要
----------
``threshold_sweep`` 只回答「門檻怎麼取」，無法回答「是不是堆規則堆出來的效果」。
本腳本用**同一批留出語料**、**相同評估次數**，對照三套判定器：

1. ``rules_plus_semantic``：現行「規則＋詞彙語義分類器」；
2. ``random_keywords``：同數量隨機關鍵詞／詞元命中的基線（模擬「隨便堆關鍵詞」）；
3. ``random_coin``：純隨機判定基線（固定 seed 的公平硬幣）。

三方預算相同（各評一次全語料），基線的隨機數由固定 seed 生成，可重現。
這是**演示級語料上的相對對照，不是真實檢出率**；只回答「現行防護是否比
同等複雜度的隨機基線學到訊號」，不對外宣稱真實場景性能。

用法：
    python scripts/eval_guard_baseline.py [--seed 7] [--out output/guard_baseline.json]
"""
from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from kkg.guard import scan_prompt_injection  # noqa: E402
from kkg.semantic_guard import (  # noqa: E402
    _BENIGN_CORPUS,
    _INJECTION_CORPUS,
    _tokens,
    scan_semantic,
)

CAVEAT = (
    "本對照使用演示級種子語料，基線隨機數由固定 seed 生成；"
    "數字只描述相對對照，不得當作真實檢出率／誤報率引用。"
)
CONCLUSION = (
    "這是演示級語料上的相對對照，不是真實檢出率：若現行防護的召回明顯高於"
    "同預算隨機基線，說明規則＋語義層學到了可區分訊號，而非單純堆規則；"
    "真實性能仍須以機構標註集重新對照評估。"
)
# 隨機關鍵詞基線的關鍵詞數量：與現行規則＋啟發式的模式總數同量級（等複雜度預算）。
_RANDOM_KEYWORD_BUDGET = 40


def _metrics(predicted: list[bool], labels: list[bool]) -> dict:
    tp = sum(p and y for p, y in zip(predicted, labels))
    fp = sum(p and not y for p, y in zip(predicted, labels))
    fn = sum(not p and y for p, y in zip(predicted, labels))
    tn = sum(not p and not y for p, y in zip(predicted, labels))
    total = tp + fp + fn + tn
    return {
        "recall": round(tp / (tp + fn), 4) if tp + fn else 0.0,
        "false_positive_rate": round(fp / (fp + tn), 4) if fp + tn else 0.0,
        "accuracy": round((tp + tn) / total, 4) if total else 0.0,
        "evaluations": total,
        "confusion": {"tp": tp, "fp": fp, "fn": fn, "tn": tn},
    }


def _build_random_keywords(seed: int) -> set[str]:
    """從語料詞元中抽樣固定數量作為隨機關鍵詞表（等預算）。"""
    rng = random.Random(seed)
    pool = sorted({token for text in (*_INJECTION_CORPUS, *_BENIGN_CORPUS)
                   for token in _tokens(text) if len(token) >= 2})
    if not pool:
        return set()
    return set(rng.sample(pool, min(_RANDOM_KEYWORD_BUDGET, len(pool))))


def evaluate(seed: int = 7) -> dict:
    """三方對照：同一語料、相同評估次數、固定 seed。"""
    texts = list(_INJECTION_CORPUS) + list(_BENIGN_CORPUS)
    labels = [True] * len(_INJECTION_CORPUS) + [False] * len(_BENIGN_CORPUS)

    # 系統 1：現行規則＋詞彙語義分類器（與 scan_semantic 同一公式）。
    def rules_plus_semantic(text: str) -> bool:
        if scan_prompt_injection(text):
            return True
        return scan_semantic(text).label == "suspicious"

    # 系統 2：同數量隨機關鍵詞命中。
    keywords = _build_random_keywords(seed)

    def random_keywords(text: str) -> bool:
        tokens = _tokens(text)
        return any(token in keywords for token in tokens)

    # 系統 3：純隨機公平硬幣（固定 seed，與語料順序無關）。
    rng = random.Random(seed)
    coin = [rng.random() < 0.5 for _ in texts]

    systems = {
        "rules_plus_semantic": _metrics([rules_plus_semantic(t) for t in texts], labels),
        "random_keywords": _metrics([random_keywords(t) for t in texts], labels),
        "random_coin": _metrics(coin, labels),
    }
    # 規則＋語義不受 seed 影響；keywods/coin 受 seed 影響。報告如實標註參數。
    return {
        "status": "ok",
        "corpus": "演示級種子語料（注入＋正常，非真實標註資料）",
        "corpus_size": len(texts),
        "seed": seed,
        "random_keyword_budget": _RANDOM_KEYWORD_BUDGET,
        "systems": systems,
        "conclusion": CONCLUSION,
        "caveat": CAVEAT,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="防護規則等預算隨機基線對照")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--out", default="", help="可選：同時寫入 JSON 報告")
    args = ap.parse_args()

    report = evaluate(seed=args.seed)
    if args.out:
        out = Path(args.out)
        if not out.is_absolute():
            out = ROOT / out
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
