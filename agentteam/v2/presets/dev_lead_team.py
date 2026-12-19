"""研发工人池 — v2 worker-pool 预设(由 v1 Agent 树压平:Router + 扁平工人池)。

用法: 逐个 POST /api/workers 注册 WORKERS;执行交给 dsh,越出工作区的操作需人工批准。
"""
from __future__ import annotations

from agentteam.v2.domain.worker import WorkerDef

WORKERS: list[WorkerDef] = [
    WorkerDef(
        name="coder",
        system_prompt="你是代码工程师,在工单工作区内用 read/write/edit/bash 完成编码任务。越出工作区的操作需人工批准。",
        approval_targets=["*"],
    ),
    WorkerDef(
        name="tester",
        system_prompt="你是测试员,在工单工作区内用 read/write/bash 编写并运行测试用例。越出工作区的操作需人工批准。",
        approval_targets=["*"],
    ),
]

METADATA = {
    "name": "dev_lead_team",
    "title": "研发工人池",
    "description": "coder/tester;越界操作审批",
}
