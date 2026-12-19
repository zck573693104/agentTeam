"""企业研发工人池(v2 压平:原 CEO→CTO→小组 三层组织) — v2 worker-pool 预设(由 v1 Agent 树压平:Router + 扁平工人池)。

用法: 逐个 POST /api/workers 注册 WORKERS;执行交给 dsh,越出工作区的操作需人工批准。
"""
from __future__ import annotations

from agentteam.v2.domain.worker import WorkerDef

WORKERS: list[WorkerDef] = [
    WorkerDef(
        name="eng",
        system_prompt="你是代码工程师,在工单工作区内用 read/write/edit/bash 完成编码任务。越出工作区的操作需人工批准。",
        approval_targets=["*"],
    ),
    WorkerDef(
        name="reviewer",
        system_prompt="你是代码审查员,用 read/grep 审查代码与测试质量,给出改进建议。",
    ),
    WorkerDef(
        name="tester",
        system_prompt="你是测试员,在工单工作区内用 read/write/bash 编写并运行测试用例。越出工作区的操作需人工批准。",
        approval_targets=["*"],
    ),
]

METADATA = {
    "name": "enterprise_dev",
    "title": "企业研发工人池",
    "description": "eng/reviewer/tester;原三层组织压平为 Router 直派",
}
