"""MCP server 验证脚本：连接 stdio server，列出工具并调用 fault_code 工具。

用法（在 backend 目录、已激活 venv）：
    python test_mcp.py

预期：列出 5 个工具（fault_code / rag_retrieve / nameplate / symptom / safety_manual），
并返回海尔冰箱 E1 的查表结果。
"""
import asyncio
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def main() -> None:
    # 使用当前解释器（venv）启动子进程，避免 PATH 里的系统 python 缺少依赖
    params = StdioServerParameters(command=sys.executable, args=["-m", "app.mcp_server"])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()

            tools = await session.list_tools()
            print("=== 工具列表 ===")
            for t in tools.tools:
                print(f"- {t.name}: {t.description}")

            print("\n=== 调用 fault_code ===")
            result = await session.call_tool(
                "fault_code",
                {
                    "brand": "海尔",
                    "category": "refrigerator",
                    "code": "E1",
                },
            )
            for c in result.content:
                if getattr(c, "text", None):
                    print(c.text)


if __name__ == "__main__":
    asyncio.run(main())
