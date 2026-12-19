"""个人助理工人池 — v2 worker-pool 预设(由 v1 Agent 树压平:Router + 扁平工人池)。

用法: 逐个 POST /api/workers 注册 WORKERS;MCP 服务随 worker 挂载(写进该工人
每张工单的 dsh 启动补丁,工具名 mcp__<server>__<tool>)。
"""
from __future__ import annotations

from agentteam.v2.domain.worker import WorkerDef

WORKERS: list[WorkerDef] = [
    WorkerDef(
        name="info_collector",
        system_prompt="你是信息收集员,使用 search MCP(mcp__search__query / mcp__search__trends)"
                      "搜索信息与趋势,汇总成简报。",
        mcp_servers=[{"name": "search", "command": "npx", "args": ["-y", "demo-mcp-search"], "transport": "stdio"}],
    ),
    WorkerDef(
        name="schedule_coordinator",
        system_prompt="你是日程协调员,使用 calendar MCP(mcp__calendar__find_slots / mcp__calendar__create)"
                      "查询空闲时段与创建日程。",
        mcp_servers=[{"name": "calendar", "command": "npx", "args": ["-y", "demo-mcp-calendar"], "transport": "stdio"}],
    ),
    WorkerDef(
        name="notifier",
        # dsh 没有按工具名的审批:发信前先问人是职责里的软约束
        system_prompt="你是提醒通知员,使用 email MCP(mcp__email__send_email)发送邮件。"
                      "发送前必须先用 ask_user_question 征得人工同意。",
        mcp_servers=[{"name": "email", "command": "npx", "args": ["-y", "demo-mcp-email"], "transport": "stdio"}],
    ),
]

METADATA = {
    "name": "personal_assistant",
    "title": "个人助理工人池",
    "description": "信息/日程/提醒;search/calendar/email MCP,发信前先问人",
}
