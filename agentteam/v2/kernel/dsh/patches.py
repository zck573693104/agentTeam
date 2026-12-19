"""每工单启动补丁:把工人配置翻译成 dsh profile 的 --patch 覆盖层。

dsh 的工人角色、MCP、工具开关都是**进程级**配置,没有按会话的接口;每张工单
独占一个 runtime 进程,所以「一工单一补丁」就足以表达全部工人差异。

补丁语义(0.3.0rc2 实测):同 id 行逐层覆盖;config 整体替换,不做深合并。
"""
from __future__ import annotations

import json
import platform
import shutil
from pathlib import Path
from typing import Any

GIT_BASH_CANDIDATES = (r"C:\Program Files\Git\bin", r"C:\Program Files (x86)\Git\bin")

_HEAD = "# AgentTeam 工单启动补丁(由 agentteam/v2/kernel/dsh/patches.py 生成,勿手改)\n"

# system-prompt 的 config 被整体替换,默认键要一并写回。
# personaPrefix 可以带 {{model}},但不能带 {{cwd}}(装配会失败)。
_PERSONA_ROW = """\
- id: system-prompt
  config:
    includeHarnessIdentity: true
    includeRuntimeContext: true
    personaPrefix: {persona}
"""

# tool-schedule:进程随工单结束,定时提醒永远不会触发;
# tool-plugin-manager:每个动作都要审批,在无人值守的工单里只会制造审批噪音;
# tool-cordis(cordis_inspect):内省 runtime 自身的插件配置 —— 那里面有 MCP 的
# 鉴权头和环境变量,不该出现在工人的工具表里。
_DISABLED_ROWS = """\
- id: tool-schedule
  disabled: true
- id: tool-plugin-manager
  disabled: true
- id: tool-cordis
  disabled: true
"""

# dsh 在 win32 上默认用 pwsh(PowerShell 7);没装时切回 bash。
# 默认值是 `!!js process.platform === 'win32'` 表达式,补丁用字面量覆盖即可。
_BASH_ROWS = """\
- id: pwsh-sandbox
  disabled: true
- id: tool-pwsh
  disabled: true
- id: bash-sandbox
  disabled: false
- id: tool-bash
  disabled: false
"""


def resolve_shell(shell: str) -> str:
    """auto:win32 装了 pwsh 就用 pwsh,否则切回 bash;非 win32 恒为 bash。"""
    if shell != "auto":
        return shell
    if platform.system() != "Windows":
        return "bash"
    return "pwsh" if shutil.which("pwsh") else "bash"


def git_bash_dir() -> Path | None:
    """Git Bash 的 bin 目录(只含 bash/git/sh,适合前置到子进程 PATH 最前)。

    dsh 的 bash 工具按名字找 bash;System32 下的 bash.exe 是 WSL 启动器,
    必须让 Git 的排在它前面,否则工具调用会落到 WSL 上。
    """
    for cand in GIT_BASH_CANDIDATES:
        if (Path(cand) / "bash.exe").is_file():
            return Path(cand)
    git = shutil.which("git")
    if git:  # <Git>\\cmd\\git.exe → <Git>\\bin
        d = Path(git).resolve().parent.parent / "bin"
        if (d / "bash.exe").is_file():
            return d
    return None


def mcp_servers_to_dsh(servers: list[dict] | None) -> dict[str, dict[str, Any]]:
    """WorkerDef.mcp_servers(MCPServer 同构 dict)→ dsh mcp-manager 的 servers 表。

    transport: stdio | http → stdio | streamable-http;工具名在 dsh 里是
    mcp__<serverName>__<tool>。未用到的鉴权字段原样丢弃(dsh 侧用 headers 表达)。
    可选的 `options` 字典原样并入该 server 行,用来透传 dsh 专属设置
    (如 startupTimeoutMs / toolLoading)。
    """
    out: dict[str, dict[str, Any]] = {}
    for s in servers or []:
        name = str(s.get("name") or "").strip()
        if not name:
            continue
        if (s.get("transport") or "stdio") == "http":
            row: dict[str, Any] = {"transport": "streamable-http", "url": s.get("url") or ""}
            if s.get("auth_type") == "bearer" and s.get("auth_credential"):
                row["headers"] = {"Authorization": f"Bearer {s['auth_credential']}"}
        else:
            row = {
                "transport": "stdio",
                "command": s.get("command") or "",
                "args": [str(a) for a in (s.get("args") or [])],
                "env": {str(k): str(v) for k, v in (s.get("env") or {}).items()},
            }
        if isinstance(s.get("options"), dict):
            row.update(s["options"])
        out[name] = row
    return out


def build_patch(
    path: Path, *, persona: str, mcp_servers: list[dict] | None = None,
    shell: str = "auto",
) -> Path:
    """写出一工单的启动补丁文件,返回其路径。"""
    parts = [_HEAD, _PERSONA_ROW.format(persona=_block(persona)), _DISABLED_ROWS]
    if resolve_shell(shell) == "bash" and platform.system() == "Windows":
        parts.append(_BASH_ROWS)
    servers = mcp_servers_to_dsh(mcp_servers)
    if servers:
        parts.append("- id: mcp-manager\n  config:\n    servers:"
                     + _inline(servers, indent=6) + "\n")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(parts), encoding="utf-8")
    return path


def _block(text: str, indent: int = 10) -> str:
    """多行文本 → YAML 字面量块,内容原样保留(行首的 # 、缩进都不是语法)。"""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    pad = " " * indent
    return "|-\n" + "\n".join((pad + ln) if ln else "" for ln in lines)


def _inline(obj: Any, indent: int) -> str:
    """小对象 → 带缩进的 YAML(标量走 JSON 转义,是合法的 YAML 标量)。

    嵌套的字典 / 列表另起一行缩进,这时键后面不留空格(YAML 里虽无害,但脏)。
    """
    pad = " " * indent
    if isinstance(obj, dict):
        if not obj:
            return "{}"
        lines = []
        for k, v in obj.items():
            rendered = _inline(v, indent + 2)
            sep = "" if rendered.startswith("\n") else " "
            lines.append(f"{pad}{k}:{sep}{rendered}")
        return "\n" + "\n".join(lines)
    if isinstance(obj, list):
        if not obj:
            return "[]"
        lines = []
        for x in obj:
            rendered = _inline(x, indent + 2)
            sep = "" if rendered.startswith("\n") else " "
            lines.append(f"{pad}-{sep}{rendered}")
        return "\n" + "\n".join(lines)
    return json.dumps(obj, ensure_ascii=False)
