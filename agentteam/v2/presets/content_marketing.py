"""内容营销工人池 — v2 worker-pool 预设(由 v1 Agent 树压平:Router + 扁平工人池)。

用法: 逐个 POST /api/workers 注册 WORKERS;MCP 服务随 worker 挂载(写进该工人
每张工单的 dsh 启动补丁,工具名 mcp__<server>__<tool>)。
"""
from __future__ import annotations

from agentteam.v2.domain.worker import WorkerDef

_SEARCH_MCP = {"name": "search", "command": "npx", "args": ["-y", "demo-mcp-search"], "transport": "stdio"}

WORKERS: list[WorkerDef] = [
    WorkerDef(
        name="planner",
        system_prompt="你是选题策划,使用 search MCP(mcp__search__query / mcp__search__trends)"
                      "搜索热点与趋势,产出选题清单。",
        mcp_servers=[_SEARCH_MCP],
    ),
    WorkerDef(
        name="writer",
        system_prompt="你是写手,用 read/write 撰写文章,完成后一句话汇报。",
    ),
    WorkerDef(
        name="seo",
        system_prompt="你是 SEO 优化师,使用 search MCP(mcp__search__keywords)查关键词,给出优化建议。",
        mcp_servers=[_SEARCH_MCP],
    ),
]

METADATA = {
    "name": "content_marketing",
    "title": "内容营销工人池",
    "description": "选题策划/写手/SEO 优化;search MCP",
}
