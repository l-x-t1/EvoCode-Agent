"""context 域路由（docs/06 §3.5 子集；memory/search 属 RAG，B6 提供）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db
from app.core.exceptions import BizException
from app.core.response import ErrorCode
from app.context.manager import ContextManager
from app.models.task import AgentRun, AgentTask
from app.schemas.context import (
    ContextSessionListOut,
    ContextSessionOut,
    HistorySummaryListOut,
    HistorySummaryOut,
)

router = APIRouter(prefix="/context", tags=["context"])


@router.get("/sessions", response_model=ContextSessionListOut)
async def list_context_sessions(
    limit: int = Query(default=20, ge=1, le=100),
    session: AsyncSession = Depends(get_db),
) -> ContextSessionListOut:
    """每个 run 一个上下文会话（按 run 创建时间倒序）。"""
    runs = list((await session.execute(
        select(AgentRun).order_by(AgentRun.created_at.desc(), AgentRun.id.desc()).limit(limit)
    )).scalars().all())
    mgr = ContextManager(session)
    items = []
    for run in runs:
        task = await session.get(AgentTask, run.task_id)
        if task is None:
            continue
        items.append(ContextSessionOut(**await mgr.session_view(run, task)))
    return ContextSessionListOut(items=items)


@router.get("/sessions/{session_id}", response_model=ContextSessionOut)
async def get_context_session(
    session_id: str,
    session: AsyncSession = Depends(get_db),
) -> ContextSessionOut:
    """session_id 即 runId；不存在的 run → 404（统一错误体）。"""
    run = await session.get(AgentRun, session_id)
    if run is None:
        raise BizException(ErrorCode.NOT_FOUND, f"上下文会话不存在: {session_id}", status_code=404)
    task = await session.get(AgentTask, run.task_id)
    mgr = ContextManager(session)
    return ContextSessionOut(**await mgr.session_view(run, task))


@router.get("/summaries", response_model=HistorySummaryListOut)
async def list_summaries(
    cursor: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    session: AsyncSession = Depends(get_db),
) -> HistorySummaryListOut:
    """压缩摘要列表：由 context_snapshots（含 summary）派生，cursor 按快照 id 倒序翻页。"""
    from app.models.context import ContextSnapshot

    stmt = (
        select(ContextSnapshot)
        .where(ContextSnapshot.summary.is_not(None))
        .order_by(ContextSnapshot.id.desc())
    )
    if cursor:
        stmt = stmt.where(ContextSnapshot.id < cursor)
    snaps = list((await session.execute(stmt.limit(limit))).scalars().all())
    items: list[HistorySummaryOut] = []
    for s in snaps:
        run = await session.get(AgentRun, s.run_id)
        task = await session.get(AgentTask, run.task_id) if run else None
        items.append(HistorySummaryOut(
            id=s.id,
            title=(task.title if task else "未知任务")[:120],
            content=s.summary or "",
            sourceTaskId=run.task_id if run else "",
            refCount=1,
            createdAt=s.compressed_at.isoformat() if s.compressed_at else None,
        ))
    return HistorySummaryListOut(items=items)


@router.get("/sessions/{run_id}/snapshots")
async def snapshots(run_id: str, session: AsyncSession = Depends(get_db)):
    if not await session.get(AgentRun, run_id):
        raise BizException(ErrorCode.NOT_FOUND, "运行不存在", status_code=404)
    chain = await ContextManager(session).snapshot_chain(run_id)
    return {"items": [{"id": s.id, "version": s.version, "current": s.is_current,
                       "summary": s.summary, "usedTokens": s.used_tokens,
                       "segments": s.segments, "createdAt": s.created_at} for s in chain]}


@router.post("/sessions/{run_id}/snapshots/{snapshot_id}/restore")
async def restore(run_id: str, snapshot_id: str, session: AsyncSession = Depends(get_db)):
    from app.models.context import ContextSnapshot
    from app.core.enums import TaskStatus, ContextTrigger
    from app.agents.events import EventWriter

    run = await session.get(AgentRun, run_id, with_for_update=True)
    source = await session.get(ContextSnapshot, snapshot_id)
    if not run or not source or source.run_id != run_id:
        raise BizException(ErrorCode.NOT_FOUND, "未找到此运行的快照", status_code=404)
    if run.status not in (*TaskStatus.terminal(), TaskStatus.WAITING_APPROVAL):
        raise BizException(ErrorCode.CONFLICT, "运行中请等待审批或结束再恢复", status_code=409)
    manager = ContextManager(session)
    old = await manager.current_snapshot(run_id)
    if old:
        old.is_current = False
        await session.flush()
    # Restore the original history boundary. Do not hide messages created after it.
    restored = ContextSnapshot(run_id=run_id, version=await manager._next_version(run_id),
                               trigger=ContextTrigger.MANUAL, is_current=True,
                               window_tokens=source.window_tokens, used_tokens=source.used_tokens,
                               segments=source.segments, summary=source.summary,
                               before_tokens=old.used_tokens if old else None,
                               after_tokens=source.used_tokens, compressed_at=source.compressed_at)
    session.add(restored)
    await session.flush()
    writer = EventWriter(session)
    await writer.log(run_id, "context.restored", {"sourceId": source.id, "version": restored.version})
    view = await manager.session_view(run, await session.get(AgentTask, run.task_id))
    await writer.log(run_id, "context.updated", {"session": view})
    return view
