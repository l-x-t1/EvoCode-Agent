"""Run against a fresh local PostgreSQL database. Never reset an existing one."""
import asyncio
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4
from urllib.parse import urlsplit

import asyncpg
from sqlalchemy.engine import make_url

from app.core.config import get_settings


async def prepare():
    settings = get_settings()
    db = make_url(settings.DATABASE_URL)
    redis = urlsplit(settings.REDIS_URL)
    for host in (db.host, redis.hostname):
        if host not in {"localhost", "127.0.0.1", "::1"}:
            raise RuntimeError("Only local services are allowed")
    name = "evocode_check_" + uuid4().hex[:12]
    connection = await asyncpg.connect(db.set(drivername="postgresql").render_as_string(False))
    try:
        await connection.execute("CREATE DATABASE " + name)
    finally:
        await connection.close()
    directory = Path("data") / name
    directory = directory.resolve()
    directory.mkdir(parents=True)
    print("Acceptance database", name, flush=True)
    return dict(os.environ, DATABASE_URL=db.set(database=name).render_as_string(False),
                REDIS_URL=redis._replace(path="/15").geturl(), GLM_API_KEY="", LLM_PROVIDER="glm", OCR_PROVIDER="glm", EMBEDDING_PROVIDER="auto",
                WORKSPACE_BASE=str(directory / "workspace"), RAG_DATA_DIR=str(directory / "rag"),
                CHROMA_PERSIST_DIR=str(directory / "chroma"), TEMP=str(directory), TMP=str(directory), PYTHONUTF8="1")


if __name__ == "__main__":
    env = asyncio.run(prepare())
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], env=env, check=True)
    raise SystemExit(subprocess.call([sys.executable, "-m", "pytest", *sys.argv[1:]], env=env))
