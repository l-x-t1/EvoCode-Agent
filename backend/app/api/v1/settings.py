"""Settings 五域路由（B8）：models/routing/mcp/permissions/system KV 读写。

- GET：settings 表无行 → 代码内置默认值（models 域 keyMasked 掩码，绝不回显完整 key）
- PUT：任意 JSON 对象 upsert（服务端只存不解释）
- POST /settings/models/test：真实连通测试（key 缺失/网络错误 → ok:false，不抛 500）
- POST /settings/mcp/{id}/discover：MCP 引擎未实现 → 501 mcp_unavailable（诚实）
"""

from __future__ import annotations

import time

from fastapi import APIRouter, Body, Depends
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db
from app.core.config import get_settings
from app.core.enums import TaskStatus  # noqa: F401
from app.core.exceptions import BizException
from app.core.response import ErrorCode
from app.llm.client import LLMMessage, get_llm_client
from app.models.misc import Setting
from app.schemas.settings import DiscoverOut, ModelsTestOut

router = APIRouter(prefix="/settings", tags=["settings"])

DOMAINS = ("models", "routing", "mcp", "permissions", "system")

_DEFAULTS: dict[str, object] = {
    "models": {
        "keyMasked": "未配置",
        "baseUrl": "https://open.bigmodel.cn/api/paas/v4",
        "models": [
            {"id": "glm-5.3", "temperature": 0.2, "maxTokens": 4096, "enabled": True},
            {"id": "glm-5.3-flash", "temperature": 0.3, "maxTokens": 2048, "enabled": True},
        ],
    },
    "routing": [],
    "mcp": {"servers": []},
    "permissions": [],
    "system": {
        "contextWindowTokens": 32_000,
        "compressionThreshold": 24_000,
        "maxRetries": 2,
        "sandboxEnabled": False,
        "maxConcurrency": 1,
    },
}


def _mask_key(key: str) -> str:
    if not key.strip():
        return "未配置"
    tail = key[-4:] if len(key) >= 4 else key
    return f"已配置（****{tail}）"


def _masked_models_value(base: dict) -> dict:
    """models 域响应注入 keyMasked（覆盖已存值，保证不泄露真实 key）。"""
    settings = get_settings()
    value = dict(base) if isinstance(base, dict) else dict(_DEFAULTS["models"])
    value["keyMasked"] = _mask_key(str(settings.GLM_API_KEY))
    value.setdefault("baseUrl", settings.GLM_BASE_URL)
    return value


async def _read_row(session: AsyncSession, domain: str) -> Setting | None:
    return (await session.execute(
        select(Setting).where(Setting.key == domain)
    )).scalar_one_or_none()


def _domain_or_422(domain: str) -> str:
    if domain not in DOMAINS:
        raise BizException(
            ErrorCode.VALIDATION_ERROR,
            f"非法 settings 域: {domain}（允许 {', '.join(DOMAINS)}）",
            status_code=422,
        )
    return domain


@router.get("/{domain}")
async def get_settings_domain(domain: str, session: AsyncSession = Depends(get_db)) -> object:
    domain = _domain_or_422(domain)
    row = await _read_row(session, domain)
    if row is not None:
        value = row.value
    else:
        value = _DEFAULTS[domain]
    if domain == "models":
        stored = value if isinstance(value, dict) else {}
        value = _masked_models_value(stored)
    return value


@router.put("/{domain}")
async def put_settings_domain(
    domain: str, body: dict = Body(...), session: AsyncSession = Depends(get_db)
) -> object:
    domain = _domain_or_422(domain)
    if domain == "models" and isinstance(body, dict):
        body = _masked_models_value(body)   # keyMasked 以服务端为准（不泄露/不接受真实 key）
    row = await _read_row(session, domain)
    if row is None:
        row = Setting(key=domain, value=body)
        session.add(row)
    else:
        row.value = body
        row.updated_at = row.updated_at  # TimestampMixin onupdate 由 ORM 处理
    await session.flush()
    return body


@router.post("/models/test", response_model=ModelsTestOut)
async def test_models() -> ModelsTestOut:
    """真实连通测试：key 缺失/网络错误 → ok:false（HTTP 200 携带结果，不抛 500）。"""
    settings = get_settings()
    client = get_llm_client()
    if not client.configured:
        return ModelsTestOut(ok=False, model=settings.GLM_MODEL,
                             error="GLM_API_KEY 未配置")
    start = time.perf_counter()
    try:
        resp = await client.chat([LLMMessage(role="user", content="ping")], max_tokens=1)
        return ModelsTestOut(ok=True, model=resp.model,
                             latencyMs=int((time.perf_counter() - start) * 1000))
    except BizException as exc:
        return ModelsTestOut(ok=False, model=settings.GLM_MODEL, error=exc.message)


# ── MCP（P4）：stdio JSON-RPC 客户端 + 真实 discover/call ──────────────

