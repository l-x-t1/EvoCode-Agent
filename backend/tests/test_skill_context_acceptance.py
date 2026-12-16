"""Real isolated PG, tools, child pytest and process handoff. Scripted LLM/approver only."""

import asyncio
from datetime import datetime, timedelta, timezone
import sys
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.engine import make_url

from app.agents.orchestrator import AgentOrchestrator
from app.context.manager import ContextManager, ContextWindow, estimate_tokens
from app.core.config import get_settings
from app.core.enums import ContextTrigger
from app.db.session import dispose_engine, get_session_factory, init_engine
from app.models.context import MemoryItem
from app.models.conversation import Conversation, Message
from app.models.execution import ToolCall
from app.models.misc import ModelUsage
from app.models.task import AgentRun, AgentTask
from tests.test_e2e_helpers import FakeLLM, events_of, mk_run_direct, resp, wait_terminal
from tests.test_e2e_scenarios import OrchestratorPatch, wait_run_created

API = "/api/v1"


def _isolated():
    url = make_url(get_settings().DATABASE_URL)
    return url.host in ("127.0.0.1", "localhost", "::1") and url.database.startswith("evocode_check_")


@pytest.fixture
def isolated():
    if not _isolated():
        pytest.skip("Run via python -m scripts.acceptance against a fresh test database")


def test_context_budget_reserves_all_segments():
    long_text = "文本" * 8000
    window = ContextWindow("run", "task", window_tokens=1600, system_text="goal" + long_text,
                           memory_text="preference", skill_text="procedure" + long_text,
                           working_text=long_text + "src/changed.py", history_text=long_text + "latest",
                           compressed_text="prior" + long_text)
    block = window.block()
    assert all(marker in block for marker in ("preference", "procedure", "prior", "goal",
                                               "src/changed.py", "latest"))
    assert estimate_tokens(block) <= 1600 and len(window.block(120)) <= 120


async def _long_history(count=20):
    tid, rid = await mk_run_direct("长任务保留验收条件", with_plan=("done", "pending"))
    async with get_session_factory()() as session:
        task = await session.get(AgentTask, tid)
        conv = Conversation(task_id=tid, user_id=task.user_id, title=task.title)
        session.add(conv)
        await session.flush()
        start = datetime.now(timezone.utc) - timedelta(minutes=10)
        for i in range(count):
            session.add(Message(conversation_id=conv.id, role="user", created_at=start+timedelta(seconds=i),
                                content=f"约束第{i}项 " + "保留明细与合计" * 35))
        await session.commit()
    return tid, rid, conv.id


async def _checkpoint(tid, rid):
    """Only the short-lived child writes these snapshots. It exits with an unfinished run."""
    if not _isolated():
        raise RuntimeError("Requires isolated acceptance database")
    init_engine(get_settings())
    try:
        async with get_session_factory()() as session:
            task = await session.get(AgentTask, tid)
            run = await session.get(AgentRun, rid)
            assert run.task_id == tid and run.status == "executing"
            manager = ContextManager(session)
            await manager._save_snapshot(run, await manager.assemble(run, task), trigger=ContextTrigger.INITIAL)
            snap, window = await manager.maybe_compress(run, task)
            assert snap.before_tokens > snap.after_tokens and snap.version == 2
            assert "约束第0项" in snap.summary and "约束第19项" in window.history_text
            await session.commit()
    finally:
        await dispose_engine()


