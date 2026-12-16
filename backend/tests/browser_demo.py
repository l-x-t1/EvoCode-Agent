"""Local acceptance server. Only --scripted enables a single deterministic test run."""
import argparse
import asyncio
from pathlib import Path
import os
import subprocess
import sys

from scripts.acceptance import prepare


def serve(scripted):
    import uvicorn
    from fastapi import HTTPException
    from fastapi.responses import FileResponse
    from fastapi.staticfiles import StaticFiles
    from app.main import app

    site = Path(__file__).resolve().parents[2] / "frontend" / "dist"
    app.mount("/assets", StaticFiles(directory=site / "assets"), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    async def spa(path: str):
        if path.startswith("api/"):
            raise HTTPException(404)
        return FileResponse(site / "index.html")

    if scripted:
        from app.agents import orchestrator
        from tests.test_e2e_helpers import FakeLLM, resp

        class FixtureAgent(orchestrator.AgentOrchestrator):
            async def _create_run(self, session, task):
                task.title = "[Mock LLM 验收] " + task.title[:90]
                run, writer = await super()._create_run(session, task)
                run.model = "scripted-test"
                return run, writer

        @app.middleware("http")
        async def install_fixture(request, call_next):
            if request.method == "POST" and request.url.path == "/api/v1/tasks":
                responses = [
                    resp({"steps": [{"title": "创建求和测试", "tools": ["workspace.write_file"],
                                     "expected": "生成 test_sum.py"},
                                    {"title": "执行测试", "tools": ["workspace.run_tests"],
                                     "expected": "pytest 通过"}]}),
                    resp({"action": "tool", "server": "workspace", "tool": "write_file",
                          "args": {"path": "test_sum.py", "content": "def test_sum():\n    assert 2 + 2 == 4\n"}}),
                    resp({"action": "done", "summary": "测试文件已生成"}),
                    resp({"action": "tool", "server": "workspace", "tool": "run_tests", "args": {}}),
                    resp({"action": "done", "summary": "已执行 pytest"}),
                    resp({"verdict": "pass", "summary": "Mock Reviewer · 求和用例通过"}),
                ]
                for response in responses:
                    response.model = "scripted-test"
                    response.prompt_tokens = response.completion_tokens = 0
                orchestrator._orchestrator = FixtureAgent(llm=FakeLLM(responses))
            return await call_next(request)
    uvicorn.run(app, host="127.0.0.1", port=8011, access_log=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--scripted", action="store_true", help="explicit Mock LLM browser fixture")
    args = parser.parse_args()
    original = os.getenv("GLM_API_KEY")
    env = asyncio.run(prepare())
    if not args.scripted:
        if original:
            env["GLM_API_KEY"] = original
        else:
            env.pop("GLM_API_KEY")
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], env=env, check=True)
    os.environ.update(env)
    if args.scripted:
        os.environ['GLM_API_KEY'] = ' '
    from app.core.config import get_settings
    get_settings.cache_clear()
    serve(args.scripted)
