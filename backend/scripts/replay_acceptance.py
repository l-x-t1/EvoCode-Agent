"""Read back a completed browser_demo run in a fresh ASGI process."""
import argparse
import asyncio
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

from asgi_lifespan import LifespanManager
import httpx
from sqlalchemy.engine import make_url

from app.core.config import get_settings


async def verify(database, run_id):
    settings = get_settings()
    db = make_url(settings.DATABASE_URL)
    redis = urlsplit(settings.REDIS_URL)
    if not re.fullmatch("evocode_check_[0-9a-f]{12}", database) or not re.fullmatch("run_[A-Z0-9]+", run_id):
        raise ValueError("Expected a browser_demo database and run id")
    if any(host not in {"localhost", "127.0.0.1", "::1"} for host in (db.host, redis.hostname)):
        raise ValueError("Only local services are allowed")
    root = Path("data", database).resolve(strict=True)
    os.environ.update(DATABASE_URL=db.set(database=database).render_as_string(False),
                      REDIS_URL=redis._replace(path="/15").geturl(), GLM_API_KEY="",
                      WORKSPACE_BASE=str(root / "workspace"), RAG_DATA_DIR=str(root / "rag"))
    get_settings.cache_clear()
    from app.main import app

    async with LifespanManager(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local/api/v1/"
    ) as client:
        async def read(path):
            return (await client.get(path)).raise_for_status().json()

        path = "runs/" + run_id
        run = await read(path)
        task = await read("tasks/" + run["taskId"])
        assert task["latestRunId"] == run_id and task["status"] == run["status"] == "completed"
        events = (await read(path + "/events"))["items"]
        assert events[-1]["eventType"] == "run.completed"
        assert [event["seq"] for event in events] == list(range(1, len(events) + 1))
        tests = (await read(path + "/tests"))["items"]
        assert tests[-1]["passed"] == 1 and tests[-1]["failed"] == 0
        diff = (await read(path + "/diffs"))["items"][0]["files"][0]
        assert diff["change"] == "added" and "+def test_sum():" in diff["patch"]
        assert "assert 2 + 2 == 4" in (root / "workspace" / task["id"] / "test_sum.py").read_text()
        snapshots = (await read("context/sessions/" + run_id + "/snapshots"))["items"]
        assert sum(s["current"] for s in snapshots) == 1
        response = await client.get(path + "/events", headers={
            "Accept": "text/event-stream", "Last-Event-ID": "5"})
        response.raise_for_status()
        ids = [int(line[3:].strip()) for line in response.text.splitlines() if line.startswith("id:")]
        assert ids == list(range(6, len(events) + 1))
        print(f"completed, events={len(events)}, SSE={ids[0]}..{ids[-1]}, "
              f"tests=1/1, diff=added, snapshots={len(snapshots)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database")
    parser.add_argument("run_id")
    args = parser.parse_args()
    asyncio.run(verify(args.database, args.run_id))
