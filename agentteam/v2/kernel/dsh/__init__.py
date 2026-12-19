"""dsh(DeepSeek Harness)执行层适配 —— 每张工单独占一个 runtime 进程。

- patches:工人配置 → 启动补丁(角色 / MCP / 工具开关 / shell)
- mapper: dsh 通知 → AgentTeam 事件 + transcript 投影 + 用量
- runtime:TicketRuntime 状态机(审批 / 提问 / 预算 / 步数 / 撤权 / 恢复)
- judge:轻量研判(Router 派工 / Eval / 蒸馏 / 复盘)共用一个无工具进程
- backend:唯一 import deepseek_harness 的地方(测试在此换成假 SDK)
"""
from agentteam.v2.kernel.dsh.judge import (
    DshJudge,
    Judge,
    close_judges,
    sweep_judge_sessions,
)
from agentteam.v2.kernel.dsh.runtime import (
    DEFAULT_MODEL,
    DEFAULT_PROVIDER,
    ModelRoute,
    RuntimeConfig,
    RuntimeFactory,
    SessionResult,
    TicketRuntime,
)

__all__ = [
    "DEFAULT_MODEL",
    "DEFAULT_PROVIDER",
    "DshJudge",
    "Judge",
    "ModelRoute",
    "RuntimeConfig",
    "RuntimeFactory",
    "SessionResult",
    "TicketRuntime",
    "close_judges",
    "sweep_judge_sessions",
]
