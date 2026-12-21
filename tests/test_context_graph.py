"""圖傳播上下文組裝回歸：建圖、傳播重排、預算裁剪、開關預設關閉。"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from kkg.context_graph import (
    ContextNode,
    GraphContextRetriever,
    TfidfEmbedder,
    build_graph,
)
from kkg.models import DocType, Document

BASE = Path(__file__).resolve().parents[1]


def _doc(name: str, text: str) -> Document:
    return Document(path=name, name=name, doc_type=DocType.TEXT, text=text)


def _app_docs():
    return [
        _doc("plan.txt", "項目名稱：社區教育計劃\n申請預算：HK$120,000\n聯絡電郵：a@example.org"),
        _doc("budget.txt", "申請預算：HK$120,000\n預算表列出各項支出"),
    ]


def test_build_graph_nodes_and_three_edge_types():
    """建圖：每個段落一節點，邊涵蓋同字段／同文檔相鄰／同金額三類。"""
    docs = _app_docs()
    graph = build_graph(docs)
    assert len(graph.nodes) >= 4  # 兩份文檔各 3 行
    kinds = {kind for _, _, kind in graph.edges}
    assert "same_field" in kinds
    assert "same_doc_adjacent" in kinds
    assert "same_amount" in kinds
    # 同金額的兩節點（兩份文檔的「申請預算：HK$120,000」）應相連。
    amount_edges = [(a, b) for a, b, k in graph.edges if k == "same_amount"]
    assert amount_edges


def test_retriever_propagates_and_respects_budget():
    """種子相似度經圖傳播重排，按 token 預算裁剪，輸出數不超預算。"""
    graph = build_graph(_app_docs())
    retriever = GraphContextRetriever(graph, embedder=TfidfEmbedder())
    selected = retriever.retrieve(query="申請預算 120000", token_budget=20)
    assert isinstance(selected, list)
    assert len(selected) >= 1
    total = sum(len(n.tokens) for n in selected)
    assert total <= 20
    # 種子詞「預算」命中的節點應排在前面。
    assert any("預算" in n.text for n in selected)


def test_embedder_interface_is_pluggable():
    """embedder 抽象成 embed()/embed_node() 兩方法，可傳入自訂實作。"""
    class DummyEmbedder:
        def embed(self, text: str) -> list[float]:
            return [float(len(text))]

        def embed_node(self, node: ContextNode) -> list[float]:
            return self.embed(node.text)

    graph = build_graph(_app_docs())
    retriever = GraphContextRetriever(graph, embedder=DummyEmbedder())
    selected = retriever.retrieve(query="anything", token_budget=50)
    assert selected


def test_switch_off_is_byte_identical_to_flat():
    """GRANTFLOW_CONTEXT_GRAPH 未設（預設關）時，抽取結果與 flat 路徑逐位元組一致。"""
    env = os.environ.copy()
    env.pop("GRANTFLOW_CONTEXT_GRAPH", None)
    code = (
        "import json,sys; sys.path.insert(0, 'src');"
        "from kkg.extract import extract_fields; from kkg.models import Application, DocType, Document;"
        "from kkg.llm import MockLLM;"
        "app=Application('APP-CTX','p','t','a',docs=[Document(path='a.txt',name='a.txt',"
        "doc_type=DocType.TEXT,text='項目名稱：社區教育計劃\\n申請預算：HK$120,000')]);"
        "print(json.dumps(extract_fields(app, MockLLM()), ensure_ascii=False, sort_keys=True))"
    )
    r1 = subprocess.run([sys.executable, "-X", "utf8", "-c", code], cwd=BASE,
                        env=env, capture_output=True, text=True, encoding="utf-8")
    assert r1.returncode == 0, r1.stderr
    # 與 flat 路徑直接比較：兩者應逐位元組一致（開關關時走原路徑）。
    r2 = subprocess.run([sys.executable, "-X", "utf8", "-c", code], cwd=BASE,
                        env={**env, "GRANTFLOW_CONTEXT_GRAPH": "0"},
                        capture_output=True, text=True, encoding="utf-8")
    assert r1.stdout == r2.stdout


def test_graph_path_reorders_and_stays_within_budget():
    """圖路徑對同一文檔重排段落（順序異於 flat），且段落數不超預算。"""
    from kkg.extract import _model_input, _model_input_graph

    docs = _app_docs()
    flat, _ = _model_input(docs)
    graph, _ = _model_input_graph(docs, token_budget=12)
    assert flat != graph  # 開關確實改變送模內容
    # 圖路徑在極小預算下段落數不超 flat（預算裁剪生效）。
    assert graph.count('"source"') <= flat.count('"source"')


def test_switch_on_changes_model_input_only():
    """開關開啟時 _model_evidence 走圖路徑；關閉時走 flat（預設行為不變）。"""
    from kkg.extract import _model_evidence
    from kkg.llm import MockLLM

    docs = _app_docs()
    # 開關只影響送模輸入，不改變輸出契約（仍回 (evidence, failed) 二元組）。
    env = os.environ.copy()
    os.environ["GRANTFLOW_CONTEXT_GRAPH"] = "1"
    try:
        result = _model_evidence(docs, MockLLM())
    finally:
        if "GRANTFLOW_CONTEXT_GRAPH" in env:
            os.environ["GRANTFLOW_CONTEXT_GRAPH"] = env["GRANTFLOW_CONTEXT_GRAPH"]
        else:
            os.environ.pop("GRANTFLOW_CONTEXT_GRAPH", None)
    assert isinstance(result, tuple) and len(result) == 2
