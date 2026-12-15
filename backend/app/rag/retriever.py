"""混合检索（B6 / P3）：向量检索 + BM25 → RRF 融合 → Reranker → Top K Chunks。

P3 变更：
- VectorStore 统一接口（File / Chroma 可互换，调用方无感）。
- CoverageReranker 升级 coverage-v2：查询词覆盖率 + 关键词短语命中 + BM25 归一分
  + 向量归一分加权，可解释特征输出到 meta.rerank；保留原始分与重排分
  （rerank_score 字段）；不改写 chunk 原文；BaseReranker 接口不变，
  后续接 BGE Reranker 只需新增实现类。
- 降级策略：embedding 通道异常（key 缺失/网络失败）时自动退化为 BM25 单路，
  meta.degradedChannels 如实标注，不静默伪装双路。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.core.exceptions import BizException
from app.core.logging import get_logger
from app.rag.bm25 import BM25Index
from app.rag.embedding import BaseEmbeddingProvider
from app.rag.store import VectorStore

logger = get_logger(__name__)


@dataclass
class RetrievedChunk:
    chunk_id: str
    doc_id: str
    doc_title: str
    text: str
    source: str                      # 引用来源（文件名 § 标题/页码）
    vector_rank: int | None = None
    bm25_rank: int | None = None
    vector_score: float | None = None
    bm25_score: float | None = None
    rrf_score: float = 0.0
    rerank_score: float | None = None
    meta: dict = field(default_factory=dict)


class BaseReranker:
    """Reranker 统一接口（BGE 等 Cross-Encoder 后续接入时签名不变）。"""

    name: str = "base"

    async def rerank(self, query: str, hits: list[RetrievedChunk], top_k: int) -> list[RetrievedChunk]:
        return hits[:top_k]


class NoopReranker(BaseReranker):
    name = "noop"


class CoverageReranker(BaseReranker):
    """确定性可解释重排（coverage-v2，默认启用）。

    score = w_coverage * 查询词覆盖率
          + w_keyword * 查询关键词短语命中率（连续子串，中英同权）
          + w_bm25 * BM25 归一分
          + w_vector * 向量相似度归一分
    全部为可解释特征，逐项写入 meta.rerank；同分保持 RRF 序（稳定排序）。
    如实声明：这是词面+通道分的确定性重排，不是 Cross-Encoder / 神经网络语义重排。
    """

    name = "coverage-v2"

    def __init__(self, *, w_coverage: float = 0.45, w_keyword: float = 0.15,
                 w_bm25: float = 0.2, w_vector: float = 0.2) -> None:
        self.w_coverage = w_coverage
        self.w_keyword = w_keyword
        self.w_bm25 = w_bm25
        self.w_vector = w_vector

    async def rerank(self, query: str, hits: list[RetrievedChunk], top_k: int) -> list[RetrievedChunk]:
        if not hits:
            return []
        from app.rag.bm25 import _tokenize

        q_tokens = [t for t in _tokenize(query) if t]
        q_set = set(q_tokens)
        q_lower = query.strip().lower()
        bm25_scores = [h.bm25_score for h in hits if h.bm25_score is not None]
        bm25_max = max(bm25_scores) if bm25_scores else 0.0
        vec_scores = [h.vector_score for h in hits if h.vector_score is not None]
        vec_max = max(vec_scores) if vec_scores else 0.0

        def _score(h: RetrievedChunk) -> tuple[float, dict]:
            haystack = f"{h.doc_title}\n{h.text}".lower()
            h_tokens = set(_tokenize(f"{h.doc_title}\n{h.text}"))
            coverage = (len(q_set & h_tokens) / len(q_set)) if q_set else 0.0
            keywords = [t for t in q_set if t and t in haystack] if q_set else []
            keyword_hit = (len(keywords) / len(q_set)) if q_set else 0.0
            bm25_norm = ((h.bm25_score or 0.0) / bm25_max) if bm25_max > 0 else 0.0
            vec_norm = ((h.vector_score or 0.0) / vec_max) if vec_max > 0 else 0.0
            score = (self.w_coverage * coverage + self.w_keyword * keyword_hit
                     + self.w_bm25 * bm25_norm + self.w_vector * vec_norm)
            detail = {
                "version": self.name,
                "coverage": round(coverage, 4),
                "keywordHit": round(keyword_hit, 4),
                "bm25Norm": round(bm25_norm, 4),
                "vectorNorm": round(vec_norm, 4),
                "score": round(score, 6),
                "weights": {"coverage": self.w_coverage, "keyword": self.w_keyword,
                            "bm25": self.w_bm25, "vector": self.w_vector},
            }
            return score, detail

        ranked: list[tuple[float, dict, RetrievedChunk]] = []
        for h in hits:
            score, detail = _score(h)
            ranked.append((score, detail, h))
        # 稳定排序：同分保持 RRF 序；只写 meta，不改 chunk 原文
        for score, detail, h in ranked:
            h.rerank_score = score
            h.meta["rerank"] = detail
        ranked.sort(key=lambda x: x[0], reverse=True)
        return [h for _, _, h in ranked[:top_k]]


def rrf_fuse(vector_ranked: list[tuple[str, float]], bm25_ranked: list[tuple[str, float]],
             k: int = 60) -> dict[str, float]:
    """Reciprocal Rank Fusion：score = Σ 1/(k + rank)；rank 从 1 起。

    按 chunk id 累加（非拼接），同 chunk 双路命中天然去重且得分更高。
    """
    fused: dict[str, float] = {}
    for rank, (cid, _) in enumerate(vector_ranked, start=1):
        fused[cid] = fused.get(cid, 0.0) + 1.0 / (k + rank)
    for rank, (cid, _) in enumerate(bm25_ranked, start=1):
        fused[cid] = fused.get(cid, 0.0) + 1.0 / (k + rank)
    return fused


class HybridRetriever:
    def __init__(self, store: VectorStore, provider: BaseEmbeddingProvider,
                 *, rrf_k: int = 60, candidate_k: int = 20,
                 reranker: BaseReranker | None = None) -> None:
        self.store = store
        self.provider = provider
        self.rrf_k = rrf_k
        self.candidate_k = candidate_k
        self.reranker = reranker or CoverageReranker()
        self.bm25 = BM25Index()
        self._rebuild_bm25()

    def _rebuild_bm25(self) -> None:
        self.bm25.build({c.id: f"{c.doc_title}\n{c.text}" for c in self.store.all_chunks()})

    def notify_corpus_changed(self) -> None:
        self._rebuild_bm25()

    async def _vector_channel(self, query: str) -> tuple[list[tuple[str, float]], bool]:
        """向量通道；异常时返回 ([], False)（降级）。"""
        import asyncio
        import httpx
        for attempt in range(2):
            try:
                qvec = (await self.provider.embed_texts([query]))[0]
                hits = await self.store.vector_search(qvec, top_k=self.candidate_k)
                return [(c.id, score) for c, score in hits], True
            except Exception as exc:
                transient = (isinstance(exc, (OSError, TimeoutError, httpx.TransportError))
                             or isinstance(exc, BizException) and exc.status_code in (429, 502, 503, 504))
                if transient and not attempt:
                    await asyncio.sleep(0.15)
                    continue
                logger.warning("向量检索失败，降级 BM25: %s", type(exc).__name__)
                return [], False

    async def search(self, query: str, top_k: int = 5) -> list[RetrievedChunk]:
        if not query.strip():
            return []
        # 1) 向量路（失败自动降级，meta 如实标注）
        vector_ranked, vector_ok = await self._vector_channel(query)
        # 文件库可能被另一个服务实例更新。
        if self.store.backend == "file":
            self._rebuild_bm25()
        # 2) BM25 路
        bm25_ranked = self.bm25.search(query, top_k=self.candidate_k)
        if not vector_ok and not bm25_ranked:
            logger.warning("检索降级：向量与 BM25 双路均无结果 query=%r", query[:80])
            return []
        # 3) RRF 融合（按 chunk id 累加，去重）
        fused = rrf_fuse(vector_ranked, bm25_ranked, k=self.rrf_k)
        vmap = {cid: (i + 1, score) for i, (cid, score) in enumerate(vector_ranked)}
        bmap = {cid: (i + 1, score) for i, (cid, score) in enumerate(bm25_ranked)}
        ordered = sorted(fused.items(), key=lambda x: x[1], reverse=True)[:top_k]
        hits: list[RetrievedChunk] = []
        for cid, rrf_score in ordered:
            chunk = self.store.get(cid)
            if chunk is None:
                continue    # 索引与存储不一致时跳过（删除竞态），不返回幽灵 chunk
            vr, vs = vmap.get(cid, (None, None))
            br, bs = bmap.get(cid, (None, None))
            hits.append(RetrievedChunk(
                chunk_id=chunk.id, doc_id=chunk.doc_id, doc_title=chunk.doc_title,
                text=chunk.text, source=chunk.source, meta=dict(chunk.meta),
                vector_rank=vr, vector_score=vs, bm25_rank=br, bm25_score=bs,
                rrf_score=rrf_score,
            ))
        if not vector_ok:
            for h in hits:
                h.meta["degradedChannels"] = ["vector"]
        # 4) Reranker（coverage-v2 / 未来 BGE Cross-Encoder，统一接口）
        reranked = await self.reranker.rerank(query, hits, top_k)
        return reranked
