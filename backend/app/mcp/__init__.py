"""MCP 层（P4）：stdio JSON-RPC 2.0 客户端，连接真实 MCP Server。

范围（总任务 §7）：
- Server 管理：servers 配置存 settings KV（domain=mcp），discover 持久化工具清单与状态
- 工具发现/调用：initialize → tools/list → tools/call，超时与异常明确报错
- 不并入现有 Tool Registry（任务红线：不为 MCP 破坏现有注册表）
"""

from app.mcp.client import McpStdioClient

__all__ = ["McpStdioClient"]
