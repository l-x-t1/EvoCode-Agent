"""Live GLM or local acceptance. Run from backend with python -m scripts.real_llm check|feature|repair."""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys

from app.core.config import get_settings
from app.core.exceptions import BizException
from app.core.logging import redact
from app.llm.client import LLMMessage, extract_json_block, get_llm_client

REQUESTS = {
    "feature": (
        "先读取 spec.md 和 ranges.py，按规格实现 ranges.span，并在 test_span.py 新增正常、空列表和负数三个独立测试函数。"
        "保留现有验收文件，使用 workspace.run_tests 不带过滤参数运行全部测试，依据输出复核。"
    ),
    "repair": (
        "读取 pricing.py 和 test_pricing.py。先不改动任何文件，运行全部 pytest 复现错误并交给 Reviewer 判定。"
        "失败后由 Replanner 制定修复计划，仅修改 pricing.py，使总价为每件商品单价乘数量。"
        "不得更改测试，重新运行未过滤的全部 pytest，报告失败原因与修复结果。"
    ),
}
# Only fixtures and independent acceptance criteria. Never seed the solution.
SEEDS = {
    "feature": {
        "spec.md": "span(values) 返回整数列表中最大值与最小值的差。空列表返回 0，不得修改输入。\n",
        "ranges.py": "def span(values):\n    raise NotImplementedError\n",
        "test_contract.py": (
            "from ranges import span\n\n"
            "def test_contract():\n"
            "    values = [4, -2, 8, 4]\n"
            "    assert span(values) == 10\n"
            "    assert values == [4, -2, 8, 4]\n"
            "    assert span([]) == span([5]) == 0\n"
        ),
    },
    "repair": {
        "pricing.py": "def total(price, quantity):\n    return price + quantity\n",
        "test_pricing.py": (
            "from pricing import total\n\n"
            "def test_multiple():\n    assert total(7, 3) == 21\n\n"
            "def test_empty():\n    assert total(15, 0) == 0\n"
        ),
    },
}


async def probe():
    client = get_llm_client()
    result = {"provider": client.provider, "configured": client.configured, "model": get_settings().active_model,
              "time": datetime.now(timezone.utc).isoformat(), "attempts": 0}
    if not client.configured:
        return dict(result, status="BLOCKED", reason="GLM_API_KEY 未配置")
    if client.provider not in {"glm", "local"}:
        return dict(result, status="MOCK", reason="测试传输不可用于真实验收")
    try:
        response = await client.chat([LLMMessage("user", '只返回 JSON 对象 {"status":"ok"}。')],
                                     max_tokens=256)
    except BizException as exc:
        return dict(result, status="FAIL", reason=exc.message, **(exc.details or {}))
    result.update(attempts=response.attempts, httpStatus=response.http_status, latencyMs=response.latency_ms,
                  requestId=response.request_id, model=response.model,
                  usageReported=response.usage_reported,
                  tokens=response.prompt_tokens + response.completion_tokens if response.usage_reported else None)
    try:
        parsed = extract_json_block(response.content)
    except ValueError:
        parsed = {}
    if parsed.get("status") != "ok":
        return dict(result, status="FAIL", reason="已收到响应，但未通过 JSON 探针")
    return dict(result, status="PASS", parsed=True)


def verify(case, events, root):
    """Fail closed on incomplete, filtered, injected, or out-of-order evidence."""
    try:
        return _verify(case, events, root)
    except (KeyError, ValueError, TypeError, AttributeError, IndexError, OSError):
        return "FAIL"


