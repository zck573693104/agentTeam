"""dev_pool — 研发工人池预设(v2 首个内置池)。

Router(轻量模型) + coder/tester 两 worker,执行交给 dsh(DeepSeek Harness):
- coder: 在工单工作区内编码;越出工作区的操作需人工批准
- tester: 只读验收 + 联网查资料

用法:
    POST /api/workers 逐个注册 WORKERS
    或 agentteam install-preset dev_pool
"""
from __future__ import annotations

from agentteam.v2.domain.worker import WorkerDef

WORKERS: list[WorkerDef] = [
    WorkerDef(
        name="coder",
        system_prompt=(
            "你是编码工程师,负责实现代码任务。"
            "在工单工作区内用 read/write/edit/bash 完成编码;"
            "工作区内的改动免审批;越出工作区的操作会被沙箱拦截,需要人工批准。"
            "完成后用一句话汇报改动点。"
        ),
        approval_targets=["*"],   # 越界操作转人工
    ),
    WorkerDef(
        name="tester",
        system_prompt=(
            "你是测试工程师,负责验收编码产出。"
            "用 read/glob/grep 检查文件与测试用例,用 bash 跑测试,用 web_search 查询资料;"
            "发现问题用一句话说明,通过则明确说「验收通过」。"
        ),
    ),
]

METADATA = {
    "name": "dev_pool",
    "title": "研发工人池",
    "description": "Router + coder/tester;越界操作审批,验收闭环",
    "category": "dev",
}
