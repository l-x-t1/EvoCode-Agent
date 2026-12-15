"""RAG 服务（B6 / P3）：导入（解析→分块→嵌入→入库）/ 重向量化 / 混合检索 /
引用回答（证据约束 + 无效引用拒绝 + 证据不足拒答）。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.core.config import get_settings
from app.core.exceptions import BizException
from app.core.logging import get_logger
from app.core.response import ErrorCode
from app.llm.client import LLMMessage, get_llm_client
from app.rag import parsers
from app.rag.chunker import chunk_document
from app.rag.embedding import get_embedding_provider
from app.rag.retriever import HybridRetriever, RetrievedChunk
from app.rag.store import StoredChunk, VectorStore, create_vector_store

logger = get_logger(__name__)


@dataclass
class ImportResult:
    doc_id: str
    filename: str
    title: str
    chunk_count: int
    warnings: list[str] = field(default_factory=list)


@dataclass
class SearchHit:
    chunk_id: str
    doc_id: str
    doc_title: str
    source: str          # 引用来源（修订要求：引用来源追踪）
    text: str
    score: float
    ranks: dict = field(default_factory=dict)


@dataclass
class AnswerCitation:
    n: int
    chunk_id: str
    doc_id: str
    doc_title: str
    source: str
    rerank_score: float


@dataclass
class AnswerResult:
    query: str
    answer: str | None            # 拒答时为 None（不编造）
    mode: str                     # llm | extractive | refusal
    citations: list[AnswerCitation] = field(default_factory=list)
    invalid_citations: list[int] = field(default_factory=list)  # 模型给出的无效引用
    refusal: str | None = None
    degraded_channels: list[str] = field(default_factory=list)


class RagService:
    """单例由 get_rag_service 提供；语料持久化由 VectorStore 实现（file/chroma）。"""

    def __init__(self, *, store=None, provider=None, offline=False) -> None:
        self.offline = offline
        settings = get_settings()
        self.store: VectorStore = store or create_vector_store(
            settings.RAG_DATA_DIR, backend=settings.RAG_VECTOR_STORE,
            collection_name=settings.RAG_CHROMA_COLLECTION,
        )
        self.provider = provider or get_embedding_provider()
        self.retriever = HybridRetriever(
            self.store, self.provider,
            rrf_k=settings.RAG_RRF_K, candidate_k=max(settings.RAG_TOPK * 3, 10),
        )
        logger.info("RagService 初始化 backend=%s provider=%s",
                    self.store.backend, self.provider.name)

    # ------------------------------------------------------------------ 导入
    async def import_document(self, filename: str, data: bytes) -> ImportResult:
        """文档导入全链路：解析 → 分块 → 嵌入 → 入库。同名文档重复导入 = 覆盖重建。"""
        parsed = parsers.parse_document(filename, data)
        settings = get_settings()
        doc_id = filename.rsplit(".", 1)[0]
        chunks = chunk_document(parsed, max_chars=settings.RAG_CHUNK_CHARS,
                                overlap=settings.RAG_CHUNK_OVERLAP)
        if not chunks:
            raise BizException(ErrorCode.INVALID_REQUEST,
                               f"文档解析后无有效内容: {filename}", status_code=422)
        vectors = await self.provider.embed_texts([c.text for c in chunks])
        stored = [StoredChunk(
            id=c.id, doc_id=c.doc_id, doc_title=c.doc_title, index=c.index,
            text=c.text, source=c.source, meta=dict(c.meta), embedding=vec,
        ) for c, vec in zip(chunks, vectors, strict=True)]
        previous = {c.id for c in self.store.all_chunks() if c.doc_id == doc_id}
        self.store.upsert(stored)
        stale = previous - {c.id for c in stored}
        if stale:
            self.store.remove_chunks(stale)
        self.retriever.notify_corpus_changed()
        logger.info("文档导入完成 doc=%s chunks=%d provider=%s",
                    doc_id, len(stored), self.provider.name)
        return ImportResult(doc_id=doc_id, filename=filename, title=parsed.title,
                            chunk_count=len(stored), warnings=parsed.warnings)

    async def delete_document(self, doc_id: str) -> int:
        n = self.store.delete_doc(doc_id)
        self.retriever.notify_corpus_changed()
        return n

    async def reindex(self) -> int:
        """文档重新向量化（修订要求）：换模型/换维度后全量重算。"""
        # provider 可能在 key 配置后发生变化：刷新
        provider = get_embedding_provider()
        n = await self.store.reembed(provider)
        self.retriever.provider = self.provider = provider
        self.retriever.notify_corpus_changed()
        return n

    def stats(self) -> dict:
        return {"docs": len(self.store.doc_ids()), "chunks": len(self.store.all_chunks()),
                "provider": self.provider.name, "dim": self.provider.dim,
                "backend": self.store.backend}

    # ------------------------------------------------------------------ 检索
    async def search(self, query: str, top_k: int | None = None) -> list[SearchHit]:
        settings = get_settings()
        k = top_k or settings.RAG_TOPK
        if not self.store.all_chunks():
            return []
        hits: list[RetrievedChunk] = await self.retriever.search(query, top_k=k)
        return [SearchHit(
            chunk_id=h.chunk_id, doc_id=h.doc_id, doc_title=h.doc_title,
            source=h.source, text=h.text,
            score=round(h.rerank_score if h.rerank_score is not None else h.rrf_score, 6),
            ranks={"vectorRank": h.vector_rank, "bm25Rank": h.bm25_rank,
                   "vectorScore": h.vector_score, "bm25Score": h.bm25_score,
                   "rerankScore": h.rerank_score, "rrfScore": h.rrf_score},
        ) for h in hits]

    # -------------------------------------------------------------- 引用回答
    async def answer(self, query: str, top_k: int | None = None) -> AnswerResult:
        """引用回答：检索 → 证据门槛 → LLM 带引用生成 / 抽取式回退。

        - 每条引用定位到 doc + chunk（chunk_id/source）。
        - 模型给出的无效引用（超范围的 [n]）被剥离并如实报告，不冒充存在。
        - 无命中或证据分低于门槛 → 明确拒答（answer=None），不用预设答案冒充。
        - GLM key 未配置/调用失败 → 抽取式回答（mode=extractive，如实标注未走模型）。
        """
        settings = get_settings()
        k = top_k or settings.RAG_TOPK
        if not self.store.all_chunks():
            return AnswerResult(query=query, answer=None, mode="refusal",
                                refusal="知识库为空，无可用证据")
        hits = await self.retriever.search(query, top_k=k)
        if not hits:
            return AnswerResult(query=query, answer=None, mode="refusal",
                                refusal="未检索到相关证据，无法回答该问题")
        best = hits[0]
        detail = best.meta.get("rerank", {})
        # 证据门槛：词面证据（查询词覆盖/关键词命中/BM25）任一存在，
        # 或绝对向量相似度达标；全无 → 明确拒答（不编造）。
        lexical_evidence = (detail.get("coverage", 0) > 0 or detail.get("keywordHit", 0) > 0
                            or detail.get("bm25Norm", 0) > 0)
        vector_evidence = (best.vector_score or 0.0) >= settings.RAG_ANSWER_MIN_SIM
        if not lexical_evidence and not vector_evidence:
            return AnswerResult(
                query=query, answer=None, mode="refusal",
                refusal=(f"检索证据与问题相关性不足（词面证据 0，向量相似度 "
                         f"{best.vector_score or 0.0:.3f} < {settings.RAG_ANSWER_MIN_SIM}），不予回答"),
                citations=self._citations(hits),
            )

        context_blocks = [
            f"[{i}] 来源: {h.source} | doc={h.doc_id} | chunk={h.chunk_id}\n{h.text}"
            for i, h in enumerate(hits, start=1)
        ]
        citations = self._citations(hits)

        client = get_llm_client()
        if self.offline or not client.configured:
            # 抽取式回退：如实标注未走模型；引用仅指向真实检索到的 chunk
            excerpt = best.text[:600]
            return AnswerResult(
                query=query,
                answer=(f"（未配置 GLM_API_KEY，以下为检索证据原文抽取，非模型生成）\n{excerpt}"),
                mode="extractive", citations=citations[:1],
                degraded_channels=best.meta.get("degradedChannels", []),
            )
        system = (
            "你是严谨的问答助手。只依据给定的编号证据回答问题；"
            "每个关键结论后标注证据编号，如 [1]、[2]；证据不足以回答时，"
            "回复：证据不足，无法回答。不得编造证据中不存在的内容或引用编号。"
        )
        user = "证据：\n" + "\n\n".join(context_blocks) + f"\n\n问题：{query}"
        try:
            resp = await client.chat([LLMMessage(role="system", content=system),
                                      LLMMessage(role="user", content=user)],
                                     temperature=0.2)
        except BizException as exc:
            logger.warning("引用回答 LLM 调用失败，回退抽取式: %s", exc)
            excerpt = best.text[:600]
            return AnswerResult(
                query=query,
                answer=(f"（模型调用失败，以下为检索证据原文抽取，非模型生成）\n{excerpt}"),
                mode="extractive", citations=citations[:1],
            )
        # 引用校验：[n] 必须落在真实证据范围内，否则剥离（不存在的引用必须拒绝）
        valid = set(range(1, len(hits) + 1))
        found = {int(m) for m in re.findall(r"\[(\d{1,2})\]", resp.content)
                 if int(m) in range(1, 100)}
        invalid = sorted(found - valid)
        answer_text = re.sub(r"\[(?:\d{1,2})\]",
                             lambda m: m.group(0) if int(m.group(0)[1:-1]) in valid else "",
                             resp.content)
        used = sorted({int(m) for m in re.findall(r"\[(\d{1,2})\]", answer_text)})
        if not used or "证据不足，无法回答" in answer_text:
            return AnswerResult(query=query, answer=None, mode="refusal", invalid_citations=invalid,
                                refusal="未提供有效证据引用")
        cited = [c for c in citations if c.n in used]
        return AnswerResult(
            query=query, answer=answer_text.strip(), mode="llm",
            citations=cited, invalid_citations=invalid,
            degraded_channels=best.meta.get("degradedChannels", []),
        )

    def _citations(self, hits: list[RetrievedChunk]) -> list[AnswerCitation]:
        return [AnswerCitation(
            n=i, chunk_id=h.chunk_id, doc_id=h.doc_id, doc_title=h.doc_title,
            source=h.source, rerank_score=h.rerank_score or 0.0,
        ) for i, h in enumerate(hits, start=1)]


_rag_service: RagService | None = None


def get_rag_service() -> RagService:
    global _rag_service
    if _rag_service is None:
        _rag_service = RagService()
    return _rag_service


def reset_rag_service() -> None:
    """测试辅助：重建单例（数据目录变更后）。"""
    global _rag_service
    _rag_service = None