async def test_checkpoint_handoff_and_restore(isolated, app_client):
    tid, rid, _ = await _long_history()
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "tests.test_skill_context_acceptance", tid, rid)
    assert await asyncio.wait_for(child.wait(), timeout=45) == 0
    memory = (await app_client.post(API+"/memory/items", json={"content": "默认采用 UTF-8"})).json()
    fake = FakeLLM([resp({"action": "done", "summary": "补齐余下步骤"}),
                    resp({"verdict": "pass", "summary": "复核完成"})])
    orch = AgentOrchestrator(llm=fake)
    try:
        await orch.recover_on_startup(run_id=rid)
        assert (await wait_terminal(rid)).status == "completed"
        assert len(fake.calls) == 2
        prompt = fake.calls[0][1].content
        assert all(s in prompt for s in ("默认采用 UTF-8", "约束第0项", "约束第19项", "步骤 0", "步骤 1"))
        base = f"{API}/context/sessions/{rid}/snapshots"
        chain = (await app_client.get(base)).json()["items"]
        assert [s["current"] for s in chain] == [False, True]
        restored = await app_client.post(f"{base}/{chain[1]['id']}/restore")
        assert restored.status_code == 200
        assert [s["current"] for s in (await app_client.get(base)).json()["items"]] == [False, False, True]
        async with get_session_factory()() as session:
            window = await ContextManager(session).assemble(await session.get(AgentRun, rid),
                                                           await session.get(AgentTask, tid))
            assert window.compressed_text == chain[1]["summary"]
            assert "补齐余下步骤" in window.history_text and "约束第19项" in window.history_text
        print("checkpoint", tid, rid, "versions 1/2/3", "MOCK decisions")
    finally:
        await orch.shutdown()
        await app_client.delete(API + "/memory/items/" + memory["id"])


async def test_summary_boundary_metering_and_budget(isolated, app_client, monkeypatch):
    tid, rid, conv_id = await _long_history()
    factory = get_session_factory()

    class DuringSummary(FakeLLM):
        async def chat(self, messages, **kw):
            async with factory() as other:
                other.add(Message(conversation_id=conv_id, role="user", content="压缩期间补充"))
                await other.commit()
            return await super().chat(messages, **kw)

    fake = DuringSummary([resp("保留此前验收条件")])
    async with factory() as session:
        run, task = await session.get(AgentRun, rid), await session.get(AgentTask, tid)
        manager = ContextManager(session)
        _, window = await manager.maybe_compress(run, task, llm=fake)
        assert "压缩期间补充" in window.history_text
        assert window.compressed_text == "保留此前验收条件"
        assert (await session.scalar(select(ModelUsage).where(ModelUsage.run_id == rid))).prompt_tokens == 10
        await session.commit()
        logs = [e.payload for e in await events_of(rid) if e.event_type == "model.completed"]
        assert [(p["agent"], p["provider"], p["tokens"]) for p in logs] == [("context", "injected", 15)]
        monkeypatch.setattr(get_settings(), "AGENT_MAX_MODEL_CALLS", 2)
        assert not await manager._summary_allowed(run)


async def _approve_fixture(client, rid, expected, args):
    # Only test fixtures in the isolated DB, never a live provider or unrelated approval.
    for _ in range(200):
        items = (await client.get(API + "/approvals")).json()["items"]
        item = next((a for a in items if a["runId"] == rid), None)
        if item:
            break
        await asyncio.sleep(.1)
    assert item and item["tool"] == "workspace." + expected
    async with get_session_factory()() as session:
        call = await session.get(ToolCall, item["toolCallId"])
        assert call.run_id == rid and call.args == args
    providers = {e.payload["provider"] for e in await events_of(rid) if e.event_type == "model.completed"}
    assert providers == {"injected"}
    decision = await client.post(API + "/approvals/" + item["id"], json={"decision": "approved"})
    assert decision.status_code == 200