from app.mcp.client import McpConnectionError, McpStdioClient


async def _load_servers(session: AsyncSession) -> list[dict]:
    """settings KV（domain=mcp）→ servers 配置列表。"""
    row = (await session.execute(
        select(Setting).where(Setting.key == "mcp")
    )).scalar_one_or_none()
    value = row.value if row is not None else {"servers": []}
    servers = value.get("servers", []) if isinstance(value, dict) else []
    return [s for s in servers if isinstance(s, dict)]


async def _find_server(session: AsyncSession, server_id: str) -> dict:
    servers = await _load_servers(session)
    for s in servers:
        if s.get("id") == server_id:
            return s
    raise BizException(ErrorCode.NOT_FOUND, f"MCP Server 不存在: {server_id}", status_code=404)


def _make_client(server: dict) -> McpStdioClient:
    if str(server.get("transport", "stdio")) != "stdio":
        raise BizException(ErrorCode.MCP_UNAVAILABLE,
                           "仅实现 stdio 传输；SSE 传输暂未实现（如实拒绝）", status_code=501)
    if not server.get("enabled", True):
        raise BizException(ErrorCode.INVALID_REQUEST,
                           f"MCP Server 已禁用: {server.get('id')}", status_code=422)
    command = str(server.get("commandOrUrl", "")).strip()
    if not command:
        raise BizException(ErrorCode.VALIDATION_ERROR,
                           "MCP Server 缺 commandOrUrl", status_code=422)
    args = server.get("args") if isinstance(server.get("args"), list) else []
    env = server.get("env") if isinstance(server.get("env"), dict) else None
    return McpStdioClient(command=command, args=[str(a) for a in args],
                          env={str(k): str(v) for k, v in (env or {}).items()},
                          timeout=15.0)


@router.post("/mcp/{server_id}/discover")
async def mcp_discover(server_id: str, session: AsyncSession = Depends(get_db)) -> dict:
    """真实工具发现：启动 Server → initialize → tools/list → 持久化状态与工具清单。"""
    server = await _find_server(session, server_id)
    client = _make_client(server)
    try:
        await client.initialize()
        tools = await client.list_tools()
    except McpConnectionError as exc:
        await _persist_mcp_status(session, server, status="error", error=str(exc))
        raise BizException(ErrorCode.MCP_UNAVAILABLE,
                           f"MCP Server 连接失败: {exc}", status_code=502) from exc
    finally:
        await client.close()
    tool_items = [{"name": t.name, "description": t.description, "risk": "gated"}
                  for t in tools]
    await _persist_mcp_status(session, server, status="connected", tools=tool_items)
    return {"ok": True, "error": None, "serverId": server_id,
            "tools": tool_items}


async def _persist_mcp_status(session: AsyncSession, server: dict, *, status: str,
                              tools: list | None = None, error: str | None = None) -> None:
    """把 discover 结果写回 settings KV（server.status / server.tools）。

    注意：JSONB 列必须赋「全新对象」才会触发 UPDATE——因此重建 servers
    列表（目标项 dict() 拷贝后修改），绝不原地改 row.value 内部结构。
    """
    row = (await session.execute(
        select(Setting).where(Setting.key == "mcp")
    )).scalar_one_or_none()
    value = row.value if row is not None else {"servers": []}
    if not isinstance(value, dict):
        value = {"servers": []}
    servers = value.get("servers") if isinstance(value.get("servers"), list) else []
    new_servers: list = []
    changed = False
    for s in servers:
        if isinstance(s, dict) and s.get("id") == server.get("id"):
            s = dict(s)
            s["status"] = status
            if tools is not None:
                s["tools"] = tools
            if error:
                s["error"] = error[:300]
            changed = True
        new_servers.append(s)
    if row is None:
        session.add(Setting(key="mcp", value={"servers": new_servers}))
    elif changed:
        row.value = {"servers": new_servers}
    await session.flush()

class McpCallIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    args: dict = Field(default_factory=dict)


@router.post("/mcp/{server_id}/call")
async def mcp_call(server_id: str, body: McpCallIn,
                   session: AsyncSession = Depends(get_db)) -> dict:
    """真实工具调用：initialize → tools/call → content 提取。调用失败如实报错。"""
    server = await _find_server(session, server_id)
    client = _make_client(server)
    try:
        result = await client.call_tool(body.name, body.args)
    except McpConnectionError as exc:
        raise BizException(ErrorCode.MCP_UNAVAILABLE,
                           f"MCP 工具调用失败: {exc}", status_code=502) from exc
    finally:
        await client.close()
    content = "\n".join(
        str(part.get("text", "")) for part in result.get("content", [])
        if isinstance(part, dict) and part.get("type") == "text")
    return {"ok": not result.get("isError", False), "tool": body.name,
            "content": content, "isError": bool(result.get("isError", False))}
