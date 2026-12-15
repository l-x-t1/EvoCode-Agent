"""MCP stdio 客户端 + 内置演示 Server 真实连接测试（P4）。

全部为真实子进程会话（spawn backend/mcp_servers/filesystem_demo.py），
不 Mock：initialize / tools/list / tools/call / 超时 / 未知命令 / 协议错误。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from app.mcp.client import McpConnectionError, McpStdioClient

DEMO_SERVER = Path(__file__).resolve().parents[1] / "mcp_servers" / "filesystem_demo.py"


def _client(tmp_path: Path, timeout: float = 10.0) -> McpStdioClient:
    return McpStdioClient(
        command=sys.executable,
        args=[str(DEMO_SERVER)],
        env={"MCP_SANDBOX_DIR": str(tmp_path), "PYTHONIOENCODING": "utf-8"},
        timeout=timeout,
    )


async def test_initialize_and_list_tools_real(tmp_path):
    client = _client(tmp_path)
    try:
        info = await client.initialize()
        assert info.get("serverInfo", {}).get("name") == "evocode-filesystem-demo"
        tools = await client.list_tools()
        assert {t.name for t in tools} == {"list_files", "read_text", "echo"}
        assert all(isinstance(t.input_schema, dict) for t in tools)
    finally:
        await client.close()


async def test_call_echo_roundtrip_real(tmp_path):
    client = _client(tmp_path)
    try:
        result = await client.call_tool("echo", {"text": "连通性验证 ok"})
        assert result.get("isError") is False
        assert result["content"][0]["text"] == "连通性验证 ok"
    finally:
        await client.close()


async def test_call_list_files_and_read_text(tmp_path):
    (tmp_path / "hello.txt").write_text("沙箱内容-你好", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    client = _client(tmp_path)
    try:
        ls = await client.call_tool("list_files", {})
        texts = "".join(p.get("text", "") for p in ls.get("content", []))
        assert "hello.txt" in texts and "sub/" in texts
        rd = await client.call_tool("read_text", {"path": "hello.txt"})
        assert rd["content"][0]["text"] == "沙箱内容-你好"
    finally:
        await client.close()


async def test_tool_is_error_surfaced_not_raised(tmp_path):
    """工具级错误（isError=true）如实透传，不伪装成功。"""
    client = _client(tmp_path)
    try:
        result = await client.call_tool("read_text", {"path": "no-such-file.txt"})
        assert result.get("isError") is True
        assert "不存在" in "".join(p.get("text", "") for p in result.get("content", []))
    finally:
        await client.close()


async def test_sandbox_escape_rejected(tmp_path):
    """路径越界（绝对路径 / ..）必须被拒绝。"""
    client = _client(tmp_path)
    try:
        for bad in ({"path": str(tmp_path / "x.txt")}, {"path": "../outside.txt"}):
            result = await client.call_tool("read_text", bad)
            assert result.get("isError") is True
    finally:
        await client.close()


async def test_unknown_command_raises_connection_error(tmp_path):
    client = McpStdioClient(command="definitely-not-a-real-command-xyz",
                            env={"MCP_SANDBOX_DIR": str(tmp_path)}, timeout=10.0)
    with pytest.raises(McpConnectionError, match="无法启动"):
        await client.initialize()


async def test_timeout_raises(tmp_path):
    """Server 不回应 → 超时报 McpConnectionError（不挂死）。"""
    import asyncio
    import json as _json

    server = tmp_path / "silent_server.py"
    server.write_text(
        "import sys, json\n"
        "while True:\n"
        "    line = sys.stdin.readline()\n"
        "    if not line:\n"
        "        break\n"
        "    msg = json.loads(line)\n"
        "    if msg.get('method') == 'initialize':\n"
        "        pass  # 故意不应答\n",
        encoding="utf-8",
    )
    client = McpStdioClient(command=sys.executable, args=[str(server)],
                            env={"PYTHONIOENCODING": "utf-8"}, timeout=1.0)
    try:
        with pytest.raises(McpConnectionError, match="超时"):
            await client.initialize()
    finally:
        await client.close()


async def test_server_crash_surfaced(tmp_path):
    """Server 进程中途退出 → 明确报错（不挂死）。"""
    server = tmp_path / "crash_server.py"
    server.write_text(
        "import sys, json\n"
        "line = sys.stdin.readline()\n"
        "msg = json.loads(line)\n"
        "if msg.get('method') == 'initialize':\n"
        "    print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'],\n"
        "                      'result': {'protocolVersion': '2024-11-05',\n"
        "                                 'capabilities': {},\n"
        "                                 'serverInfo': {'name': 'crash', 'version': '0'}}}), flush=True)\n"
        "    sys.exit(2)  # 初始化后立即崩溃\n",
        encoding="utf-8",
    )
    client = McpStdioClient(command=sys.executable, args=[str(server)],
                            env={"PYTHONIOENCODING": "utf-8"}, timeout=5.0)
    try:
        with pytest.raises(McpConnectionError, match="退出"):
            await client.list_tools()
    finally:
        await client.close()


async def test_read_rejects_protected_and_linked_files(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    source = tmp_path / "outside.txt"
    source.write_text("private", encoding="utf8")
    (root / "alias.txt").hardlink_to(source)
    (root / ".env").write_text("private", encoding="utf8")
    client = _client(root)
    try:
        for name in [".env", "alias.txt"]:
            result = await client.call_tool("read_text", {"path": name})
            assert result["isError"] and "private" not in str(result)
    finally:
        await client.close()
