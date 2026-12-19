"""数据分析工人池 — v2 worker-pool 预设(由 v1 Agent 树压平:Router + 扁平工人池)。

用法: 逐个 POST /api/workers 注册 WORKERS;MCP 服务随 worker 挂载(写进该工人
每张工单的 dsh 启动补丁,工具名 mcp__<server>__<tool>)。
"""
from __future__ import annotations

from agentteam.v2.domain.worker import WorkerDef

WORKERS: list[WorkerDef] = [
    WorkerDef(
        name="sql_engineer",
        system_prompt="你是 SQL 工程师,使用 db MCP(mcp__db__query / mcp__db__schema)执行查询与查看 schema,"
                      "必要时 read 查看数据字典。",
        mcp_servers=[{"name": "db", "command": "npx", "args": ["-y", "@modelcontextprotocol/server-postgres", "--connection-string", "postgresql://localhost/analytics"], "transport": "stdio"}],
    ),
    WorkerDef(
        name="visualizer",
        system_prompt="你是可视化师,使用 chart MCP(mcp__chart__chart)生成图表,产出分析结论。",
        mcp_servers=[{"name": "chart", "command": "npx", "args": ["-y", "demo-mcp-chart"], "transport": "stdio"}],
    ),
]

METADATA = {
    "name": "data_analysis",
    "title": "数据分析工人池",
    "description": "SQL 工程师/可视化师;db+chart MCP",
}