def _verify(case, events, root):
    from app.tools.workspace_tools import _PYTEST_BASE_ARGV
    if [e["seq"] for e in events] != list(range(1, len(events) + 1)):
        return "FAIL"

    def of(kind):
        return [(e["seq"], e["payload"]) for e in events if e["eventType"] == kind]

    models = of("model.completed")
    if not models or of("model.failed"):
        return "FAIL"
    if any(m.get("provider") != get_settings().LLM_PROVIDER for _, m in models):
        return "MOCK"
    if any(m.get("httpStatus") != 200 or not m.get("parsed") for _, m in models):
        return "FAIL"
    roles = {m["agent"] for _, m in models}
    reviews, tests, reports = of("review.completed"), of("test.finished"), of("run.report")
    if not ({"planner", "executor", "reviewer"} <= roles and of("plan.updated") and tests
            and reviews and reports and of("run.completed") and reports[-1][1]["status"] == "completed"):
        return "FAIL"
    if reviews[-1][1]["modelVerdict"] != "pass" or reviews[-1][1]["verdict"] != "pass":
        return "FAIL"
    approved = {p["toolCallId"] for _, p in of("approval.resolved") if p["status"] == "approved"}
    started = {p["toolCallId"]: p for _, p in of("tool.call.started")}
    requested = {p["toolCallId"]: (seq, p) for seq, p in of("approval.requested")}
    resolved = {p["toolCallId"]: p for _, p in of("approval.resolved")}
    completed = {p["toolCallId"]: p for _, p in of("tool.call.completed")}
    failed = {p["toolCallId"]: p for _, p in of("tool.call.failed")}

    def authorized(call_id, tool, seq):
        req_seq, req = requested[call_id]
        return (call_id in approved and req_seq < seq and req["tool"] == started[call_id]["tool"] == tool
                and resolved[call_id]["status"] == "approved"
                and resolved[call_id]["approvalId"] == req["approvalId"])

    for seq, t in tests:
        cid = t["toolCallId"]
        args = started.get(cid, {}).get("args")
        result = t["result"]
        ok = result["exitCode"] == 0
        receipt = (completed if ok else failed)[cid]
        if (not authorized(cid, "workspace.run_tests", seq)
                or receipt["tool"] != "workspace.run_tests" or receipt["toolCall"]["args"] != args
                or receipt["toolCall"]["status"] != ("succeeded" if ok else "failed")
                or result["command"] != ["python", *_PYTEST_BASE_ARGV[1:]]):
            return "FAIL"
        if (t["toolCallId"] not in approved or args is None or args.get("paths")
                or args.get("k") is not None or not t["result"].get("command")):
            return "FAIL"
    last, result = tests[-1][0], tests[-1][1]["result"]
    if (result.get("exitCode") != 0 or result.get("timedOut") or result["failed"] or result["skipped"]
            or result["passed"] < (4 if case == "feature" else 2) or last >= reviews[-1][0]):
        return "FAIL"
    target = "ranges.py" if case == "feature" else "pricing.py"
    allowed = {target, "test_span.py"} if case == "feature" else {target}
    diffs = of("code.diff.created")
    changed = {}
    writes = {}
    for seq, p in of("tool.call.completed"):
        cid = p["toolCallId"]
        call = p["toolCall"]
        if (call["status"] != "succeeded" or call["id"] != cid
                or started[cid]["args"] != call["args"] or started[cid]["tool"] != p["tool"]):
            return "FAIL"
        if p["tool"] == "workspace.write_file":
            path = call["args"]["path"]
            if path not in allowed or seq >= last or not authorized(cid, p["tool"], seq):
                return "FAIL"
            writes[path] = call["args"]["content"]
        elif p["tool"] == "workspace.delete_file":
            return "FAIL"
    if set(writes) != allowed or any(
            (root / name).is_symlink() or (root / name).read_bytes() != source.encode("utf8")
            for name, source in writes.items()):
        return "FAIL"
    for seq, p in diffs:
        cid = p["toolCallId"]
        if not authorized(cid, "workspace.write_file", seq) or cid not in completed:
            return "FAIL"
        for file in p["diff"]["files"]:
            path = file["path"]
            if (path not in allowed or started[cid]["args"]["path"] != path
                    or file["change"] == "deleted" or not file["patch"] or file.get("truncated")
                    or p["toolCallId"] not in approved or seq >= last):
                return "FAIL"
            changed.setdefault(path, seq)
    if set(changed) != allowed:
        return "FAIL"
    for name, source in SEEDS[case].items():
        if name != target and (root / name).read_text(encoding="utf8") != source:
            return "FAIL"
    reads = {p["toolCall"]["args"].get("path") for seq, p in of("tool.call.completed")
             if seq < changed[target] and p.get("tool") == "workspace.read_file"}
    for seq, p in of("tool.call.completed"):
        if seq < changed[target] and p.get("tool") == "workspace.read_file":
            reads.update(p["toolCall"]["args"].get("also", []))
    required_reads = {target, "spec.md" if case == "feature" else "test_pricing.py"}
    if not required_reads.issubset(reads):
        return "FAIL"
    if case == "repair":
        first, failure = tests[0][0], tests[0][1]["result"]
        replans = [seq for seq, m in models if m["agent"] == "replanner"]
        if not (failure.get("exitCode") == 1 and failure["failed"] > 0 and replans
                and reviews[0][1]["modelVerdict"] == "fail"
                and first < reviews[0][0] < replans[0] < changed[target] < last):
            return "FAIL"
    return "PASS"


