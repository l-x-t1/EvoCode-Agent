"""MCP stdio 客户端（P4）：newline-delimited JSON-RPC 2.0 over 子进程 stdio。

协议（MCP 2024-11-05 stdio transport）：
- 每行一条 JSON-RPC 消息；请求带 id，通知无 id；
- initialize → 收到 result 后回 notifications/initialized → tools/list / tools/call；
- 服务器崩溃 / 超时 / 协议错误 → McpConnectionError（API 层转 mcp_unavailable）。

真实子进程执行；不 Mock。演示 Server 见 backend/mcp_servers/filesystem_demo.py。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field

from app.core.logging import get_logger

logger = get_logger(__name__)

MCP_PROTOCOL_VERSION = "2024-11-05"


class McpConnectionError(Exception):
    """MCP 连接/协议/调用失败（统一出口，API 层转业务错误）。"""


@dataclass
class McpTool:
    name: str
    description: str = ""
    input_schema: dict = field(default_factory=dict)


class McpStdioClient:
    """一个客户端实例对应一次完整的 server 会话（spawn → initialize → 操作 → close）。"""

    def __init__(self, *, command: str, args: list[str] | None = None,
                 env: dict[str, str] | None = None, timeout: float = 15.0) -> None:
        self._command = command
        self._args = list(args or [])
        self._env = env
        self._timeout = timeout
        self._proc: asyncio.subprocess.Process | None = None
        self._next_id = 0
        self._initialized = False

    # ---------------------------------------------------------------- 进程与帧
    async def _ensure_proc(self) -> asyncio.subprocess.Process:
        if self._proc is not None:
            if self._proc.returncode is not None:
                raise McpConnectionError("MCP Server 已退出")
            return self._proc
        import shutil
        if not shutil.which(self._command):
            raise McpConnectionError("MCP Server 无法启动，找不到可执行文件")
        try:
            self._proc = await asyncio.create_subprocess_exec(
                self._command, *self._args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env=self._env, limit=512 * 1024,
            )
        except (OSError, ValueError) as exc:
            raise McpConnectionError(f"MCP Server 无法启动: {self._command}（{exc}）") from exc
        return self._proc

    async def _send(self, message: dict) -> None:
        proc = await self._ensure_proc()
        assert proc.stdin is not None
        line = json.dumps(message, ensure_ascii=False) + "\n"
        try:
            proc.stdin.write(line.encode("utf-8"))
            await proc.stdin.drain()
        except (ConnectionError, RuntimeError) as exc:
            raise McpConnectionError(f"MCP Server 管道写入失败: {exc}") from exc

    async def _recv(self) -> dict:
        proc = self._proc
        if proc is None or proc.stdout is None:
            raise McpConnectionError("MCP Server 未启动")
        try:
            raw = await asyncio.wait_for(proc.stdout.readline(), timeout=self._timeout)
        except ValueError as exc:
            raise McpConnectionError("消息过长") from exc
        except asyncio.TimeoutError as exc:
            raise McpConnectionError(f"MCP Server 响应超时（>{self._timeout}s）") from exc
        if not raw:
            code = proc.returncode
            raise McpConnectionError(f"MCP Server 已退出（returncode={code}）")
        try:
            msg = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise McpConnectionError(f"MCP Server 返回非法 JSON: {exc}") from exc
        if not isinstance(msg, dict):
            raise McpConnectionError("MCP Server 返回非对象消息")
        return msg

    async def _request(self, method: str, params: dict | None = None) -> dict:
        self._next_id += 1
        req = {"jsonrpc": "2.0", "id": self._next_id, "method": method}
        if params is not None:
            req["params"] = params
        await self._send(req)
        while True:
            msg = await self._recv()
            if msg.get("id") == self._next_id:
                if "error" in msg:
                    err = msg["error"]
                    raise McpConnectionError(
                        f"MCP 请求 {method} 失败: {err.get('code')} {err.get('message')}")
                result = msg.get("result")
                return result if isinstance(result, dict) else {}

    # ---------------------------------------------------------------- 协议方法
    async def initialize(self) -> dict:
        result = await self._request("initialize", {
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "evocode-agent", "version": "0.1.0"},
        })
        # initialized 通知：无 id，不期待响应
        await self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self._initialized = True
        return result

    async def list_tools(self) -> list[McpTool]:
        if not self._initialized:
            await self.initialize()
        result = await self._request("tools/list")
        tools = []
        for t in result.get("tools", []) or []:
            if isinstance(t, dict) and t.get("name"):
                tools.append(McpTool(
                    name=str(t["name"]),
                    description=str(t.get("description", "")),
                    input_schema=t.get("inputSchema") if isinstance(t.get("inputSchema"), dict) else {},
                ))
        return tools

    async def call_tool(self, name: str, arguments: dict | None = None) -> dict:
        """tools/call。返回原始 result（content / isError / structuredContent）。"""
        if not self._initialized:
            await self.initialize()
        return await self._request("tools/call", {"name": name, "arguments": arguments or {}})

    async def close(self) -> None:
        proc = self._proc
        self._proc = None
        self._initialized = False
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except Exception:  # noqa: BLE001 - 清理阶段不因管道异常失败
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=3.0)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
        finally:
            # 显式释放管道 transport，避免 GC 阶段 unclosed transport 告警
            try:
                proc._transport.close()  # noqa: SLF001 - asyncio 无公开等价 API
            except Exception:  # noqa: BLE001
                pass
