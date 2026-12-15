"""RAG 评测（P3）：Golden Dataset 上的可重复指标计算。

指标（全部基于真实检索链路，不做 mock）：
- Recall@K / Precision@K / MRR：按 doc_id 判定相关性。
- Rerank 前后排序变化：同一检索器在 NoopReranker（RRF 序）与默认
  CoverageReranker（重排序）下的 top-k 位置差异率。
- 引用有效性：answer() 返回的每条引用必须对应真实检索 chunk。
- 拒答表现：无答案问题的 mode 必须为 refusal（不编造）。

确定性：file 向量库 + Hashing 兜底 provider + 固定语料 → 结果可复现。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from app.core.config import get_settings
from app.rag.retriever import HybridRetriever, NoopReranker
from app.rag.service import RagService

GOLDEN_PATH = Path(__file__).resolve().parents[2] / "eval" / "rag_golden.json"


@dataclass
class QueryEval:
    query: str
    expected_doc_ids: list[str]
    retrieved_doc_ids: list[str]
    retrieved_chunk_ids: list[str]
    recall_at_k: float
    precision_at_k: float
    reciprocal_rank: float
    rank_change_count: int          # rerank 后 top-k 中位置发生变化的条数
    k: int


@dataclass
class RagEvalReport:
    backend: str
    provider: str
    k: int
    doc_count: int
    query_evals: list[QueryEval] = field(default_factory=list)
    citation_valid: int = 0
    citation_total: int = 0
    refusal_total: int = 0
    refusal_passed: int = 0
    invalid_citation_cases: list[str] = field(default_factory=list)

    @property
    def recall_at_k(self) -> float:
        return _mean([q.recall_at_k for q in self.query_evals])

    @property
    def precision_at_k(self) -> float:
        return _mean([q.precision_at_k for q in self.query_evals])

    @property
    def mrr(self) -> float:
        return _mean([q.reciprocal_rank for q in self.query_evals])

    @property
    def rank_change_rate(self) -> float:
        n = sum(q.rank_change_count for q in self.query_evals)
        d = sum(q.k for q in self.query_evals)
        return round(n / d, 4) if d else 0.0

    @property
    def citation_validity(self) -> float:
        return round(self.citation_valid / self.citation_total, 4) if self.citation_total else 0.0

    @property
    def refusal_rate(self) -> float:
        return round(self.refusal_passed / self.refusal_total, 4) if self.refusal_total else 0.0

    def to_markdown(self) -> str:
        lines = [
            "# RAG Golden Dataset 评测报告",
            "",
            f"- backend: `{self.backend}`  provider: `{self.provider}`  top_k: {self.k}",
            f"- 语料文档数: {self.doc_count}",
            "",
            "| 指标 | 结果 |",
            "| --- | --- |",
            f"| Recall@{self.k} | {self.recall_at_k} |",
            f"| Precision@{self.k} | {self.precision_at_k} |",
            f"| MRR | {self.mrr} |",
            f"| Rerank 前后 top-k 位置变化率 | {self.rank_change_rate} |",
            f"| 引用有效性 | {self.citation_validity}（{self.citation_valid}/{self.citation_total}） |",
            f"| 无答案拒答通过率 | {self.refusal_rate}（{self.refusal_passed}/{self.refusal_total}） |",
            "",
            "## 逐查询明细",
            "",
            "| 查询 | 期望文档 | 召回文档 | Recall | Precision | RR | 重排变化 |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
        for q in self.query_evals:
            lines.append(
                f"| {q.query} | {','.join(q.expected_doc_ids) or '-'} "
                f"| {','.join(q.retrieved_doc_ids) or '-'} | {q.recall_at_k} "
                f"| {q.precision_at_k} | {q.reciprocal_rank} | {q.rank_change_count} |"
            )
        if self.invalid_citation_cases:
            lines += ["", "## 引用异常用例", ""]
            lines += [f"- {c}" for c in self.invalid_citation_cases]
        lines += ["", "> 确定性声明：Hashing 兜底 provider + file 向量库 + 固定语料，本报告可重复复现。",
                  "> Hashing provider 为词面哈希嵌入（非语义质量），指标反映链路正确性而非语义上限。"]
        return "\n".join(lines)


def _mean(xs: list[float]) -> float:
    return round(sum(xs) / len(xs), 4) if xs else 0.0


def load_golden(path: Path | None = None) -> dict:
    p = path or GOLDEN_PATH
    return json.loads(p.read_text("utf-8"))


async def run_eval(golden_path: Path | None = None, *, top_k: int | None = None) -> RagEvalReport:
    """构建临时 file 库语料 → 逐查询评测。不改业务库数据（独立临时目录）。"""
    golden = load_golden(golden_path)
    settings = get_settings()
    k = top_k or settings.RAG_TOPK

    import tempfile
    from app.rag.store import FileVectorStore
    from app.rag.embedding import HashingEmbeddingProvider
    with tempfile.TemporaryDirectory(prefix="rag-eval-") as tmp:
        svc = RagService(store=FileVectorStore(tmp), provider=HashingEmbeddingProvider(), offline=True)
        for d in golden["docs"]:
            await svc.import_document(d["filename"], d["content"].encode("utf-8"))
        report = RagEvalReport(backend=svc.store.backend, provider=svc.provider.name,
                               k=k, doc_count=len(golden["docs"]))

        for q in golden["queries"]:
            query = q["query"]
            # 重排前（RRF 序）
            noop_ret = HybridRetriever(svc.store, svc.provider,
                                       rrf_k=settings.RAG_RRF_K,
                                       candidate_k=max(k * 3, 10),
                                       reranker=NoopReranker())
            rrf_hits = await noop_ret.search(query, top_k=k)
            # 重排后（生产链路）
            hits = await svc.search(query, top_k=k)
            got_doc_ids = [h.doc_id for h in hits]
            expected = list(q.get("expectedDocIds", []))
            relevant = set(expected)
            first_rank = next((i for i, d in enumerate(got_doc_ids, start=1) if d in relevant), None)
            report.query_evals.append(QueryEval(
                query=query, expected_doc_ids=expected, retrieved_doc_ids=got_doc_ids,
                retrieved_chunk_ids=[h.chunk_id for h in hits],
                recall_at_k=_recall(got_doc_ids, expected, k),
                precision_at_k=_precision(got_doc_ids, expected, k),
                reciprocal_rank=(1.0 / first_rank) if first_rank else 0.0,
                rank_change_count=sum(1 for a, b in zip(
                    [h.chunk_id for h in rrf_hits], [h.chunk_id for h in hits]) if a != b),
                k=k,
            ))

        for query in golden.get("noAnswerQueries", []):
            ans = await svc.answer(query, top_k=k)
            report.refusal_total += 1
            if ans.mode == "refusal" and ans.answer is None:
                report.refusal_passed += 1

        for q in golden["queries"]:
            ans = await svc.answer(q["query"], top_k=k)
            for c in ans.citations:
                report.citation_total += 1
                chunk = svc.store.get(c.chunk_id)
                if (chunk and chunk.doc_id == c.doc_id and chunk.source == c.source
                        and c.chunk_id in {h.chunk_id for h in await svc.search(q["query"], top_k=k)}):
                    report.citation_valid += 1
                else:
                    report.invalid_citation_cases.append(f"{q['query']} → {c.chunk_id}")
        return report


def _recall(retrieved: list[str], expected: list[str], k: int) -> float:
    if not expected:
        return 1.0
    got = set(retrieved[:k]) & set(expected)
    return round(len(got) / len(expected), 4)


def _precision(retrieved: list[str], expected: list[str], k: int) -> float:
    if not retrieved[:k]:
        return 0.0
    got = set(retrieved[:k]) & set(expected)
    return round(len(got) / k, 4)