def mount_ui(app):
    from fastapi import HTTPException
    from fastapi.responses import FileResponse
    from fastapi.staticfiles import StaticFiles
    site = Path(__file__).resolve().parents[2] / "frontend" / "dist"
    if not (site / "index.html").exists():
        raise RuntimeError("请先在 frontend 运行 npm run build")
    app.mount("/assets", StaticFiles(directory=site / "assets"), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    async def spa(path: str):
        if path.startswith("api/"):
            raise HTTPException(404)
        return FileResponse(site / "index.html")


async def submit(case, browser, base, retry):
    """Use the regular create endpoint. In browser mode wait for an actual UI submission."""
    from app.agents.orchestrator import get_orchestrator
    from app.core.security import WorkspaceGuard
    from app.db.session import get_session_factory
    from app.models.task import AgentTask
    from sqlalchemy import select
    import httpx
    orch = get_orchestrator()
    if getattr(orch.llm, "provider", None) != get_settings().LLM_PROVIDER or not orch.llm.configured:
        raise RuntimeError("必须使用已配置的真实模型客户端")
    if retry:
        record = json.loads((Path("data") / retry / "evidence.json").read_text(encoding="utf8"))
        task_id = record["taskId"]
        if record["case"] != case or record["verification"] != "FAIL" or record["request"] != REQUESTS[case]:
            raise ValueError("Only a failed attempt of the same case can be retried")
    elif browser:
        print(base + "/workspace", REQUESTS[case], json.dumps(SEEDS[case], ensure_ascii=False),
              sep="\n", flush=True)
        while True:
            async with get_session_factory()() as session:
                task_id = await session.scalar(select(AgentTask.id).where(
                    AgentTask.description == REQUESTS[case]).order_by(AgentTask.created_at.desc()).limit(1))
                if task_id:
                    break
            await asyncio.sleep(0.5)
    else:
        async with httpx.AsyncClient(base_url=base, trust_env=False) as client:
            response = await client.post("/api/v1/tasks", json={
                "title": orch.llm.provider + " 验收 · " + case, "description": REQUESTS[case],
                "model": "auto", "files": [{"path": k, "content": v} for k,v in SEEDS[case].items()]})
            response.raise_for_status()
            task_id = response.json()["id"]
    root = WorkspaceGuard(get_settings().WORKSPACE_BASE).task_root(task_id)
    if (set(f.name for f in root.iterdir()) != set(SEEDS[case])
            or any((root / k).read_text(encoding="utf-8") != v for k,v in SEEDS[case].items())):
        raise RuntimeError("初始文件与验收输入不一致")
    if retry:
        old = root.parent.parent / "evidence.json"
        old.rename(old.with_name(record["runId"] + ".json"))
        async with httpx.AsyncClient(base_url=base, trust_env=False) as client:
            response = await client.post("/api/v1/tasks/" + task_id + "/messages",
                                         json={"content": REQUESTS[case]})
            response.raise_for_status()
    return task_id, root


async def monitor(case, check, server, browser, base, retry):
    from app.db.session import get_session_factory
    from app.models.task import AgentTask
    from app.services.runs import RunsService

    task_id, root = await submit(case, browser, base, retry)
    dest = root.parent.parent / "evidence.json"
    print("人工审核 " + (base if browser else "http://localhost:5173") + "/workspace/" + task_id, flush=True)
    print("证据文件", dest, flush=True)
    seen = 0
    while not server.should_exit:
        async with get_session_factory()() as session:
            task = await session.get(AgentTask, task_id)
            rid = task.latest_run_id
            if rid:
                data = await RunsService(session).list_events(rid, after_seq=0)
                events = data.model_dump(mode="json", by_alias=True)["items"]
                status = str(task.status)
                for e in events[seen:]:
                    p = e["payload"]
                    if e["eventType"] in {"model.completed", "tool.call.started", "approval.requested",
                                         "model.failed", "review.completed", "test.finished", "run.report"}:
                        print(e["seq"], e["eventType"], p.get("agent") or p.get("tool") or p.get("verdict")
                              or p.get("status") or "", p.get("approvalId", ""), flush=True)
                seen = len(events)
                artifact = {"case": case, "entry": "workspace" if browser else "api", "request": REQUESTS[case], "taskId": task_id, "runId": rid,
                            "initialFiles": SEEDS[case], "probe": check, "taskStatus": status, "events": events}
                if status in ("completed", "failed", "cancelled"):
                    artifact["verification"] = verify(case, events, root) if status == "completed" else "FAIL"
                    artifact["finalFiles"] = {k:(root/k).read_text(encoding="utf8") for k in
                        [*SEEDS[case], "test_span.py"] if (root/k).is_file() and not (root/k).is_symlink()}
                    from app.api.v1.eval import metrics
                    artifact["metrics"] = await metrics("7d", session)
                tmp = dest.with_suffix(".tmp")
                tmp.write_text(json.dumps(redact(artifact), ensure_ascii=False, indent=2, default=str), encoding="utf8")
                tmp.replace(dest)
                if "verification" in artifact:
                    print("验收结果", artifact["verification"], flush=True)
                    if browser:
                        await asyncio.sleep(90)
                    return 0 if artifact["verification"] == "PASS" else 1
        await asyncio.sleep(1)
    return 1


async def demo(case, check, browser=False, retry=None):
    from scripts.acceptance import prepare
    import uvicorn

    if retry:
        from sqlalchemy.engine import make_url
        from urllib.parse import urlsplit
        import re
        cfg = get_settings()
        db, redis = make_url(cfg.DATABASE_URL), urlsplit(cfg.REDIS_URL)
        if (not re.fullmatch("evocode_check_[0-9a-f]{12}", retry) or browser
                or any(h not in {"localhost", "127.0.0.1", "::1"} for h in (db.host, redis.hostname))):
            raise ValueError("Expected an isolated local acceptance database")
        root = (Path("data") / retry).resolve(strict=True)
        if root.parent != Path("data").resolve() or not (root / "evidence.json").is_file():
            raise ValueError("Missing evidence directory")
        env = dict(os.environ, DATABASE_URL=db.set(database=retry).render_as_string(False),
                   REDIS_URL=redis._replace(path="/15").geturl(), WORKSPACE_BASE=str(root/"workspace"),
                   RAG_DATA_DIR=str(root/"rag"), CHROMA_PERSIST_DIR=str(root/"chroma"))
    else:
        env = await prepare()
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], env=env, check=True)
    # Reuse isolation settings only. Never replace a credential with the test runner's empty setting.
    for name in ("DATABASE_URL", "REDIS_URL", "WORKSPACE_BASE", "RAG_DATA_DIR", "CHROMA_PERSIST_DIR"):
        os.environ[name] = env[name]
    # Limit the advertised test scope to the user's authorized entire suite.
    os.environ["AGENT_FULL_TESTS_ONLY"] = "true"
    scope = ["ranges.py", "test_span.py"] if case == "feature" else ["pricing.py"]
    inherited = get_settings().AGENT_WRITE_PATHS
    if inherited is not None and not set(scope).issubset(inherited):
        raise ValueError("验收所需写入超出已配置权限")
    os.environ["AGENT_WRITE_PATHS"] = json.dumps(scope)
    get_settings.cache_clear()
    from app.main import app
    if browser:
        mount_ui(app)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=8000, access_log=False))
    serving = asyncio.create_task(server.serve())
    try:
        while not server.started:
            if serving.done():
                await serving
                return 1
            await asyncio.sleep(0.1)
        async with asyncio.timeout(1800):
            return await monitor(case, check, server, browser, "http://127.0.0.1:8000", retry)
    except TimeoutError:
        print("FAIL 验收超时，保留已记录事件和独立工作区")
        return 1
    finally:
        server.should_exit = True
        await serving


async def main(case, browser=False, retry=None):
    check = await probe()
    print(json.dumps(redact({"case": case, "probe": check}), ensure_ascii=False), flush=True)
    if check["status"] != "PASS":
        return 2 if check["status"] == "BLOCKED" else 1
    if case == "check":
        return 0
    return await demo(case, check, browser, retry)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=["check", *REQUESTS])
    parser.add_argument("--browser", action="store_true", help="serve built UI and wait for matching form submission")
    parser.add_argument("--local", action="store_true", help="use the loopback local provider")
    parser.add_argument("--docker", action="store_true", help="only run approved pytest in the Docker runner")
    parser.add_argument("--retry", help="reuse a failed isolated check with unchanged inputs")
    args = parser.parse_args()
    if args.local:
        os.environ["LLM_PROVIDER"] = "local"
        os.environ["OCR_PROVIDER"] = "local_vl"
    if args.docker:
        os.environ["PYTEST_RUNNER"] = "docker"
    os.environ.setdefault("LOG_LEVEL", "WARNING")
    raise SystemExit(asyncio.run(main(args.case, args.browser, args.retry)))