async def test_trace_checks_concurrent_publication_reuse_rollback(isolated, app_client):
    tag = "price" + uuid4().hex
    base = API + "/skills"
    pending = base + "/candidates/"
    approve = {"decision": "approved"}
    candidate = (await app_client.post(base + "/candidates", json={
        "name": tag, "category": "testing", "scenario": tag, "instructions": "运行原始用例并核对总价计算结果",
        "caution": "保留现有断言"})).json()
    assert (await app_client.get(pending + candidate["id"] + "/checks")).json()["passed"]
    sid = (await app_client.post(pending + candidate["id"] + "/review", json=approve)).json()["skillId"]
    path = base + "/" + sid
    write = {"path": "pricing.py", "content": "def total(p, n): return p*n\n"}
    test = resp({"action": "tool", "server": "workspace", "tool": "run_tests", "args": {}})
    done = resp({"action": "done", "summary": "已核查"})
    passed = resp({"verdict": "pass", "summary": "复核完毕"})
    async with OrchestratorPatch([
        resp({"steps": [{"title": "复现计价异常", "tools": ["workspace.run_tests"]}]}),
        test, done, resp({"verdict": "fail", "summary": "计价异常"}),
        resp({"steps": [{"title": "修正单价乘数量并复测", "tools": ["workspace.write_file", "workspace.run_tests"]}]}),
        resp({"action": "tool", "server": "workspace", "tool": "write_file", "args": write}), test,
        done, passed,
    ]):
        task = (await app_client.post(API+"/tasks", json={"title": tag, "files": [
            {"path": "pricing.py", "content": "def total(p, n): return p+n\n"},
            {"path": "test_pricing.py", "content": "from pricing import total\ndef test_total(): assert total(6, 3)==18\n"}
        ]})).json()
        assert task["skillIds"] == [sid]
        rid = await wait_run_created(app_client, task["id"])
        for name, args in [("run_tests", {}), ("write_file", write), ("run_tests", {})]:
            await _approve_fixture(app_client, rid, name, args)
        assert (await wait_terminal(rid)).status == "completed"
    candidates = [(await app_client.post(base+"/from-run/"+rid)).json() for _ in range(2)]
    urls = [pending + c["id"] for c in candidates]
    checks = (await app_client.get(urls[0]+"/checks")).json()
    assert checks["passed"] and checks["baseVersion"] == "0.1.0"
    assert [t["exitCode"] for t in checks["tests"]] == [1, 0]
    content = candidates[0]["proposedContent"]
    assert "复现计价异常" not in content.partition("## 注意事项")[0]
    assert "历史失败步骤，需排查：复现计价异常" in content
    replies = await asyncio.gather(*(app_client.post(url+"/review", json=approve) for url in urls))
    assert sorted(r.status_code for r in replies) == [200, 409]
    stale = next(url for url, r in zip(urls, replies) if r.status_code == 409)
    assert not (await app_client.get(stale+"/checks")).json()["passed"]
    assert (await app_client.post(stale+"/review", json={"decision": "rejected"})).status_code == 200
    scores = (await app_client.get(path+"/evaluations")).json()["items"]
    replay = next(s for s in scores if s["suite"] == "trace-replay-v1")
    assert replay["after"] == 1 and replay["before"] < replay["after"] and replay["sampleSize"] == 5

    async def reuse():
        async with OrchestratorPatch([resp({"steps": [{"title": "核对历史经验"}]}), done, passed]) as orch:
            new_task = (await app_client.post(API+"/tasks", json={"title": tag})).json()
            new_run = await wait_run_created(app_client, new_task["id"])
            assert (await wait_terminal(new_run)).status == "completed"
            return new_task["id"], new_run, orch.fake.calls[1][1].content

    second_tid, second_rid, prompt = await reuse()
    assert "0.1.1" in prompt and "exitCode=1" in prompt
    rollback = await app_client.post(path+"/rollback", json={"targetVersion": "0.1.0"})
    assert rollback.json()["currentVersion"] == "0.1.2"
    async with get_session_factory()() as session:
        earlier = await ContextManager(session).assemble(await session.get(AgentRun, second_rid),
                                                        await session.get(AgentTask, second_tid))
        assert "0.1.1" in earlier.skill_text and "exitCode=1" in earlier.skill_text
    _, rolled_rid, current = await reuse()
    assert "0.1.2" in current and "保留现有断言" in current and "exitCode=1" not in current
    metrics = (await app_client.get(path)).json()["metrics"]
    assert metrics["usageCount"] == 3 and metrics["successRate"] == 1
    print("skill", sid, rid, second_rid, rolled_rid, "versions 0.1.0/1/2", "pytest exits 1,0", "MOCK decisions")


if __name__ == "__main__":
    asyncio.run(_checkpoint(*sys.argv[1:]))
