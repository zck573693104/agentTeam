"""客服工人池 — v2 worker-pool 预设(由 v1 Agent 树压平:Router + 扁平工人池)。

用法: 逐个 POST /api/workers 注册 WORKERS;MCP 服务随 worker 挂载(写进该工人
每张工单的 dsh 启动补丁,工具名 mcp__<server>__<tool>)。

注意: dsh 的审批按沙箱边界触发,没有「按工具名审批」。要对某个 MCP 工具设
人工闸门,只能在职责里要求工人先经 ask_user_question 征得同意(软约束)。
"""
from __future__ import annotations

from agentteam.v2.domain.worker import WorkerDef

_TICKET_MCP = {"name": "ticket", "command": "npx", "args": ["-y", "demo-mcp-ticket"], "transport": "stdio"}

WORKERS: list[WorkerDef] = [
    WorkerDef(
        name="frontline",
        system_prompt="你是一线客服,使用 ticket MCP(mcp__ticket__list / mcp__ticket__get)列出/查看工单,"
                      "用 mcp__ticket__note 创建内部备注。",
        mcp_servers=[_TICKET_MCP],
    ),
    WorkerDef(
        name="specialist",
        system_prompt="你是技术专家,使用 ticket MCP(mcp__ticket__resolve_ticket)解决工单,必要时 read 查看文档。",
        mcp_servers=[_TICKET_MCP],
    ),
    WorkerDef(
        name="complaint_handler",
        system_prompt="你是投诉处理员,使用 ticket MCP(mcp__ticket__escalate_complaint)升级投诉工单。"
                      "升级前必须先用 ask_user_question 征得人工同意。",
        mcp_servers=[_TICKET_MCP],
    ),
]

METADATA = {
    "name": "customer_support",
    "title": "客服工人池",
    "description": "一线/专家/投诉处理;ticket MCP,升级前先问人",
}
