"""memory 域路由（docs/06 §3.5：POST /memory/search）。

B6：混合检索 RAG 文档语料（向量+BM25+RRF）并融合 memory_items 关键词命中；
结果带引用来源（document § 文件名/段落 或 memory § layer）。
文档上传使用原始请求体，引用可通过 chunkId 回查。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from app.core.exceptions import BizException
from app.core.response import ErrorCode
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db
from app.context.manager import estimate_tokens
from app.models.context import MemoryItem
from app.rag.service import get_rag_service

router = APIRouter(prefix="/memory", tags=["memory"])


@router.get("/documents")
async def documents():
    rag = get_rag_service()
    return {**rag.stats(), "items": rag.store.doc_ids()}


@router.put("/documents")
@router.post("/documents", status_code=201)
async def upload_document(filename: str, request: Request):
    if not filename.strip() or any(c in filename for c in "/\\:\0") or len(filename) > 180:
        raise BizException(ErrorCode.VALIDATION_ERROR, "文件名无效", status_code=422)
    data = bytearray()
    async for block in request.stream():
        if len(data) + len(block) > 10_000_000:
            raise BizException(ErrorCode.INVALID_REQUEST, "文档超过 10 MB", status_code=413)
        data.extend(block)
    rag = get_rag_service()
    exists = filename.rsplit(".", 1)[0] in rag.store.doc_ids()
    if request.method == "PUT" and not exists:
        raise BizException(ErrorCode.NOT_FOUND, "待替换文档不存在", status_code=404)
    if request.method == "POST" and exists:
        raise BizException(ErrorCode.CONFLICT, "已有同名文档，请更名", status_code=409)
    try:
        doc = await rag.import_document(filename, bytes(data))
    except ValueError as exc:
        raise BizException(ErrorCode.VALIDATION_ERROR, "无法解析或索引该文档", status_code=422) from exc
    return {"docId": doc.doc_id, "chunks": doc.chunk_count, "warnings": doc.warnings}


@router.delete("/documents/{doc_id}")
async def delete_document(doc_id: str):
    return {"removed": await get_rag_service().delete_document(doc_id)}


@router.get("/chunks/{chunk_id}")
async def chunk(chunk_id: str):
    item = get_rag_service().store.get(chunk_id)
    if not item:
        raise BizException(ErrorCode.NOT_FOUND, "引用不存在", status_code=404)
    return {"docId": item.doc_id, "chunkId": item.id, "source": item.source,
            "text": item.text, "metadata": item.meta}


class MemorySearchIn(BaseModel):
    query: str = Field(min_length=1, max_length=1000)
    topK: int = Field(default=5, ge=1, le=20)
    layers: list[str] = Field(default_factory=list)  # core|episodic|semantic|procedural


class MemoryAnswerIn(BaseModel):
    query: str = Field(min_length=1, max_length=1000)
    topK: int = Field(default=5, ge=1, le=20)


@router.post("/answer")
async def memory_answer(body: MemoryAnswerIn) -> dict:
    """引用回答：只基于检索证据回答，引用可定位到 doc+chunk。

    - mode=llm：GLM 带引用生成；无效引用 [n] 已剥离并在 invalidCitations 报告。
    - mode=extractive：GLM key 未配置/调用失败，返回检索证据原文抽取（如实标注）。
    - mode=refusal：知识库为空 / 无命中 / 证据分低于门槛 → answer=null 不编造。
    """
    rag = get_rag_service()
    result = await rag.answer(body.query, top_k=body.topK)
    return {
        "query": result.query,
        "answer": result.answer,
        "mode": result.mode,
        "refusal": result.refusal,
        "citations": [{
            "n": c.n, "chunkId": c.chunk_id, "docId": c.doc_id,
            "docTitle": c.doc_title, "source": c.source,
            "rerankScore": round(c.rerank_score, 6),
        } for c in result.citations],
        "invalidCitations": result.invalid_citations,
        "degradedChannels": result.degraded_channels,
    }


@router.post("/search")
async def memory_search(
    body: MemorySearchIn,
    session: AsyncSession = Depends(get_db),
) -> dict:
    """混合检索：RAG 文档语料 + memory_items 关键词命中，RRF 排序、引用来源追踪。

    - document 命中：RagService（向量+BM25→RRF；coverage-v2 规则重排）
    - memory 命中：memory_items 内容关键词匹配（语义向量检索待 Chroma/B6+ 深化）
    layers 过滤仅作用于 memory 命中（文档命中不受 layers 影响）。
    """
    rag = get_rag_service()
    items: list[dict] = []

    # 1) 文档语料混合检索
    doc_hits = await rag.search(body.query, top_k=body.topK)
    for rank, h in enumerate(doc_hits, start=1):
        items.append({
            "source": "document",
            "id": h.chunk_id,
            "docId": h.doc_id,
            "title": h.doc_title,
            "citation": h.source,
            "content": h.text[:1200],
            "tokens": estimate_tokens(h.text),
            "score": h.score,
            "rank": rank,
        })

    # 2) memory_items 关键词命中（层过滤）
    layer_filter = [l for l in body.layers if l]
    if not layer_filter:
        layer_filter = ["core", "episodic", "semantic", "procedural"]
    rows = list((await session.execute(
        select(MemoryItem).where(MemoryItem.layer.in_(layer_filter))
        .order_by(MemoryItem.score.desc(), MemoryItem.created_at.desc())
        .limit(200)
    )).scalars().all())
    q = body.query.lower()
    matched = [m for m in rows if q in m.content.lower()][: body.topK]
    for rank, m in enumerate(matched, start=1):
        items.append({
            "source": "memory",
            "id": m.id,
            "docId": None,
            "title": f"记忆（{str(getattr(m.layer, 'value', m.layer))}）",
            "citation": f"memory:{str(getattr(m.layer, 'value', m.layer))}",
            "content": m.content[:1200],
            "tokens": estimate_tokens(m.content),
            "score": round(1.0 / (rank + 1), 6),
            "rank": len(doc_hits) + rank,
        })
    return {"query": body.query, "total": len(items), "items": items}


@router.post("/reindex")
async def rebuild_index():
    rag = get_rag_service()
    return {"reindexed": await rag.reindex(), **rag.stats()}


class MemoryIn(BaseModel):
    content: str = Field(min_length=1, max_length=1000)


@router.post("/items", status_code=201)
async def remember(body: MemoryIn, session: AsyncSession = Depends(get_db)):
    from app.core.logging import redact
    if not body.content.strip() or redact(body.content) != body.content:
        raise BizException(ErrorCode.VALIDATION_ERROR, "记忆不能为空或包含凭据", status_code=422)
    item = MemoryItem(layer="core", content=body.content.strip(), score=1)
    session.add(item)
    await session.flush()
    return {"id": item.id, "content": item.content}


@router.get("/items")
async def memories(session: AsyncSession = Depends(get_db)):
    items = await session.scalars(select(MemoryItem).where(
        MemoryItem.layer == "core").order_by(MemoryItem.created_at.desc()).limit(100))
    return {"items": [{"id": item.id, "content": item.content} for item in items]}


@router.delete("/items/{item_id}")
async def forget(item_id: str, session: AsyncSession = Depends(get_db)):
    item = await session.get(MemoryItem, item_id)
    if not item or item.layer != "core":
        raise BizException(ErrorCode.NOT_FOUND, "记忆不存在", status_code=404)
    await session.delete(item)
    return {"removed": True}
