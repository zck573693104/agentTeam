"""Worker 定义(扁平 Worker Pool 的成员,dsh: 每 Ticket 一个 Session + 独立目录)。

与 v1 Agent 树不同,v2 压平为 Router + Worker Pool:
- Router 不做技术决策、无执行工具,批注 ≤30 词
- Worker 是唯一执行者,禁止对人说话(WORKER_DISCIPLINE 兜底)
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# dsh 模型路由的持久化形状:{provider, model, reasoning_effort?, max_tokens?}
# 旧的 ModelRef 形状(provider = qwen/openai/anthropic/ollama)是自维护执行层的路由,
# dsh 下没有对应 provider → 读入时归一为「用部署默认」,存量数据无需迁移。
_LEGACY_PROVIDERS = frozenset({"qwen", "openai", "anthropic", "ollama"})

DEFAULT_MAX_ITERATIONS = 100  # 工人步数上限的默认值(0 = 不限)


def normalize_model(model: Any) -> dict[str, Any] | None:
    """WorkerDef.model 归一:合法的 dsh 路由 dict,否则 None(= 部署默认模型)。"""
    if not isinstance(model, dict) or not model:
        return None
    provider = str(model.get("provider") or "").strip()
    name = str(model.get("model") or model.get("name") or "").strip()
    if not provider or not name or provider in _LEGACY_PROVIDERS:
        return None
    out: dict[str, Any] = {"provider": provider, "model": name}
    if model.get("reasoning_effort"):
        out["reasoning_effort"] = str(model["reasoning_effort"])
    if model.get("max_tokens"):
        out["max_tokens"] = int(model["max_tokens"])
    return out


@dataclass
class WorkerDef:
    """工人池成员定义。model 为 dsh 路由 dict(None = 用部署默认模型)。"""

    name: str
    system_prompt: str = ""
    # dsh provider 路由 + 模型 id,如 {"provider": "deepseek-official", "model": "deepseek-v4-flash"}
    model: dict[str, Any] | None = None
    # 遗留字段:自维护执行层的工具白名单。dsh 下工人拥有完整工具集 + 自己的 MCP,
    # 按工具名的白名单需要写插件,不再支持;保留只为兼容存量数据与控制台。
    tools: list[str] = field(default_factory=list)
    skills: list[str] = field(default_factory=list)
    # MCP 挂载(MCPServer dict 同构)→ 写进该工人每张工单的 dsh 启动补丁
    mcp_servers: list[dict] = field(default_factory=list)
    # 人工审批开关:dsh 的审批基于沙箱——工作区内的写/shell 免审批,只有越出工作区的
    # 操作才会来问。空 = 越界一律自动拒绝(不出工作区,不打扰人);非空 = 越界转人工。
    approval_targets: list[str] = field(default_factory=list)
    # 步数上限(一个模型步 = 一步);0 = 不限。量纲随执行层变了:旧的 ReAct 轮数默认 10,
    # dsh 的 agent 步子更碎(技能 / 搜索 / 子 agent),默认放到 100
    max_iterations: int = DEFAULT_MAX_ITERATIONS
    enabled: bool = True
    # P6 组织架构:工人挂载的组织节点 id(org_nodes 表;None = 未挂载)
    org_node_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "system_prompt": self.system_prompt,
            "model": self.model,
            "tools": list(self.tools),
            "skills": list(self.skills),
            "mcp_servers": list(self.mcp_servers),
            "approval_targets": list(self.approval_targets),
            "max_iterations": self.max_iterations,
            "enabled": self.enabled,
            "org_node_id": self.org_node_id,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "WorkerDef":
        return cls(
            name=d["name"],
            system_prompt=d.get("system_prompt", ""),
            model=normalize_model(d.get("model")),
            tools=list(d.get("tools", [])),
            skills=list(d.get("skills", [])),
            mcp_servers=list(d.get("mcp_servers", [])),
            approval_targets=list(d.get("approval_targets", [])),
            max_iterations=int(d.get("max_iterations", DEFAULT_MAX_ITERATIONS)),
            enabled=bool(d.get("enabled", True)),
            org_node_id=d.get("org_node_id"),
        )


def worker_from_row(row) -> WorkerDef:
    """SQLite Row → WorkerDef(workers 表列 → dataclass)。"""
    import json

    return WorkerDef(
        name=row["name"],
        system_prompt=row["system_prompt"] or "",
        model=normalize_model(json.loads(row["model_json"]) if row["model_json"] else None),
        tools=json.loads(row["tools_json"] or "[]"),
        skills=json.loads(row["skills_json"] or "[]"),
        mcp_servers=json.loads(row["mcp_json"] or "[]"),
        approval_targets=json.loads(row["approval_json"] or "[]"),
        max_iterations=int(row["max_iterations"]),
        enabled=bool(row["enabled"]),
        org_node_id=row["org_node_id"] if "org_node_id" in row.keys() else None,
    )
