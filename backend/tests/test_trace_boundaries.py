"""Check audit and permission boundaries. Model verdicts here are protocol doubles only."""
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.agents.orchestrator import AgentOrchestrator, _current_evidence, _requested_reads, pending_tools
from app.core.config import Settings, get_settings
from app.core.enums import AgentRole, PlanStepStatus, TaskStatus, ToolCallStatus
from app.db.session import dispose_engine, get_session_factory, init_engine, probe_database
from app.llm.structured import decision_schema
from app.models.execution import AgentExecutionLog, Approval, ToolCall
from app.models.misc import Setting
from app.models.task import AgentRun, AgentTask, Plan, PlanStep
from app.repositories.users import UsersRepository
from app.services.harness import HarnessService
from app.tools.base import ToolArgError, ToolContext
from app.tools.registry import build_default_registry
from app.tools.workspace_tools import _delete_file, _run_tests, _write_file
from scripts.real_llm import verify


@pytest.fixture
async def trace(monkeypatch, tmp_path):
    """One uncommitted database transaction. Do not recover or schedule unrelated runs."""
    cfg = get_settings()
    monkeypatch.setattr(cfg, "WORKSPACE_BASE", str(tmp_path))
    monkeypatch.setattr(cfg, "AGENT_MAX_REPLANS", 0)
    init_engine(cfg)
    try:
        if not (await probe_database())[0]:
            pytest.skip("PostgreSQL unavailable")
        async with get_session_factory()() as session:
            user = await UsersRepository(session).get_or_create_dev_user("trace@evocode.local")
            task = AgentTask(user_id=user.id, title="Trace regression", status=TaskStatus.REVIEWING)
            session.add(task)
            await session.flush()
            run = AgentRun(task_id=task.id, status=task.status)
            session.add(run)
            await session.flush()
            plan = Plan(run_id=run.id)
            session.add(plan)
            await session.flush()
            step = PlanStep(plan_id=plan.id, idx=1, title="Check evidence", agent=AgentRole.EXECUTOR,
                            status=PlanStepStatus.DONE)
            session.add(step)
            await session.flush()
            yield session, run, task, step
    finally:
        await dispose_engine()


def _read(path):
    return {"server": "workspace", "tool": "read_file", "args": {"path": path}}


async def test_parallel_reads_overlap_and_each_produces_a_receipt(trace, monkeypatch, tmp_path):
    session, run, task, step = trace
    root = tmp_path / task.id
    root.mkdir()
    for name, content in [("one.md", "first"), ("two.md", "second")]:
        (root / name).write_text(content, encoding="utf8")

    harness = HarnessService(session)
    spec = harness.registry.get("workspace", "read_file")
    read = spec.handler
    gate = asyncio.Barrier(2)

    async def concurrent_read(ctx, args):
        # A sequential implementation cannot get past this barrier.
        await asyncio.wait_for(gate.wait(), timeout=2)
        return await read(ctx, args)

    monkeypatch.setattr(spec, "handler", concurrent_read)
    results = await harness.execute_parallel_reads(run, task, [_read("one.md"), _read("two.md")], step.id)
    assert [r.result["content"] for r in results] == ["first", "second"]
    events = (await session.scalars(select(AgentExecutionLog).where(
        AgentExecutionLog.run_id == run.id).order_by(AgentExecutionLog.seq))).all()
    assert [e.event_type for e in events] == ["tool.call.started"] * 2 + ["tool.call.completed"] * 2
    ids = {r.tool_call_id for r in results}
    assert len(ids) == 2 and {e.payload["toolCallId"] for e in events[2:]} == ids
    assert {e.payload["parallelGroup"] for e in events[2:]} == {results[0].tool_call_id}
    receipts = (await session.scalars(select(ToolCall).where(ToolCall.plan_step_id == step.id))).all()
    assert {r.id for r in receipts if r.status == ToolCallStatus.SUCCEEDED} == ids


async def test_parallel_batch_rejected_before_any_tool_starts(trace, monkeypatch):
    session, run, task, step = trace
    harness = HarnessService(session)
    first, second = _read("one.md"), _read("two.md")
    for invalid in (
        [first], [first] * 5,
        [first, dict(second, server="external")],
        [first, dict(second, tool="write_file", args={"path": "x", "content": ""})],
        [first, dict(second, tool="run_tests", args={})],
        [first, dict(second, args={"path": "two.md", "also": ["three.md"]})],
        [first, dict(second, args={"path": "two.md", "limit": True})],
    ):
        with pytest.raises(ToolArgError):
            await harness.execute_parallel_reads(run, task, invalid, step.id)
    with monkeypatch.context() as patch:
        patch.setattr(get_settings(), "TOOL_MAX_STEPS", 1)
        with pytest.raises(ToolArgError, match="预算"):
            await harness.execute_parallel_reads(run, task, [first, second], step.id)

    permissions = await session.scalar(select(Setting).where(Setting.key == "permissions"))
    if permissions is None:
        permissions = Setting(key="permissions")
        session.add(permissions)
    for policy in ("require_approval", "disabled"):
        permissions.value = {"permissions": [
            {"server": "workspace", "tool": "list_dir", "policy": policy}
        ]}
        await session.flush()
        with pytest.raises(ToolArgError, match="未获准"):
            await harness.execute_parallel_reads(run, task, [first, dict(second, tool="list_dir")], step.id)
    assert await session.scalar(select(ToolCall.id).where(ToolCall.run_id == run.id)) is None
    assert await session.scalar(select(AgentExecutionLog.id).where(AgentExecutionLog.run_id == run.id)) is None


