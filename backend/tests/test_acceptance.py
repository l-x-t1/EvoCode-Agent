"""Integration checks for the actual stores, API, approvals and snapshots."""
import pytest
from app.rag.store import create_vector_store
from app.rag.embedding import HashingEmbeddingProvider
from app.rag.service import RagService, reset_rag_service
from app.core.config import get_settings


@pytest.mark.parametrize("backend", ["file", "chroma"])
async def test_store_reload_delete_and_trace(tmp_path, backend):
    def reopen():
        return RagService(store=create_vector_store(tmp_path, backend),
                          provider=HashingEmbeddingProvider(), offline=True)
    rag = reopen()
    assert rag.store.backend == backend
    await rag.import_document("release.md", b"# Release\n\nCanary rollout starts with five percent.")
    restored = reopen()
    hits = await restored.search("Canary rollout")
    assert hits[0].ranks["bm25Rank"] == hits[0].ranks["vectorRank"] == 1
    answer = await restored.answer("Canary rollout")
    assert answer.mode == "extractive"
    c = answer.citations[0]
    assert restored.store.get(c.chunk_id).source == c.source
    assert c.doc_id == "release" and "five percent" in answer.answer
    assert await restored.delete_document("release") == 1
    assert not reopen().store.all_chunks()
    assert (await rag.answer("Canary rollout")).mode == "refusal"


async def test_document_http(app_client, tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "RAG_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(get_settings(), "RAG_VECTOR_STORE", "file")
    reset_rag_service()
    try:
        prefix = "/api/v1/memory"
        r = await app_client.post(prefix + "/documents?filename=notes.txt", content=b"Canary rollout")
        assert r.status_code == 201
        ans = (await app_client.post(prefix + "/answer", json={"query": "Canary"})).json()
        url = prefix + "/chunks/" + ans["citations"][0]["chunkId"]
        assert (await app_client.get(url)).json()["text"] == "Canary rollout"
        assert (await app_client.delete(prefix + "/documents/notes")).json()["removed"] == 1
        assert (await app_client.get(url)).status_code == 404
    finally:
        reset_rag_service()


def test_redacted_event_payload():
    from app.core.logging import redact
    payload = {"args": {"apiKey": "example"}, "patch": "+Authorization: Bearer example",
               "error": "postgresql://example:example@localhost/test"}
    assert "example" not in str(redact(payload))


async def test_delete_approval_and_redacted_history(app_client):
    from app.db.session import get_session_factory
    from app.models.task import AgentTask, AgentRun
    from app.models.execution import Approval
    from app.services.harness import HarnessService
    from tests.test_e2e_helpers import mk_run_direct
    from pathlib import Path

    tid, rid = await mk_run_direct("单文件变更")
    root = Path(get_settings().WORKSPACE_BASE) / tid
    root.mkdir(parents=True, exist_ok=True)
    target = root / "note.txt"
    target.write_text("password=example", encoding="utf8")
    async with get_session_factory()() as session:
        svc = HarnessService(session)
        result = await svc.execute_tool(await session.get(AgentRun, rid), await session.get(AgentTask, tid),
                                        "workspace", "delete_file", {"path": "note.txt"})
        assert result.status == "suspended" and target.exists()
        (await session.get(Approval, result.approval_id)).status = "approved"
        assert (await svc.resume_tool_call(result.tool_call_id)).status == "succeeded"
        await session.commit()
    assert not target.exists()
    diff = (await app_client.get("/api/v1/runs/" + rid + "/diffs")).json()["items"][0]["files"][0]
    assert diff["change"] == "deleted" and diff["deletions"] == 1 and "example" not in diff["patch"]


async def test_offline_golden():
    from app.rag.eval import run_eval
    result = await run_eval(top_k=5)
    assert result.citation_total and result.citation_validity == 1
    assert result.refusal_total and result.refusal_rate == 1
    assert result.recall_at_k > 0 and result.precision_at_k > 0 and result.mrr > 0


def test_protected_workspace_metadata(tmp_path):
    from app.core.security import SecurityViolation, WorkspaceGuard
    guard = WorkspaceGuard(tmp_path)
    for path in (".env", ".git/config", "sub/.ENV.local", "a:stream"):
        with pytest.raises(SecurityViolation):
            guard.resolve(tmp_path, path)


async def test_missing_tool_blocks_false_pass(app_client, monkeypatch):
    from tests.test_e2e_scenarios import OrchestratorPatch, wait_run_created, wait_terminal, resp, events_of
    monkeypatch.setattr(get_settings(), "AGENT_MAX_REPLANS", 0)
    async with OrchestratorPatch([
        resp({"steps": [{"title": "列目录", "tools": ["workspace.list_dir"], "expected": "文件列表"}]}),
        resp({"action": "done"}), resp({"verdict": "pass"}),
    ]):
        task = (await app_client.post("/api/v1/tasks", json={"title": "核验工具证据"})).json()
        rid = await wait_run_created(app_client, task["id"])
        assert (await wait_terminal(rid)).status == "failed"
        assert any(e.event_type == "run.report" and "workspace.list_dir" in e.payload["summary"]
                   for e in await events_of(rid))
        view = (await app_client.get("/api/v1/context/sessions/" + rid)).json()
        assert view["compressionEvents"] == []


@pytest.mark.parametrize("backend", ["file", "chroma"])
async def test_rag_survives_process_exit(tmp_path, backend):
    """Write in an independent interpreter, read and delete in the parent."""
    import asyncio
    import sys

    writer = """
import asyncio, sys
from app.rag.store import create_vector_store
from app.rag.embedding import HashingEmbeddingProvider
from app.rag.service import RagService
rag = RagService(store=create_vector_store(sys.argv[1], sys.argv[2]),
                 provider=HashingEmbeddingProvider(), offline=True)
asyncio.run(rag.import_document("canary.txt", b"Canary release starts at five percent."))
"""
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-X", "utf8", "-c", writer, str(tmp_path), backend)
    try:
        assert await asyncio.wait_for(proc.wait(), timeout=60) == 0
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    restored = RagService(store=create_vector_store(tmp_path, backend),
                          provider=HashingEmbeddingProvider(), offline=True)
    answer = await restored.answer("Canary release")
    assert answer.citations[0].doc_id == "canary" and "five percent" in answer.answer
    assert await restored.delete_document("canary") == 1
    assert not create_vector_store(tmp_path, backend).all_chunks()


async def test_decision_budget_survives_iterations(app_client, monkeypatch):
    from tests.test_e2e_scenarios import OrchestratorPatch, wait_run_created, wait_terminal, resp, events_of
    monkeypatch.setattr(get_settings(), "AGENT_MAX_MODEL_CALLS", 1)
    async with OrchestratorPatch([resp({"steps": [{"title": "受限步骤"}]})]) as orch:
        task = (await app_client.post("/api/v1/tasks", json={"title": "预算验收"})).json()
        rid = await wait_run_created(app_client, task["id"])
        assert (await wait_terminal(rid)).status == "failed"
        assert len(orch.fake.calls) == 1
        report = next(e.payload for e in await events_of(rid) if e.event_type == "run.report")
        assert "模型决策调用上限" in report["summary"] and report["modelCalls"] == 1
