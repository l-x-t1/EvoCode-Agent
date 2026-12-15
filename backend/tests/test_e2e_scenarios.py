"""B9 端到端场景套件（12 场景，全部真实 HTTP + 真实 PG/Redis/工具/SSE）。

诚实声明：所有走 Agent 编排的场景使用注入式 FakeLLM（唯一非真实环节，
已声明）；其余每一层（HTTP/DB/工具子进程/审批/SSE/快照）均为真实执行。
GLM_API_KEY 就绪后，同一套场景换 get_llm_client() 即为真实模型验收。

场景清单：S1 正常端到端 / S2 多轮上下文 / S3 失败重规划 / S4 工具超时重试 /
S5 权限拒绝 / S6 审批通过恢复 / S7 审批拒绝重规划 / S8 SSE 断线续传 /
S9 重启恢复+快照重建 / S10 Skill 回滚 / S11 RAG 引用 / S12 压缩触发。
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select

import app.agents.orchestrator as orch_module
from app.agents.orchestrator import AgentOrchestrator
from app.core.config import get_settings
from app.core.enums import AgentRole, ContextTrigger, RiskLevel, TaskStatus
from app.db.redis import get_redis
from app.db.session import get_session_factory
from app.models.context import ContextSnapshot
from app.models.execution import AgentExecutionLog
from app.models.misc import Setting
from app.models.skill import Skill, SkillVersion
from app.models.task import AgentRun, AgentTask
from app.rag.service import reset_rag_service
from tests.test_e2e_helpers import (
    FakeLLM,
    events_of,
    mk_run_direct,
    resp,
    wait_suspended,
    wait_terminal,
)


@pytest_asyncio.fixture(autouse=True)
async def db_stack():
    from app.db.redis import close_redis, init_redis
    from app.db.session import dispose_engine, init_engine

    settings = get_settings()
    init_engine(settings)
    init_redis(settings)
    yield
    await close_redis()
    await dispose_engine()


def _now():
    return datetime.now(timezone.utc)


class OrchestratorPatch:
    """把 HTTP 层使用的编排器单例替换为注入 FakeLLM 的实例（测试后还原）。"""

    def __init__(self, responses: list):
        self.fake = FakeLLM(responses)
        self._original = None

    async def __aenter__(self) -> AgentOrchestrator:
        self._original = orch_module._orchestrator
        orch = AgentOrchestrator(redis=get_redis(), llm=self.fake)
        orch.fake = self.fake          # 供测试断言 LLM 调用内容
        orch_module._orchestrator = orch
        return orch

    async def __aexit__(self, *exc) -> None:
        orch_module._orchestrator = self._original


async def wait_run_created(app_client: AsyncClient, task_id: str, timeout: float = 10.0) -> str:
    """run 由后台 bootstrap 异步创建：轮询任务详情直到 latestRunId 出现。"""
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        detail = (await app_client.get(f"/api/v1/tasks/{task_id}")).json()
        if detail.get("latestRunId"):
            return detail["latestRunId"]
        await asyncio.sleep(0.2)
    raise TimeoutError(f"任务 {task_id} 未在 {timeout}s 内拉起 run")


def _plan_response(steps: list[str]):
    return resp({"steps": [{"index": i + 1, "title": t} for i, t in enumerate(steps)]})


# ── S1 正常任务端到端 ─────────────────────────────────

async def test_s1_normal_task_end_to_end(app_client: AsyncClient, deps_available: bool):
    if not deps_available:
        pytest.skip("PG/Redis 未启动")
    async with OrchestratorPatch([
        _plan_response(["读取配置样例", "复核就绪"]),
        resp({"action": "tool", "server": "workspace", "tool": "read_file",
              "args": {"path": "config.md"}}),
        resp({"action": "done", "summary": "样例不存在，确认无需改动"}),
        resp({"action": "done", "summary": "复核就绪确认完成"}),
        resp({"verdict": "pass", "summary": "确认无需改动"}),
    ]) as orch:
        r = await app_client.post("/api/v1/tasks", json={
            "title": "S1 正常端到端", "description": "验证创建到完成的真实链路"})
        assert r.status_code == 201
        task_id = r.json()["id"]
        run_id = await wait_run_created(app_client, task_id)

        run = await wait_terminal(run_id)
        assert str(getattr(run.status, "value", run.status)) == "completed"
        detail = (await app_client.get(f"/api/v1/tasks/{task_id}")).json()
        assert detail["status"] == "completed"
        assert detail["stats"]["toolCalls"] >= 1
        events = await events_of(run_id)
        types = [e.event_type for e in events]
        assert "run.status" in types and "plan.updated" in types
        assert "tool.call.started" in types and "tool.call.failed" in types
        assert "run.completed" in types


# ── S2 多轮对话上下文 ─────────────────────────────────

async def test_s2_multi_turn_history_reaches_planner(app_client: AsyncClient, deps_available: bool):
    if not deps_available:
        pytest.skip("PG/Redis 未启动")
    async with OrchestratorPatch([
        _plan_response(["总结讨论"]),
        resp({"action": "done", "summary": "已总结"}),
        resp({"verdict": "pass", "summary": "完成"}),
    ]) as orch:
        r = await app_client.post("/api/v1/tasks", json={
            "title": "S2 多轮对话",
            "description": "请基于下面的讨论总结结论：第一轮我们确定了用 PostgreSQL；第二轮确定了连接池大小 5。"})
        task_id = r.json()["id"]
        run_id = await wait_run_created(app_client, task_id)
        run = await wait_terminal(run_id)
        assert str(getattr(run.status, "value", run.status)) == "completed"
        planner_call = orch.fake.calls[0]
        assert "PostgreSQL" in planner_call[1].content
        assert "连接池大小 5" in planner_call[1].content


# ── S3 失败→重规划成功 ────────────────────────────────

async def test_s3_fail_then_replan_succeeds(app_client: AsyncClient, deps_available: bool):
    if not deps_available:
        pytest.skip("PG/Redis 未启动")
    async with OrchestratorPatch([
        _plan_response(["初次尝试"]),
        resp({"action": "done", "summary": "初次完成但质量不佳"}),
        resp({"verdict": "fail", "summary": "缺少测试验证"}),
        resp({"steps": [{"index": 1, "title": "修订：补充测试并验证"}]}),
        resp({"action": "done", "summary": "修订完成，测试通过"}),
        resp({"verdict": "pass", "summary": "修订后达标"}),
    ]) as orch:
        r = await app_client.post("/api/v1/tasks", json={"title": "S3 重规划", "description": ""})
        run_id = await wait_run_created(app_client, r.json()["id"])
        run = await wait_terminal(run_id)
        assert str(getattr(run.status, "value", run.status)) == "completed"
        assert run.replan_count == 1
        events = await events_of(run_id)
        plans = [e for e in events if e.event_type == "plan.updated"]
        assert len(plans) >= 2
        assert plans[-1].payload["plan"]["revision"] == 2


# ── S4 工具超时→重试（服务层编排）────────────────────

async def test_s4_tool_timeout_retry(deps_available: bool):
    if not deps_available:
        pytest.skip("PG/Redis 未启动")
    from app.tools.base import ToolContext, ToolSpec, ToolResult

    task_id, run_id = await mk_run_direct(title="S4 超时重试", log_count=0)
    calls = {"n": 0}

    async def flaky(ctx: ToolContext, args: dict) -> ToolResult:
        calls["n"] += 1
        if calls["n"] == 1:
            await asyncio.sleep(10)  # 首次挂起 → 触发超时
        return ToolResult(ok=True, summary=f"第 {calls['n']} 次成功")

    factory = get_session_factory()
    # 权限覆盖置 auto：upsert 现有行（可能已被 S5 清理 PUT 创建为空对象），用后恢复
    async with factory() as session:
        existing = (await session.execute(
            select(Setting).where(Setting.key == "permissions")
        )).scalar_one_or_none()
        if existing is not None:
            existing.value = {"workspace.flaky": "auto"}
        else:
            session.add(Setting(key="permissions", value={"workspace.flaky": "auto"}))
        await session.commit()
    try:
        async with factory() as session:
            from app.services.harness import HarnessService
            from app.tools.registry import build_default_registry

            registry = build_default_registry()
            registry.register(ToolSpec(
                server="workspace", name="flaky", description="测试用不稳定工具",
                risk=RiskLevel.SAFE, parameters={}, handler=flaky))
            run = await session.get(AgentRun, run_id)
            task = await session.get(AgentTask, run.task_id)
            settings = get_settings()
            old_t, old_r = settings.TOOL_TIMEOUT_SECONDS, settings.TOOL_MAX_RETRIES
            settings.TOOL_TIMEOUT_SECONDS = 1
            settings.TOOL_MAX_RETRIES = 1
            try:
                outcome = await HarnessService(session, redis=None, registry=registry).execute_tool(
                    run, task, "workspace", "flaky", {})
                await session.commit()
            finally:
                settings.TOOL_TIMEOUT_SECONDS = old_t
                settings.TOOL_MAX_RETRIES = old_r
    finally:
        async with factory() as session:
            row = (await session.execute(
                select(Setting).where(Setting.key == "permissions")
            )).scalar_one_or_none()
            if row is not None:
                await session.delete(row)
                await session.commit()
    assert outcome.status == "succeeded"
    assert calls["n"] == 2                             # 超时后重试成功
    events = await events_of(run_id)
    completed = [e for e in events if e.event_type == "tool.call.completed"]
    assert completed and completed[0].payload["attempts"] == 2


# ── S5 权限拒绝 ───────────────────────────────────────

async def test_s5_permission_denied(app_client: AsyncClient, deps_available: bool):
    if not deps_available:
        pytest.skip("PG/Redis 未启动")
    # 记录测试前的 permissions 行，用后真实恢复（不残留空行污染默认值断言）
    factory = get_session_factory()
    async with factory() as session:
        prior = (await session.execute(
            select(Setting).where(Setting.key == "permissions")
        )).scalar_one_or_none()
        prior_value = None if prior is None else prior.value
    r = await app_client.put("/api/v1/settings/permissions",
                             json={"workspace.read_file": "disabled"})
    assert r.status_code == 200
    try:
        async with OrchestratorPatch([
            _plan_response(["读取文件"]),
            resp({"action": "tool", "server": "workspace", "tool": "read_file",
                  "args": {"path": "x.md"}}),
            resp({"action": "done", "summary": "工具被拒，跳过"}),
            resp({"verdict": "pass", "summary": "完成"}),
        ]) as orch:
            r2 = await app_client.post("/api/v1/tasks",
                                       json={"title": "S5 权限拒绝", "description": ""})
            run_id = await wait_run_created(app_client, r2.json()["id"])
            run = await wait_terminal(run_id)
            assert str(getattr(run.status, "value", run.status)) == "completed"
            events = await events_of(run_id)
            failed_tools = [e for e in events if e.event_type == "tool.call.failed"]
            assert failed_tools and failed_tools[0].payload.get("reason") == "tool_disabled"
    finally:
        # 恢复原状：原来无行 → 删除本测试创建的行；原来有行 → 还原旧值
        async with factory() as session:
            row = (await session.execute(
                select(Setting).where(Setting.key == "permissions")
            )).scalar_one_or_none()
            if row is not None:
                if prior_value is None:
                    await session.delete(row)
                else:
                    row.value = prior_value
                await session.commit()


# ── S6 审批通过→恢复原执行位置→完成 ───────────────────

async def test_s6_approval_approved_resumes(app_client: AsyncClient, deps_available: bool):
    if not deps_available:
        pytest.skip("PG/Redis 未启动")
    async with OrchestratorPatch([
        _plan_response(["写入报告文件"]),
        resp({"action": "tool", "server": "workspace", "tool": "write_file",
              "args": {"path": "report.md", "content": "S6 审批通过后写入"}}),
        resp({"action": "done", "summary": "报告已写入"}),
        resp({"verdict": "pass", "summary": "报告完成"}),
    ]) as orch:
        r = await app_client.post("/api/v1/tasks", json={"title": "S6 审批通过", "description": ""})
        task_id = r.json()["id"]
        run_id = await wait_run_created(app_client, task_id)
        await wait_suspended(run_id)
        approvals = (await app_client.get("/api/v1/approvals?status=pending")).json()["items"]
        apv = next(a for a in approvals if a["runId"] == run_id)
        r2 = await app_client.post(f"/api/v1/approvals/{apv['id']}",
                                   json={"decision": "approved", "comment": "S6 批准"})
        assert r2.status_code == 200
        run = await wait_terminal(run_id)
        assert str(getattr(run.status, "value", run.status)) == "completed"
        from pathlib import Path

        ws = Path(get_settings().WORKSPACE_BASE) / task_id
        assert (ws / "report.md").read_text("utf-8") == "S6 审批通过后写入"
        events = await events_of(run_id)
        resolved = [e for e in events if e.event_type == "approval.resolved"]
        assert resolved and resolved[0].payload["status"] == "approved"


# ── S7 审批拒绝→Replanner ────────────────────────────

async def test_s7_approval_rejected_replans(app_client: AsyncClient, deps_available: bool):
    if not deps_available:
        pytest.skip("PG/Redis 未启动")
    async with OrchestratorPatch([
        _plan_response(["危险写入"]),
        resp({"action": "tool", "server": "workspace", "tool": "write_file",
              "args": {"path": "danger.md", "content": "x"}}),
        resp({"steps": [{"index": 1, "title": "改用安全方案输出结论"}]}),
        resp({"action": "done", "summary": "安全方案完成"}),
        resp({"verdict": "pass", "summary": "完成"}),
    ]) as orch:
        r = await app_client.post("/api/v1/tasks", json={"title": "S7 审批拒绝", "description": ""})
        task_id = r.json()["id"]
        run_id = await wait_run_created(app_client, task_id)
        await wait_suspended(run_id)
        approvals = (await app_client.get("/api/v1/approvals?status=pending")).json()["items"]
        apv = next(a for a in approvals if a["runId"] == run_id)
        r2 = await app_client.post(f"/api/v1/approvals/{apv['id']}",
                                   json={"decision": "rejected", "comment": "S7 拒绝"})
        assert r2.status_code == 200
        run = await wait_terminal(run_id)
        assert str(getattr(run.status, "value", run.status)) == "completed"
        assert run.replan_count == 1
        from pathlib import Path

        assert not (Path(get_settings().WORKSPACE_BASE) / task_id / "danger.md").exists()
        events = await events_of(run_id)
        assert any(e.event_type == "approval.resolved" and e.payload["status"] == "rejected"
                   for e in events)


# ── S8 SSE Last-Event-ID 续传 ─────────────────────────

async def test_s8_sse_last_event_id_resume(app_client: AsyncClient, deps_available: bool):
    if not deps_available:
        pytest.skip("PG/Redis 未启动")
    task_id, run_id = await mk_run_direct(title="S8 SSE 续传", log_count=4)
    # 场景改用终态 run：SSE 服务端在终态且无新事件时优雅关闭，避免非终态轮询永不结束
    factory = get_session_factory()
    async with factory() as session:
        run = await session.get(AgentRun, run_id)
        run.status = TaskStatus.COMPLETED
        run.finished_at = datetime.now(timezone.utc)
        await session.commit()
    async with app_client.stream(
        "GET", f"/api/v1/runs/{run_id}/events",
        headers={"Accept": "text/event-stream", "Last-Event-ID": "2"},
    ) as r:
        assert r.headers["content-type"].startswith("text/event-stream")
        it = r.aiter_bytes()
        buf = ""
        ids: list[int] = []
        try:
            while True:
                buf += (await asyncio.wait_for(it.__anext__(), timeout=8)).decode("utf-8", "replace")
                while "\n\n" in buf:
                    raw, buf = buf.split("\n\n", 1)
                    for line in raw.split("\n"):
                        if line.startswith("id:"):
                            ids.append(int(line[3:].strip()))
        except (asyncio.TimeoutError, StopAsyncIteration):
            pass
    assert ids and ids == sorted(ids) and min(ids) > 2  # 只收到 seq>2 的续传


# ── S9 服务重启恢复 + Snapshot 重建 ───────────────────

async def test_s9_restart_recovery_and_snapshot_rebuild(deps_available: bool):
    if not deps_available:
        pytest.skip("PG/Redis 未启动")
    task_id, run_id = await mk_run_direct(title="S9 重启恢复", log_count=2,
                                          with_plan=("done", "pending"))
    factory = get_session_factory()
    async with factory() as session:
        # 本 run 造 v1 初始快照（模拟重启前已有上下文历史）
        from app.context.manager import ContextManager

        my_run = await session.get(AgentRun, run_id)
        my_task = await session.get(AgentTask, my_run.task_id)
        await ContextManager(session)._save_snapshot(
            my_run, await ContextManager(session).assemble(my_run, my_task),
            trigger=ContextTrigger.INITIAL)
        await session.commit()
    async with OrchestratorPatch([
        resp({"action": "done", "summary": "重启后继续完成剩余步骤"}),
        resp({"verdict": "pass", "summary": "恢复后复核通过"}),
    ]) as orch:
        await orch.recover_on_startup(run_id=run_id)
        run = await wait_terminal(run_id)
        assert str(getattr(run.status, "value", run.status)) == "completed"
        assert run.replan_count == 0
    factory = get_session_factory()
    async with factory() as session:
        snaps = list((await session.execute(
            select(ContextSnapshot).where(ContextSnapshot.run_id == run_id)
            .order_by(ContextSnapshot.version.asc())
        )).scalars().all())
        assert snaps and snaps[-1].is_current is True
        assert snaps[0].trigger.value == "initial"


# ── S10 Skill 回滚 ────────────────────────────────────

async def test_s10_skill_rollback_end_to_end(app_client: AsyncClient, deps_available: bool):
    if not deps_available:
        pytest.skip("PG/Redis 未启动")
    slug = f"b9-rollback-{uuid.uuid4().hex[:8]}"
    factory = get_session_factory()
    async with factory() as session:
        skill = Skill(name=slug, slug=slug, description="B9 回滚场景",
                      category="testing", status="active", current_version="1.1.0")
        session.add(skill)
        await session.flush()
        session.add(SkillVersion(skill_id=skill.id, version="1.0.0",
                                 changelog="1.0.0 发布", content="稳定版本内容",
                                 source_type="manual", created_at=_now(), updated_at=_now()))
        session.add(SkillVersion(skill_id=skill.id, version="1.1.0",
                                 changelog="1.1.0 发布", content="被改坏的内容",
                                 source_type="manual", created_at=_now(), updated_at=_now()))
        await session.commit()
        skill_id = skill.id
    r = await app_client.post(f"/api/v1/skills/{skill_id}/rollback",
                              json={"targetVersion": "1.0.0", "reason": "S10 回滚场景"})
    assert r.status_code == 200
    assert r.json()["currentVersion"] == "1.1.1"
    vs = (await app_client.get(f"/api/v1/skills/{skill_id}/versions")).json()["items"]
    rolled = next(v for v in vs if v["version"] == "1.1.1")
    assert rolled["content"] == "稳定版本内容"
    events = (await app_client.get("/api/v1/skills/events?skillId=" + skill_id)).json()["items"]
    assert any(e["type"] == "rolled_back" for e in events)
    async with OrchestratorPatch([_plan_response(["复用回滚版本"]),
                                  resp({"action": "done"}), resp({"verdict": "pass"})]) as orch:
        task = (await app_client.post("/api/v1/tasks", json={"title": slug, "skillIds": [skill_id]})).json()
        await wait_terminal(await wait_run_created(app_client, task["id"]))
        prompt = orch.fake.calls[1][1].content
        assert "稳定版本内容" in prompt and "被改坏的内容" not in prompt and "1.1.1" in prompt


# ── S11 RAG 导入→检索→引用 ────────────────────────────

async def test_s11_rag_search_with_citation(app_client: AsyncClient, deps_available: bool,
                                            tmp_path):
    if not deps_available:
        pytest.skip("PG/Redis 未启动")
    reset_rag_service()
    settings = get_settings()
    old_dir = settings.RAG_DATA_DIR
    settings.RAG_DATA_DIR = str(tmp_path)
    try:
        from app.rag.service import RagService

        svc = RagService()
        await svc.import_document("b9-deploy.md",
                                  "# 部署手册\n\n灰度发布：先 5% 流量观察 30 分钟。\n".encode("utf-8"))
        r = await app_client.post("/api/v1/memory/search",
                                  json={"query": "灰度发布 流量", "topK": 3})
        assert r.status_code == 200
        hits = [i for i in r.json()["items"] if i["source"] == "document"]
        assert hits
        top = hits[0]
        assert top["docId"] == "b9-deploy" and "灰度" in top["content"]
        assert top["citation"].startswith("b9-deploy.md")  # 引用来源追踪
    finally:
        settings.RAG_DATA_DIR = old_dir
        reset_rag_service()


# ── S12 压缩触发→事件→快照链 ──────────────────────────

async def test_s12_compression_threshold(app_client: AsyncClient, deps_available: bool):
    if not deps_available:
        pytest.skip("PG/Redis 未启动")
    task_id, run_id = await mk_run_direct(title="S12 压缩", log_count=1,
                                          with_plan=("done",))
    factory = get_session_factory()
    async with factory() as session:
        from app.models.conversation import Conversation, Message

        conv = Conversation(task_id=task_id, user_id=(await session.get(AgentTask, task_id)).user_id,
                            title="S12 压缩")
        session.add(conv)
        await session.flush()
        for i in range(6):
            session.add(Message(conversation_id=conv.id, run_id=None, role=AgentRole.USER,
                                content=f"历史片段 {i}：" + "多轮上下文素材" * 40,
                                created_at=_now()))
        # v1 初始快照（与 orchestrator _create_run 行为一致）
        run = await session.get(AgentRun, run_id)
        task = await session.get(AgentTask, task_id)
        from app.context.manager import ContextManager

        await ContextManager(session)._save_snapshot(
            run, await ContextManager(session).assemble(run, task),
            trigger=ContextTrigger.INITIAL)
        session.add(Setting(key="system", value={"contextWindowTokens": 32000,
                                                 "compressionThreshold": 1}))
        await session.commit()
    try:
        from app.context.manager import ContextManager

        async with factory() as session:
            run = await session.get(AgentRun, run_id)
            task = await session.get(AgentTask, task_id)
            snap, window = await ContextManager(session).maybe_compress(run, task, llm=None)
            await session.commit()
        assert snap is not None and snap.before_tokens > snap.after_tokens
        async with factory() as session:
            rows = list((await session.execute(
                select(ContextSnapshot).where(ContextSnapshot.run_id == run_id)
                .order_by(ContextSnapshot.version.asc())
            )).scalars().all())
            assert [(r.version, r.is_current) for r in rows] == [(1, False), (2, True)]
        base = f"/api/v1/context/sessions/{run_id}/snapshots"
        assert (await app_client.post(base + "/" + rows[0].id + "/restore")).status_code == 409
        async with factory() as session:
            (await session.get(AgentRun, run_id)).status = TaskStatus.COMPLETED
            await session.commit()
        for version, source in enumerate(rows, 3):
            assert (await app_client.post(base + "/" + source.id + "/restore")).status_code == 200
            chain = (await app_client.get(base)).json()["items"]
            assert len(chain) == version and chain[-1]["current"]
            assert sum(s["current"] for s in chain) == 1
            async with factory() as session:
                window = await ContextManager(session).assemble(await session.get(AgentRun, run_id),
                                                                await session.get(AgentTask, task_id))
                assert window.compressed_text == (source.summary or "")
                assert "S12 压缩" in window.system_text
    finally:
        async with factory() as session:
            row = (await session.execute(
                select(Setting).where(Setting.key == "system")
            )).scalar_one_or_none()
            if row is not None:
                await session.delete(row)
                await session.commit()


# ── S13 Skill 自进化全链（P2）：自动发现→窗口注入→反馈候选→评估→审核发布→再复用 ──

async def test_s13_skill_self_evolution_loop(app_client: AsyncClient, deps_available: bool):
    if not deps_available:
        pytest.skip("PG/Redis 未启动")
    from app.models.skill import Skill as SkillModel

    slug = f"b13-canary-{uuid.uuid4().hex[:8]}"
    factory = get_session_factory()
    # 1) 预置一个 active 技能（内容含三节结构 + 标记串）
    async with factory() as session:
        skill = SkillModel(
            name="灰度金丝雀检查清单", slug=slug, description="上线前金丝雀灰度流量检查",
            category="workflow", status="active", current_version="0.1.0")
        session.add(skill)
        await session.flush()
        session.add(SkillVersion(
            skill_id=skill.id, version="0.1.0", changelog="初始",
            content="灰度检查清单已加载：上线先切 5% 流量，观察指标后再逐步放量",
            source_type="manual",
            created_at=_now(), updated_at=_now()))
        await session.commit()
        skill_id = skill.id

    # 2) 创建任务（不传 skillIds → 自动发现）并真实执行到终态
    async with OrchestratorPatch([
        _plan_response(["按清单执行灰度上线"]),
        resp({"action": "done", "summary": "已按清单完成灰度上线"}),
        resp({"verdict": "pass", "summary": "通过"}),
    ]) as orch:
        r = await app_client.post("/api/v1/tasks", json={
            "title": "执行灰度金丝雀上线",
            "description": "参考灰度金丝雀检查清单完成上线并验证流量",
        })
        assert r.status_code == 201
        run_id = await wait_run_created(app_client, r.json()["id"])
        run = await wait_terminal(run_id)
        assert str(getattr(run.status, "value", run.status)) == "completed"
        task_id = r.json()["id"]
        detail = (await app_client.get(f"/api/v1/tasks/{task_id}")).json()
        assert skill_id in (detail.get("skillIds") or [])          # 自动发现已注入
        # 3) 技能内容真实进入提示词（Executor 窗口 [引用 Skill] 段）
        prompt_text = "\n".join(m.content for call in orch.fake.calls for m in call)
        assert "灰度检查清单已加载" in prompt_text

    # 4) 反馈候选：匹配到现有技能 → REVISE 候选 + 确定性评估（before/after）
    from app.skills.service import SkillService

    async with factory() as session:
        cand = await SkillService(session).propose_candidate_from_run(run_id)
        await session.commit()
    assert cand.kind == "revise" and cand.skillId == skill_id
    assert cand.status == "pending"
    async with factory() as session:
        assert (await session.get(SkillModel, skill_id)).current_version == "0.1.0"
    assert cand.evaluation is not None
    assert cand.evaluation.suite == "structure-v1"
    assert cand.evaluation.after > cand.evaluation.before >= 0.0

    # 5) 审核发布（唯一发布路径）→ current_version 前移
    r2 = await app_client.post(f"/api/v1/skills/candidates/{cand.id}/review",
                               json={"decision": "approved", "comment": "S13 批准"})
    assert r2.status_code == 200, r2.text
    after = (await app_client.get(f"/api/v1/skills/{skill_id}")).json()
    assert after["currentVersion"] == "0.1.1"
    vs = (await app_client.get(f"/api/v1/skills/{skill_id}/versions")).json()["items"]
    assert any(v["version"] == "0.1.1" and "灰度金丝雀" in v["content"] for v in vs)

    # 6) 再复用：新任务再次自动匹配（版本更新后仍被发现）
    async with OrchestratorPatch([
        _plan_response(["再次按清单执行"]),
        resp({"action": "done", "summary": "完成"}),
        resp({"verdict": "pass", "summary": "通过"}),
    ]) as orch:
        r3 = await app_client.post("/api/v1/tasks", json={
            "title": "金丝雀灰度第二次上线", "description": "按检查清单再走一次"})
        run_id2 = await wait_run_created(app_client, r3.json()["id"])
        run2 = await wait_terminal(run_id2)
        assert str(getattr(run2.status, "value", run2.status)) == "completed"
        detail2 = (await app_client.get(f"/api/v1/tasks/{r3.json()['id']}")).json()
        assert skill_id in (detail2.get("skillIds") or [])
        assert "0.1.1" in orch.fake.calls[1][1].content



# ── S14 RAG 引用回答 + 拒答（P3：证据约束 / 无效引用拒绝 / 证据不足拒答）──

async def test_s14_rag_answer_citation_and_refusal(app_client: AsyncClient, deps_available: bool,
                                                   tmp_path, monkeypatch):
    if not deps_available:
        pytest.skip("PG/Redis 未启动")
    reset_rag_service()
    settings = get_settings()
    old_dir, old_backend = settings.RAG_DATA_DIR, settings.RAG_VECTOR_STORE
    settings.RAG_DATA_DIR = str(tmp_path)
    settings.RAG_VECTOR_STORE = "file"     # E2E 固定 file 库（离线确定性）

    # 离线确定性：stub LLM（不依赖真实 GLM key/网络；返回内容带 [1] 引用）
    from app.llm.client import LLMResponse
    from app.rag import service as rag_service_mod

    class _StubLLM:
        configured = True

        async def chat(self, messages, **kwargs):
            return LLMResponse(content="灰度发布先切 5% 流量观察 30 分钟 [1]。",
                               model="stub", prompt_tokens=10, completion_tokens=8)

    class _StubLLMInvalidCite:
        configured = True

        async def chat(self, messages, **kwargs):
            return LLMResponse(content="结论 [99]（引用越界）与 [1]（有效）。",
                               model="stub", prompt_tokens=10, completion_tokens=8)

    monkeypatch.setattr(rag_service_mod, "get_llm_client", lambda: _StubLLM())
    try:
        from app.rag.service import RagService

        svc = RagService()
        await svc.import_document(
            "b9-deploy.md",
            "# 部署手册\n\n## 灰度发布\n\n灰度发布先切 5% 流量观察 30 分钟，错误率低于 0.1% 后放大。\n".encode("utf-8"))

        # 1) 引用回答：mode=llm，引用定位到 doc+chunk
        r = await app_client.post("/api/v1/memory/answer",
                                  json={"query": "灰度发布流量怎么切", "topK": 3})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["mode"] == "llm" and body["answer"]
        assert "[1]" in body["answer"]
        assert body["citations"] and body["citations"][0]["docId"] == "b9-deploy"
        assert body["citations"][0]["chunkId"].startswith("b9-deploy:")
        assert body["citations"][0]["source"].startswith("b9-deploy.md")
        assert body["invalidCitations"] == []

        # 2) 无效引用拒绝：模型返回越界 [99] → 剥离并如实报告
        monkeypatch.setattr(rag_service_mod, "get_llm_client", lambda: _StubLLMInvalidCite())
        r2 = await app_client.post("/api/v1/memory/answer",
                                   json={"query": "灰度发布流量怎么切", "topK": 3})
        body2 = r2.json()
        assert body2["mode"] == "llm"
        assert body2["invalidCitations"] == [99]
        assert "[99]" not in body2["answer"] and "[1]" in body2["answer"]

        # 3) 证据不足拒答：与语料无关的问题 → answer=null，不编造
        monkeypatch.setattr(rag_service_mod, "get_llm_client", lambda: _StubLLM())
        r3 = await app_client.post("/api/v1/memory/answer",
                                   json={"query": "红烧肉怎么做好吃", "topK": 3})
        body3 = r3.json()
        assert body3["mode"] == "refusal" and body3["answer"] is None
        assert body3["refusal"]

        # 4) 知识库为空拒答
        await svc.delete_document("b9-deploy")
        r4 = await app_client.post("/api/v1/memory/answer",
                                   json={"query": "灰度发布", "topK": 3})
        body4 = r4.json()
        assert body4["mode"] == "refusal" and body4["answer"] is None
        assert "知识库为空" in body4["refusal"]
    finally:
        settings.RAG_DATA_DIR, settings.RAG_VECTOR_STORE = old_dir, old_backend
        reset_rag_service()


async def test_s15_code_repair_and_real_pytest(app_client):
    """Real controlled workspace, child pytest, false pass veto, approval and REST replay."""
    from pathlib import Path
    def tool(name, **args):
        return resp({"action": "tool", "server": "workspace", "tool": name, "args": args})
    done = resp({"action": "done"})
    verdict = resp({"verdict": "pass", "summary": "review"})
    async with OrchestratorPatch([
        _plan_response(["创建测试并运行"]),
        tool("write_file", path="test_sum.py", content="def test_sum():\n    assert 2+2 == 5\n"),
        tool("read_file", path="test_sum.py"), tool("run_tests"), done, verdict,
        _plan_response(["修复断言并重新测试"]),
        tool("write_file", path="test_sum.py", content="def test_sum():\n    assert 2+2 == 4\n"),
        tool("run_tests"), done, verdict,
    ]) as orch:
        task = (await app_client.post("/api/v1/tasks", json={"title": "S15 验收求和测试"})).json()
        rid = await wait_run_created(app_client, task["id"])
        for expected in ["write_file", "run_tests"] * 2:
            for _ in range(150):
                pending = (await app_client.get("/api/v1/approvals")).json()["items"]
                approval = next((a for a in pending if a["runId"] == rid), None)
                if approval:
                    break
                await asyncio.sleep(.1)
            assert approval and approval["tool"] == "workspace." + expected
            assert (await app_client.post("/api/v1/approvals/" + approval["id"],
                                          json={"decision": "approved"})).status_code == 200
        run = await wait_terminal(rid)
        assert run.status == "completed" and run.replan_count == 1
        assert "assert 2+2 == 5" in orch.fake.calls[3][1].content
        assert "最近测试未通过" in orch.fake.calls[6][1].content
        assert "2+2 == 4" in (Path(get_settings().WORKSPACE_BASE) / task["id"] / "test_sum.py").read_text()
        base = "/api/v1/runs/" + rid
        tests = (await app_client.get(base + "/tests")).json()["items"]
        assert [(t["failed"], t["passed"]) for t in tests] == [(1, 0), (0, 1)]
        assert [t["exitCode"] for t in tests] == [1, 0]
        assert all(t["command"][:3] == ["python", "-m", "pytest"] for t in tests)
        evidence = await events_of(rid)
        reviews = [e.payload for e in evidence if e.event_type == "review.completed"]
        assert reviews[0]["modelVerdict"] == "pass" and reviews[0]["verdict"] == "fail"
        assert reviews[1]["verdict"] == "pass"
        assert all(e.payload["provider"] == "injected" for e in evidence if e.event_type == "model.completed")
        assert "2+2 == 4" in orch.fake.calls[-1][1].content
        from scripts.real_llm import verify
        stream = (await app_client.get(base + "/events")).json()["items"]
        assert verify("repair", stream, Path(get_settings().WORKSPACE_BASE) / task["id"]) == "MOCK"
        files = [d["files"][0] for d in (await app_client.get(base + "/diffs")).json()["items"]]
        assert [f["change"] for f in files] == ["added", "modified"]
        assert "-    assert 2+2 == 5" in files[1]["patch"]
        assert any(e.event_type == "run.report" for e in await events_of(rid))
        assert (await app_client.get("/api/v1/eval/metrics")).json()["modelCalls"] >= 11
        assert (await app_client.get("/api/v1/runs")).json()["total"] >= 1

    async with OrchestratorPatch([_plan_response(["复查"]), done, verdict]) as orch:
        follow = await app_client.post("/api/v1/tasks/" + task["id"] + "/messages",
                                       json={"content": "保留求和断言并复查"})
        assert follow.status_code == 200
        next_id = await wait_run_created(app_client, task["id"])
        assert next_id != rid and (await wait_terminal(next_id)).status == "completed"
        assert "保留求和断言并复查" in orch.fake.calls[0][1].content


async def test_s16_mcp_registry(app_client):
    from app.models.misc import Setting
    factory = get_session_factory()
    base = "/api/v1/settings/mcp"
    server = {"id": "local", "commandOrUrl": "builtin:filesystem", "enabled": True}
    try:
        assert (await app_client.put(base, json={"servers": [server]})).status_code == 200
        discovered = (await app_client.post(base + "/local/discover")).json()
        echo = next(t for t in discovered["tools"] if t["name"] == "echo")
        assert echo["inputSchema"]["required"] == ["text"]
        assert (await app_client.post(base + "/local/call",
                                      json={"name": "echo", "args": {"text": 42}})).status_code == 422
        async with OrchestratorPatch([
            _plan_response(["MCP 验收"]),
            resp({"action": "tool", "server": "local", "tool": "echo", "args": {"text": "MCP_OK"}}),
            resp({"action": "done"}), resp({"verdict": "pass"}),
        ]) as orch:
            r = await app_client.post("/api/v1/tasks", json={"title": "S16 MCP 回显"})
            rid = await wait_run_created(app_client, r.json()["id"])
            await wait_suspended(rid)
            pending = (await app_client.get("/api/v1/approvals")).json()["items"]
            apv = next(a for a in pending if a["runId"] == rid)
            await app_client.post("/api/v1/approvals/" + apv["id"], json={"decision": "approved"})
            assert (await wait_terminal(rid)).status == "completed"
            assert "local.echo" in orch.fake.calls[0][0].content
            assert "MCP_OK" in orch.fake.calls[2][1].content
            logs = await events_of(rid)
            assert any(e.event_type == "tool.call.completed" and e.payload["summary"] == "MCP_OK" for e in logs)
    finally:
        async with factory() as session:
            row = await session.scalar(select(Setting).where(Setting.key == "mcp"))
            if row and row.value["servers"][0]["id"] == "local":
                await session.delete(row)
                await session.commit()