def test_local_decoding_restricts_test_and_parallel_arguments(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_FULL_TESTS_ONLY", True)
    registry = build_default_registry()
    permitted = ["workspace.run_tests", "workspace.read_file", "workspace.write_file"]
    paths = ["src.py", "spec.md"]
    variants = decision_schema("executor", registry, permitted, paths)["oneOf"]
    test = next(v["properties"] for v in variants if
                v["properties"].get("tool", {}).get("const") == "run_tests")
    assert test["args"]["properties"] == {} and not test["args"]["additionalProperties"]
    batch = next(v["properties"]["calls"] for v in variants if "calls" in v["properties"])
    assert (batch["minItems"], batch["maxItems"]) == (2, 4)
    [only_read] = batch["items"]["oneOf"]
    fields = only_read["properties"]
    assert fields["tool"]["const"] == "read_file"
    assert "also" not in fields["args"]["properties"]
    assert fields["args"]["properties"]["path"]["enum"] == paths


async def test_full_suite_gate_is_also_enforced_at_execution(monkeypatch, tmp_path):
    """Decoded arguments are untrusted. Never start a process in this negative test."""
    from app.core.sandbox import DockerPytestProvider, LocalProcessProvider

    monkeypatch.setattr(get_settings(), "AGENT_FULL_TESTS_ONLY", True)
    forbidden = AsyncMock(side_effect=AssertionError("filtered pytest reached the runner"))
    for provider in (DockerPytestProvider, LocalProcessProvider):
        monkeypatch.setattr(provider, "run", forbidden)
    ctx = ToolContext("run", "task", tmp_path, 2, 1024)
    for args in ({"k": "smoke"}, {"k": ""}, {"paths": ["test_one.py"]}):
        with pytest.raises(ToolArgError, match="完整 pytest"):
            await _run_tests(ctx, args)
    forbidden.assert_not_awaited()


async def test_write_scope_exact_paths_and_empty_deny_all(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_WRITE_PATHS", '["draft.md"]')
    scope = Settings(_env_file=None).AGENT_WRITE_PATHS
    assert scope == ["draft.md"]
    monkeypatch.setattr(get_settings(), "AGENT_WRITE_PATHS", scope)
    schema = decision_schema("executor", build_default_registry(), ["workspace.write_file"])
    [variant] = schema["oneOf"]
    props = variant["properties"]["args"]["properties"]
    assert props["path"]["enum"] == scope and "create_dirs" not in props

    ctx = ToolContext("run", "task", tmp_path, 2, 1024)
    assert (await _write_file(ctx, {"path": "draft.md", "content": "one"})).ok
    for path in ("other.md", "./draft.md", "dir/draft.md", "DRAFT.md"):
        with pytest.raises(ToolArgError):
            await _write_file(ctx, {"path": path, "content": "two"})
    with pytest.raises(ToolArgError):
        await _write_file(ctx, {"path": "draft.md", "content": "two", "create_dirs": True})
    with pytest.raises(ToolArgError):
        await _delete_file(ctx, {"path": "draft.md"})

    monkeypatch.setattr(get_settings(), "AGENT_WRITE_PATHS", [])
    with pytest.raises(ToolArgError):
        await _write_file(ctx, {"path": "draft.md", "content": "two"})
    with pytest.raises(ToolArgError):
        await _delete_file(ctx, {"path": "draft.md"})
    assert [f.name for f in tmp_path.iterdir()] == ["draft.md"]
    assert (tmp_path / "draft.md").read_text(encoding="utf8") == "one"


@pytest.mark.parametrize("allowed", [None, ["notes.md"]])
async def test_write_scope_never_grants_approval(trace, monkeypatch, tmp_path, allowed):
    session, run, task, step = trace
    monkeypatch.setattr(get_settings(), "AGENT_WRITE_PATHS", allowed)
    harness = HarnessService(session)
    # Even an explicit 'auto' policy must not authorize a dangerous operation.
    monkeypatch.setattr(harness, "_permission_overrides",
                        AsyncMock(return_value={"workspace.write_file": "auto"}))
    result = await harness.execute_tool(run, task, "workspace", "write_file",
                                        {"path": "notes.md", "content": "note"}, step.id)
    assert result.status == "suspended" and result.approval_id
    approval = await session.get(Approval, result.approval_id)
    assert approval.tool_call_id == result.tool_call_id and approval.status == "pending"
    assert not (tmp_path / task.id / "notes.md").exists()


def test_read_receipts_must_cover_both_named_files():
    required = ["workspace.read_file"]
    paths = ["pricing.py", "test_pricing.py"]
    detail = "读取 pricing.py 和 test_pricing.py。"
    main = ToolCall(**_read("test_pricing.py"), status=ToolCallStatus.SUCCEEDED)
    failure = ToolCall(**_read("pricing.py"), status=ToolCallStatus.FAILED)
    assert pending_tools(required, detail, [main, failure], paths) == required
    main.args["also"] = ["pricing.py"]
    assert pending_tools(required, detail, [main, failure], paths) == []


def test_explicit_read_requests_only_match_named_project_paths():
    files = ["api.py", "src/api.py", "test_api.py", "spec.md"]
    assert _requested_reads("先读取 src/api.py 和 spec.md，再修改 api.py。", files) == [
        "src/api.py", "spec.md"]
    assert _requested_reads("Read test_api.py, then update api.py", files) == ["test_api.py"]
    assert _requested_reads("不要读取 api.py。读取 missing.py。", files) == []


def test_full_pytest_only_supersedes_earlier_workspace_test_receipts():
    old = ToolCall(server="workspace", tool="run_tests", args={"k": "subset"})
    external = ToolCall(server="external", tool="run_tests", args={})
    read = ToolCall(**_read("source.py"))
    suite = ToolCall(server="workspace", tool="run_tests", args={"paths": []})
    later = ToolCall(server="workspace", tool="run_tests", args={"k": "subset"})
    history = [old, external, read, suite, later]
    assert _current_evidence(history) == [external, read, suite, later]
    assert history[0] is old


@pytest.mark.parametrize("events", [
    [{"eventType": "model.completed", "payload": {}}],
    [{"seq": 1, "eventType": "model.completed", "payload": None}],
    [{"seq": 1, "eventType": "model.completed", "payload": []}],
    [{"seq": 1, "eventType": "run.completed", "payload": {"status": "completed"}}],
])
def test_malformed_evidence_fails_closed(events, tmp_path):
    assert verify("repair", events, tmp_path) == "FAIL"


@pytest.mark.parametrize(("earlier", "latest", "resolved"), [
    ({}, {}, True),
    ({"k": "subset"}, {}, True),
    ({"paths": ["one.py"]}, {"paths": ["one.py"]}, True),
    ({}, {"k": "subset"}, False),
    ({"paths": ["one.py"]}, {"paths": ["two.py"]}, False),
])
async def test_review_only_supersedes_failures_in_covered_scope(trace, monkeypatch,
                                                              earlier, latest, resolved):
    """MOCK a positive model verdict and verify the independent server-side gate."""
    session, run, task, step = trace
    start = datetime.now(timezone.utc)
    for index, args in enumerate((earlier, latest)):
        result = {"passed": index, "failed": 1 - index, "exitCode": 1 - index,
                  "logTail": "CURRENT_SUCCESS" if index else "EARLIER_FAILURE"}
        session.add(ToolCall(run_id=run.id, plan_step_id=step.id, server="workspace", tool="run_tests",
                             status=ToolCallStatus.SUCCEEDED if index else ToolCallStatus.FAILED,
                             args=args, result=result, created_at=start + timedelta(seconds=index)))
    await session.flush()

    orch = AgentOrchestrator(session_factory=get_session_factory())
    reviewer = AsyncMock(return_value={"verdict": "pass", "summary": "MOCK review"})
    monkeypatch.setattr(orch, "_chat_json", reviewer)
    await orch._phase_review(session, run, task)
    prompt = reviewer.await_args.kwargs["user"]
    assert "CURRENT_SUCCESS" in prompt
    assert ("EARLIER_FAILURE" not in prompt) == resolved
    assert run.status == (TaskStatus.COMPLETED if resolved else TaskStatus.FAILED)
    review = await session.scalar(select(AgentExecutionLog).where(
        AgentExecutionLog.run_id == run.id, AgentExecutionLog.event_type == "review.completed"))
    assert review.payload["modelVerdict"] == "pass"
    assert review.payload["verdict"] == ("pass" if resolved else "fail")
    stored = (await session.scalars(select(ToolCall).where(ToolCall.run_id == run.id)
                                    .order_by(ToolCall.created_at))).all()
    assert [r.result["exitCode"] for r in stored] == [1, 0]
