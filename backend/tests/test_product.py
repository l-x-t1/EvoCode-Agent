"""Product acceptance. Transport doubles here are protocol tests only."""
import json
from io import BytesIO
from uuid import uuid4

import httpx
import openpyxl
import pymupdf
import pytest
from pydantic import ValidationError

from app.api.v1.tasks import TaskCreateIn
from app.core.config import get_settings
from app.core.exceptions import BizException
from app.core.security import WorkspaceGuard, SecurityViolation
from app.llm.client import LocalClient, LLMMessage
from app.llm.routing import route
from app.rag.parsers import parse_document
from app.rag.service import RagService
from app.rag.store import FileVectorStore
from app.tools.base import ToolContext
from app.tools.workspace_tools import _read_file
from scripts.real_llm import verify


@pytest.mark.parametrize("name", ["..\\evil.py", "/other.py", "x:stream.py", ".env", ".git/conf.py",
                                   "NUL.py", "a/../b.py", "a.bin", "c//b.py"])
def test_project_boundaries(name):
    with pytest.raises(ValidationError):
        TaskCreateIn(title="x", files=[dict(path=name, content="abc")])


async def test_project_copy_and_parallel_reads(app_client):
    client = app_client
    key = uuid4().hex
    body = dict(title="项目验收", files=[{"path":"src/calc.py", "content":"def f(): pass"},
                                       {"path":"README.md", "content":"spec"}])
    response = await client.post("/api/v1/tasks", json=body, headers={"Idempotency-Key":key})
    assert response.status_code == 201, response.text
    task = response.json()["id"]
    root = WorkspaceGuard(get_settings().WORKSPACE_BASE).task_root(task)
    ctx = ToolContext("test", task, root, 5, 2048)
    result = await _read_file(ctx, {"path":"src/calc.py", "also":["README.md"]})
    assert result.ok and [r["content"] for r in result.output["files"]] == ["def f(): pass", "spec"]
    with pytest.raises(SecurityViolation):
        await _read_file(ctx, {"path":"README.md", "also":["../bad"]})
    body["files"][1]["content"] = "replacement"
    again = await client.post("/api/v1/tasks", json=body, headers={"Idempotency-Key":key})
    assert again.json()["id"] == task and (root/"README.md").read_text() == "spec"


async def test_skill_registration_memory_and_metrics(app_client):
    api = "/api/v1/"
    r = await app_client.post(api+"skills/candidates", json={
        "name":"表格回归", "category":"testing", "scenario":"检查表格",
        "instructions":"- 读取表格\n- 检查格式\n- 记录错误和结果", "caution":"不要覆盖原文件"})
    assert r.status_code == 201, r.text
    c = r.json()
    assert c["status"] == "pending" and c["evaluation"]["after"] >= .5
    reviewed = await app_client.post(api+f"skills/candidates/{c['id']}/review", json={"decision":"approved"})
    assert reviewed.status_code == 200, reviewed.text
    skill = await app_client.get(api+"skills/"+reviewed.json()["skillId"])
    assert skill.json()["category"] == "testing"
    item = await app_client.post(api+"memory/items", json={"content":"使用 UTF-8"})
    assert item.status_code == 201
    assert item.json() in (await app_client.get(api+"memory/items")).json()["items"]
    assert (await app_client.delete(api+"memory/items/"+item.json()["id"])).json()["removed"]
    metrics = (await app_client.get(api+"eval/metrics")).json()
    assert {"meanLatencyMs", "cost", "completionRate", "recoveryRate"} <= metrics.keys()


async def test_complex_documents_and_update(tmp_path, app_client, monkeypatch):
    from app.api.v1 import memory
    rag = RagService(store=FileVectorStore(tmp_path), offline=True)
    monkeypatch.setattr(memory, "get_rag_service", lambda: rag)
    with pymupdf.open() as doc:
        page = doc.new_page(width=600, height=500)
        for x, y, label in [(325,50,"right1"), (30,50,"left1"), (325,95,"right2"), (30,95,"left2")]:
            page.insert_text((x, y), label)
        pdf = doc.tobytes()
    parsed = parse_document("layout.pdf", pdf)
    assert parsed.blocks[0].text.splitlines() == ["left1","left2","right1","right2"]
    await rag.import_document("layout.pdf", pdf)
    assert "right2" in (await rag.search("right2"))[0].text
    wb = openpyxl.Workbook()
    wb.active.title = "North"
    wb.active.append(["Tickets", 145])
    wb.create_sheet("South").append(["Mango", 302])
    stream = BytesIO()
    wb.save(stream)
    path = "/api/v1/memory/documents?filename=counts.xlsx"
    assert (await app_client.post(path, content=stream.getvalue())).status_code == 201
    assert (await app_client.post(path, content=stream.getvalue())).status_code == 409
    hit = (await rag.search("Mango"))[0]
    assert "Mango" in hit.text and "302" in hit.text and hit.doc_id == "counts"
    assert (await app_client.put(path.replace("xlsx", "txt"), content=b"updated data")).status_code == 200
    assert not any("Mango" in c.text for c in rag.store.all_chunks())
    assert (await app_client.post("/api/v1/memory/reindex")).json()["reindexed"] >= 2


def test_routing():
    rule = {"condition":{"metric":"file_count","op":">","value":3},"enabled":True,"target":"glm-5.3-flash"}
    assert route({"rules":[rule]}, "fix", 4) == rule["target"]
    assert route({"rules":[rule]}, "fix", 1) == "auto"
    assert route({"rules":[dict(rule, enabled=False)]}, "fix", 5) == "auto"


async def test_local_transport_contract_mock(monkeypatch, tmp_path):
    settings = get_settings()
    def handle(request):
        assert "Authorization" not in request.headers
        assert json.loads(request.content)["model"] == settings.LOCAL_MODEL
        return httpx.Response(200, json={"choices":[{"message":{"content":"ok"}}]})
    c = LocalClient(transport=httpx.MockTransport(handle))
    assert c.provider == "injected"
    assert (await c.chat([LLMMessage("user","hello")])).content == "ok"
    assert verify("feature", [{"seq":1,"eventType":"model.completed","payload":{"provider":"injected"}}],
                  tmp_path) == "MOCK"
    monkeypatch.setattr(settings, "LOCAL_BASE_URL", "http://example.org")
    with pytest.raises(BizException):
        await LocalClient(transport=httpx.MockTransport(handle)).chat([])
