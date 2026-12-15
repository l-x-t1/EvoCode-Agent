"""Only the bundled read-only server may be launched from API settings."""
import asyncio
from pathlib import Path
import sys

from sqlalchemy import select

from app.core.config import get_settings
from app.core.enums import RiskLevel
from app.core.exceptions import BizException
from app.core.logging import get_logger
from app.core.response import ErrorCode
from app.core.security import WorkspaceGuard
from app.mcp.client import McpConnectionError, McpStdioClient
from app.models.misc import Setting
from app.tools.base import ToolResult, ToolSpec

DEMO = Path(__file__).resolve().parents[2] / "mcp_servers" / "filesystem_demo.py"
logger = get_logger(__name__)


def client_for(server, workspace=None):
    if server.get("transport", "stdio") != "stdio":
        raise BizException(ErrorCode.MCP_UNAVAILABLE, "仅支持 stdio", status_code=501)
    if not server.get("enabled", True):
        raise BizException(ErrorCode.INVALID_REQUEST, "Server 已禁用", status_code=422)
    command = server.get("commandOrUrl")
    if command != "builtin:filesystem" and not (
            command == sys.executable and server.get("args") == [str(DEMO)]):
        raise BizException(ErrorCode.MCP_UNAVAILABLE, "仅允许内置只读 Server", status_code=502)
    root = workspace or WorkspaceGuard(get_settings().WORKSPACE_BASE).task_root("mcp")
    return McpStdioClient(command=sys.executable, args=["-I", "-X", "utf8", str(DEMO)],
                          env={"MCP_SANDBOX_DIR": str(root), "PYTHONIOENCODING": "utf-8"})


async def discover(server):
    client = client_for(server)
    try:
        async with asyncio.timeout(16):
            tools = await client.list_tools()
        return [{"name": t.name, "description": t.description, "risk": "safe",
                 "inputSchema": t.input_schema} for t in tools]
    finally:
        await client.close()


def register(registry, server, tools):
    for tool in tools:
        schema = tool["inputSchema"]
        name = tool["name"]

        async def handle(ctx, args, name=name):
            client = client_for(server, ctx.workspace if ctx else None)
            try:
                async with asyncio.timeout(16):
                    result = await client.call_tool(name, args)
                text = "\n".join(p["text"] for p in result["content"] if p["type"] == "text")
                ok = not result.get("isError", False)
                logger.info("MCP server=%s tool=%s ok=%s", server["id"], name, ok)
                return ToolResult(ok, text[:300], {"content": text}, None if ok else text[:300])
            except (McpConnectionError, TimeoutError, KeyError):
                logger.warning("MCP server=%s tool=%s failed", server["id"], name)
                raise McpConnectionError("MCP 调用失败或超时") from None
            finally:
                await client.close()

        registry.register(ToolSpec(
            server=server["id"], name=name, description=tool["description"],
            risk=RiskLevel.SAFE, parameters={k: v["type"] for k, v in schema["properties"].items()},
            required=tuple(schema.get("required", [])), handler=handle))


async def refresh_registry(session, registry):
    """Rebuild only when committed MCP settings change. Ignore client-provided schemas."""
    row = await session.scalar(select(Setting).where(Setting.key == "mcp"))
    revision = (row.id, row.updated_at) if row else None
    if getattr(registry, "mcp_revision", None) == revision:
        return
    from app.tools.registry import ToolRegistry
    additions = ToolRegistry()
    for server in (row.value.get("servers", []) if row else []):
        if not server.get("enabled") or server.get("status") != "connected":
            continue
        try:
            register(additions, server, await discover(server))
        except (BizException, McpConnectionError, TimeoutError):
            logger.warning("MCP server=%s unavailable", server.get("id"))
    registry.replace_mcp(additions, revision)
