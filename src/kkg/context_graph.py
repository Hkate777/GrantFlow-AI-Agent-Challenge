"""輕量圖傳播上下文組裝（移植自 repo-graph-rag 思路，純 Python 無新依賴）。

為什麼需要
----------
``extract._model_input()`` 把文檔段落平鋪送模，跨文檔的「同字段／引用同一
金額或日期」關係丟失，模型看不到交叉證據。本模組把段落建成輕量圖，語義
種子經圖傳播重排，再按 token 預算組裝上下文，讓交叉證據更容易被看到。

預設關閉：``extract_fields()`` 僅在 ``GRANTFLOW_CONTEXT_GRAPH=1`` 時走新路徑，
預設仍走原本的 flat 路徑（行為逐位元組不變）。本模組本身不讀環境變數，
是否啟用由呼叫方決定。

能力邊界
--------
圖邊是**啟發式**（同字段／同文檔相鄰／同金額或日期），不是語意推論；
embedder 預設用 ``semantic_guard._tokens`` 的詞頻向量，可替換為自訂
``embed()``／``embed_node()`` 實作（例如日後接真實 embedding）。本模組只
影響「送給模型的段落順序與取捨」，不改抽取結果的佐證要求與安全閘門。
"""
from __future__ import annotations

import re
import zlib
from dataclasses import dataclass, field
from typing import Iterable, Protocol

from .evidence import FIELD_LABELS, source_spans
from .models import Document
from .money import parse_hkd
from .semantic_guard import _tokens

# 日期：yyyy-mm-dd / dd/mm/yyyy / yyyy年m月d日 等常見寫法。
_DATE_RE = re.compile(
    r"\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?|\d{1,2}[-/]\d{1,2}[-/]\d{4}"
)


@dataclass(frozen=True)
class ContextNode:
    """圖節點：一個段落（源於 ``source_spans``）。"""

    id: str
    doc_name: str
    locator: str
    text: str
    tokens: tuple[str, ...] = field(default_factory=tuple)

    @property
    def keys(self) -> tuple[str, ...]:
        """節點命中的字段標籤鍵（同字段邊依此判定）。"""
        lowered = self.text.casefold()
        return tuple(key for key, label in FIELD_LABELS.items()
                     if label.casefold() in lowered or key.replace("_", " ") in lowered)

    @property
    def amount(self) -> float | None:
        for token in re.findall(r"HK\$\s?[\d,]+(?:\.\d+)?|[\d,]+(?:\.\d+)?\s?港元",
                                self.text, flags=re.IGNORECASE):
            value = parse_hkd(token)
            if value is not None:
                return value
        return None

    @property
    def dates(self) -> frozenset[str]:
        return frozenset(match.group() for match in _DATE_RE.finditer(self.text))


@dataclass
class ContextGraph:
    """段落節點＋三類無向邊。"""

    nodes: list[ContextNode] = field(default_factory=list)
    edges: list[tuple[int, int, str]] = field(default_factory=list)

    def neighbors(self, index: int) -> list[int]:
        result: list[int] = []
        for a, b, _ in self.edges:
            if a == index:
                result.append(b)
            elif b == index:
                result.append(a)
        return result


