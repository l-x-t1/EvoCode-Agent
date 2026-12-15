#!/usr/bin/env python3
"""EvoCode 内置演示 MCP Server（P4）：stdio newline JSON-RPC 2.0。

用途：真实可连接、可发现、可调用的 MCP Server（端到端测试与演示）。
工具（路径全部沙箱在 MCP_SANDBOX_DIR 内，逃逸即报错）：
- list_files(path="")：列出沙箱内文件
- read_text(path)：读取文本文件（≤64KB）
- echo(text)：回显（连通性验证）

协议实现与 app/mcp/client.py 对称；stdout 只输出协议消息，日志走 stderr。
独立运行：python mcp_servers/filesystem_demo.py
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

PROTOCOL_VERSION = "2024-11-05"
SANDBOX = Path(os.environ.get("MCP_SANDBOX_DIR", os.getcwd())).resolve()
MAX_READ = 64 * 1024

TOOLS = [
    {
        "name": "list_files",
        "description": "列出沙箱目录内的文件（相对路径）",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "沙箱内相对目录，缺省为根"}},
            "required": [],
        },
    },
    {
        "name": "read_text",
        "description": "读取沙箱内文本文件内容（≤64KB）",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "沙箱内相对路径"}},
            "required": ["path"],
        },
    },
    {
        "name": "echo",
        "description": "回显文本（连通性验证）",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
]


def _resolve(path: str) -> Path:
    """沙箱解析：拒绝绝对路径与 .. 逃逸。"""
    if not path:
        return SANDBOX
    p = Path(path)
    if ":" in path or p.root or ".." in p.parts:
        raise ValueError(f"路径越界（仅允许沙箱内相对路径）: {path}")
    resolved = (SANDBOX / p).resolve()
    if resolved != SANDBOX and SANDBOX not in resolved.parents:
        raise ValueError(f"路径越界: {path}")
    for part in (*p.parts, *resolved.relative_to(SANDBOX).parts):
        name = part.casefold().rstrip(" .")
        if name in {".git", ".env"} or name.startswith(".env."):
            raise ValueError("禁止访问受保护路径")
    if resolved.is_file() and resolved.stat().st_nlink > 1:
        raise ValueError("拒绝多重硬链接文件")
    return resolved


def _tool_result(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": False}


def _tool_error(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": True}


def handle_initialize(params: dict) -> dict:
    return {
        "protocolVersion": PROTOCOL_VERSION,
        "capabilities": {"tools": {}},
        "serverInfo": {"name": "evocode-filesystem-demo", "version": "0.1.0"},
    }


def handle_tools_list(params: dict) -> dict:
    return {"tools": TOOLS}


def handle_tools_call(params: dict) -> dict:
    name = str(params.get("name", ""))
    args = params.get("arguments") or {}
    try:
        if name == "list_files":
            root = _resolve(str(args.get("path", "")))
            if not root.exists():
                return _tool_error(f"目录不存在: {args.get('path', '')}")
            items = sorted(
                (f"{p.relative_to(SANDBOX).as_posix()}/" if p.is_dir()
                 else p.relative_to(SANDBOX).as_posix())
                for p in root.iterdir() if not (p.is_symlink() or p.is_junction()))
            return _tool_result("\n".join(items) or "(空目录)")
        if name == "read_text":
            path = str(args.get("path", ""))
            f = _resolve(path)
            if not f.is_file():
                return _tool_error(f"文件不存在: {path}")
            with f.open("rb") as stream:
                data = stream.read(MAX_READ + 1)
            if len(data) > MAX_READ:
                return _tool_error(f"文件超过 64KB 上限: {path}")
            return _tool_result(data.decode("utf-8", "replace"))
        if name == "echo":
            return _tool_result(str(args.get("text", "")))
        return _tool_error(f"未知工具: {name}")
    except (ValueError, OSError) as exc:
        return _tool_error(str(exc))


HANDLERS = {
    "initialize": handle_initialize,
    "tools/list": handle_tools_list,
    "tools/call": handle_tools_call,
}


def main() -> None:
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            print(json.dumps({"jsonrpc": "2.0", "id": None,
                              "error": {"code": -32700, "message": "Parse error"}}),
                  flush=True)
            continue
        method = msg.get("method", "")
        if "id" not in msg:                      # 通知：无响应
            continue
        handler = HANDLERS.get(method)
        if handler is None:
            print(json.dumps({"jsonrpc": "2.0", "id": msg["id"],
                              "error": {"code": -32601, "message": f"Method not found: {method}"}}),
                  flush=True)
            continue
        try:
            result = handler(msg.get("params") or {})
        except Exception as exc:  # noqa: BLE001 - server 侧兜底，不崩进程
            print(json.dumps({"jsonrpc": "2.0", "id": msg["id"],
                              "error": {"code": -32603, "message": str(exc)}}),
                  flush=True)
            continue
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result},
                         ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
