# -*- coding: utf-8 -*-
"""真实 MCP stdio 客户端适配（P1-B04）。

通过 `mcp` SDK 启动 `python -m app.mcp_server` 子进程，按 MCP 协议调用工具。
仅当 `TOOL_TRANSPORT=mcp_stdio` 时由工具网关使用；默认 local 不启动子进程。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
from typing import Any

from ..config import BASE_DIR


class MCPToolClientError(RuntimeError):
    """MCP 工具调用失败。"""


def _extract_result(result: Any) -> Any:
    """从 CallToolResult 中提取结构化结果（兼容 structuredContent 与文本 JSON）。"""
    if getattr(result, "isError", False):
        err_text = ""
        for item in getattr(result, "content", []) or []:
            err_text = getattr(item, "text", "") or err_text
        raise MCPToolClientError(err_text or "MCP tool returned error")

    structured = getattr(result, "structuredContent", None)
    if structured is not None:
        if isinstance(structured, dict) and set(structured.keys()) == {"result"}:
            return structured["result"]
        return structured

    for item in getattr(result, "content", []) or []:
        raw_text = getattr(item, "text", None)
        if raw_text:
            text: str = str(raw_text)
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return text
    return None


async def _call_async(tool_name: str, arguments: dict[str, Any], timeout_seconds: float) -> Any:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    env = os.environ.copy()
    backend = str(BASE_DIR)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{backend}{os.pathsep}{existing}" if existing else backend
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "app.mcp_server"],
        cwd=str(BASE_DIR),
        env=env,
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool(tool_name, arguments)
            return _extract_result(result)


def _run_sync(coro: Any, timeout_seconds: float) -> Any:
    """在同步上下文运行协程；若当前线程已有事件循环则放到独立线程运行。"""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(asyncio.wait_for(coro, timeout=timeout_seconds))

    box: dict[str, Any] = {}

    def runner() -> None:
        try:
            box["value"] = asyncio.run(asyncio.wait_for(coro, timeout=timeout_seconds))
        except BaseException as exc:  # noqa: BLE001
            box["error"] = exc

    t = threading.Thread(target=runner, daemon=True)
    t.start()
    t.join(timeout_seconds + 5)
    if "error" in box:
        raise box["error"]
    if "value" not in box:
        raise TimeoutError("MCP tool call timed out")
    return box["value"]


def call_mcp_tool(
    tool_name: str,
    arguments: dict[str, Any],
    *,
    timeout_seconds: float = 15.0,
) -> Any:
    """同步调用 MCP server 的工具（stdio）。"""
    try:
        return _run_sync(_call_async(tool_name, arguments, timeout_seconds), timeout_seconds)
    except MCPToolClientError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise MCPToolClientError(f"MCP 调用 {tool_name} 失败：{type(exc).__name__}") from exc


__all__ = ["MCPToolClientError", "call_mcp_tool"]