def build_graph(docs: Iterable[Document]) -> ContextGraph:
    """把文檔段落建成圖：節點是段落，邊為同字段／同文檔相鄰／同金額或日期。"""
    nodes: list[ContextNode] = []
    for doc in docs:
        for span in source_spans(doc):
            text = span.text.strip()
            if not text:
                continue
            nodes.append(ContextNode(
                id=f"{doc.name}#{span.locator}",
                doc_name=doc.name, locator=span.locator, text=text,
                tokens=tuple(_tokens(text)),
            ))

    graph = ContextGraph(nodes=nodes)
    # 1) 同字段候選：兩節點命中同一 FIELD_LABELS 鍵。
    for i in range(len(nodes)):
        for j in range(i + 1, len(nodes)):
            shared = set(nodes[i].keys) & set(nodes[j].keys)
            if shared:
                graph.edges.append((i, j, "same_field"))
    # 2) 同文檔相鄰：source_spans 順序相鄰且同一文檔。
    for i in range(len(nodes) - 1):
        if nodes[i].doc_name == nodes[i + 1].doc_name:
            graph.edges.append((i, i + 1, "same_doc_adjacent"))
    # 3) 引用同一金額或日期。
    for i in range(len(nodes)):
        for j in range(i + 1, len(nodes)):
            amount_i, amount_j = nodes[i].amount, nodes[j].amount
            same_amount = amount_i is not None and amount_i == amount_j
            same_date = bool(nodes[i].dates & nodes[j].dates)
            if same_amount or same_date:
                graph.edges.append((i, j, "same_amount" if same_amount else "same_date"))

    # 同字段邊與同金額邊可能重複添加，去重（保留類型集合）
    seen: dict[tuple[int, int], list[str]] = {}
    deduped: list[tuple[int, int, str]] = []
    for a, b, kind in graph.edges:
        pair = (a, b)
        if kind in seen.get(pair, []):
            continue
        seen.setdefault(pair, []).append(kind)
        deduped.append((a, b, kind))
    graph.edges = deduped
    return graph


class Embedder(Protocol):
    """可插拔嵌入介面：與 repo-graph-rag 一致，日後可接真實 embedding。"""

    def embed(self, text: str) -> list[float]: ...

    def embed_node(self, node: ContextNode) -> list[float]: ...


_EMBED_DIM = 256


class TfidfEmbedder:
    """預設嵌入：固定維度詞頻 hashing 向量（與 ``semantic_guard._tokens`` 同源）。

    固定維度讓 ``embed()`` 與 ``embed_node()`` 輸出可直接比對餘弦；hashing 免
    維護全域詞表、離線確定，且維度與真實 embedding 一樣固定，日後替換實作
    無須改動檢索器。
    """

    def embed(self, text: str) -> list[float]:
        return self._vector(_tokens(text))

    def embed_node(self, node: ContextNode) -> list[float]:
        return self._vector(list(node.tokens))

    @staticmethod
    def _vector(tokens: list[str]) -> list[float]:
        vector = [0.0] * _EMBED_DIM
        for token in tokens:
            vector[zlib.crc32(token.encode("utf-8")) % _EMBED_DIM] += 1.0
        return vector


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = sum(x * x for x in a) ** 0.5
    norm_b = sum(y * y for y in b) ** 0.5
    return dot / (norm_a * norm_b) if norm_a and norm_b else 0.0


class GraphContextRetriever:
    """語義種子經圖傳播重排，按 token 預算組裝上下文。"""

    def __init__(self, graph: ContextGraph, *, embedder: Embedder | None = None,
                 propagate_steps: int = 2, decay: float = 0.5) -> None:
        self.graph = graph
        self.embedder: Embedder = embedder or TfidfEmbedder()
        self.propagate_steps = max(0, int(propagate_steps))
        self.decay = float(decay)

    def _seed_scores(self, query: str) -> list[float]:
        """種子分數：查詢與節點經 embedder 的餘弦相似度（可插拔）。"""
        query_vec = self.embedder.embed(query)
        return [_cosine(query_vec, self.embedder.embed_node(node))
                for node in self.graph.nodes]

    def retrieve(self, query: str, *, token_budget: int) -> list[ContextNode]:
        """依圖傳播後的分數排序，在 token 預算內選出段落。"""
        budget = max(0, int(token_budget))
        scores = self._seed_scores(query)
        # 圖傳播：每步把鄰居分數按比例彙入，模擬「同字段／交叉證據」的關聯。
        for _ in range(self.propagate_steps):
            updated = scores[:]
            for index, node in enumerate(self.graph.nodes):
                neighbor_boost = sum(scores[n] for n in self.graph.neighbors(index))
                updated[index] = scores[index] + self.decay * neighbor_boost
            scores = updated
        order = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)
        selected: list[ContextNode] = []
        used = 0
        for index in order:
            node = self.graph.nodes[index]
            cost = len(node.tokens)
            if used + cost > budget:
                continue
            selected.append(node)
            used += cost
        return selected
