"""Use the Compose postgres service to archive a local DB or restore to a NEW database."""
import argparse
import asyncio
import os
from pathlib import Path
import re
import subprocess
import sys
from uuid import uuid4

from sqlalchemy.engine import make_url
from app.core.config import get_settings


def command(stack, command, *args, **streams):
    config = Path(__file__).resolve().parents[2 if stack else 1] / ("compose.yaml" if stack else "docker-compose.yml")
    # No host interpolation in the shell. Parameters travel as distinct positional arguments.
    return subprocess.run(["docker", "compose", "-f", str(config), "exec", "-T", "postgres",
                           "sh", "-ec", 'cmd=$1; shift; exec "$cmd" -U "$POSTGRES_USER" "$@"', "sh", command, *args],
                          check=True, **streams)


def archive(stack, database, dest):
    if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]{0,62}", database):
        raise ValueError("Invalid database")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("xb") as stream:
        if os.name != "nt":
            os.chmod(dest, 0o600)
        command(stack, "pg_dump", "--no-owner", "--no-acl", "-Fc", "-d", database, stdout=stream)
    with dest.open("rb", buffering=0) as stream:
        command(stack, "pg_restore", "--list", stdin=stream, stdout=subprocess.DEVNULL)


def restore(stack, dest):
    target = "evocode_restore_" + uuid4().hex[:12]
    with dest.open("rb", buffering=0) as stream:
        if stream.read(5) != b"PGDMP":
            raise ValueError("Expected custom-format archive")
        stream.seek(0)
        command(stack, "createdb", target)
        command(stack, "pg_restore", "--exit-on-error", "--single-transaction", "--no-owner",
                "--no-privileges", "-d", target, stdin=stream)
    return target


async def smoke():
    from scripts.acceptance import prepare
    env = await prepare()
    name = make_url(env["DATABASE_URL"]).database
    dest = Path(env["WORKSPACE_BASE"]).parent / "smoke.dump"
    for _ in range(2):
        subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], env=env, check=True)
    command(False, "psql", "-d", name, "-c", "CREATE TABLE restore_check AS SELECT 142 AS n")
    archive(False, name, dest)
    restored = restore(False, dest)
    result = command(False, "psql", "-d", restored, "-Atc",
                     "SELECT version_num,n FROM alembic_version CROSS JOIN restore_check",
                     stdout=subprocess.PIPE).stdout.decode().strip()
    print(name, restored, result, dest.stat().st_size, flush=True)
    assert result.endswith("|142")
    env["DATABASE_URL"] = make_url(env["DATABASE_URL"]).set(database=restored).render_as_string(False)
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], env=env, check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["backup", "restore", "smoke"])
    parser.add_argument("--file", type=Path, default=Path("data/evocode.dump"))
    parser.add_argument("--stack", action="store_true")
    args = parser.parse_args()
    if args.action == "smoke":
        asyncio.run(smoke())
    elif args.action == "backup":
        archive(args.stack, (os.getenv("EVOCODE_DB_NAME") or "evocode") if args.stack else make_url(get_settings().DATABASE_URL).database,
                args.file)
    else:
        print(restore(args.stack, args.file))
