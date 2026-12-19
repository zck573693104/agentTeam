"""项目管理工人池 — v2 worker-pool 预设(由 v1 Agent 树压平:Router + 扁平工人池)。

用法: 逐个 POST /api/workers 注册 WORKERS;MCP 服务随 worker 挂载(写进该工人
每张工单的 dsh 启动补丁,工具名 mcp__<server>__<tool>)。
"""
from __future__ import annotations

from agentteam.v2.domain.worker import WorkerDef

_TASK_MCP = {"name": "task", "command": "npx", "args": ["-y", "demo-mcp-task"], "transport": "stdio"}

WORKERS: list[WorkerDef] = [
    WorkerDef(
        name="task_breaker",
        system_prompt="你是任务拆解师,使用 task MCP(mcp__task__create_task)创建任务。",
        mcp_servers=[_TASK_MCP],
    ),
    WorkerDef(
        name="progress_tracker",
        system_prompt="你是进度跟踪师,使用 task MCP(mcp__task__list_tasks)查询任务状态。",
        mcp_servers=[_TASK_MCP],
    ),
    WorkerDef(
        name="risk_assessor",
        system_prompt="你是风险评估师,用 read 查看风险登记册与项目文档,输出风险清单。",
    ),
]

METADATA = {
    "name": "project_management",
    "title": "项目管理工人池",
    "description": "拆解/跟踪/风险评估;task MCP",
}
