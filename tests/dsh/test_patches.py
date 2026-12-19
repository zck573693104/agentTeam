"""启动补丁:工人配置 → dsh --patch 覆盖层(纯函数,不需要 runtime)。"""
from __future__ import annotations

import platform

from agentteam.v2.domain.worker import WorkerDef, normalize_model
from agentteam.v2.kernel.dsh.patches import build_patch, mcp_servers_to_dsh, resolve_shell


def _patch(tmp_path, **kw) -> str:
    path = build_patch(tmp_path / "t.cordis.yml", persona="你是工人。\n第二行: # 不是注释。", **kw)
    return path.read_text(encoding="utf-8")


def test_persona_is_a_literal_block(tmp_path):
    text = _patch(tmp_path)
    assert "personaPrefix: |-\n          你是工人。\n          第二行: # 不是注释。" in text
    # 补丁整体替换 config,默认键要写回
    assert "includeHarnessIdentity: true" in text
    assert "includeRuntimeContext: true" in text


def test_unrelated_tools_are_disabled(tmp_path):
    text = _patch(tmp_path)
    assert "- id: tool-schedule\n  disabled: true\n" in text
    assert "- id: tool-plugin-manager\n  disabled: true\n" in text
    assert "- id: tool-cordis\n  disabled: true\n" in text   # 内省 runtime 配置,工人不该有


def test_shell_rows_only_for_bash_on_windows(tmp_path):
    assert "bash-sandbox" not in _patch(tmp_path, shell="pwsh")
    text = _patch(tmp_path, shell="bash")
    if platform.system() == "Windows":
        assert "- id: pwsh-sandbox\n  disabled: true" in text
        assert "- id: bash-sandbox\n  disabled: false" in text
    else:
        assert "bash-sandbox" not in text  # 非 Windows 本来就是 bash,不必动


def test_mcp_mapping_and_patch_row(tmp_path):
    servers = [
        {"name": "ticket", "command": "npx", "args": ["-y", "demo"], "transport": "stdio",
         "env": {"T": "1"}, "options": {"startupTimeoutMs": 5000}},
        {"name": "remote", "transport": "http", "url": "https://mcp.example/mcp",
         "auth_type": "bearer", "auth_credential": "tok"},
        {"name": "", "command": "ignored"},
    ]
    rows = mcp_servers_to_dsh(servers)
    assert rows == {
        "ticket": {"transport": "stdio", "command": "npx", "args": ["-y", "demo"],
                   "env": {"T": "1"}, "startupTimeoutMs": 5000},
        "remote": {"transport": "streamable-http", "url": "https://mcp.example/mcp",
                   "headers": {"Authorization": "Bearer tok"}},
    }
    text = _patch(tmp_path, mcp_servers=servers)
    assert "- id: mcp-manager\n  config:\n    servers:\n" in text
    assert "      ticket:" in text and "        startupTimeoutMs: 5000" in text
    assert '      remote:' in text and 'Authorization: "Bearer tok"' in text
    assert ": \n" not in text   # 换行的值后面不留悬空空格


def test_no_mcp_row_without_servers(tmp_path):
    assert "mcp-manager" not in _patch(tmp_path)


def test_resolve_shell_prefers_pwsh_only_when_present():
    assert resolve_shell("bash") == "bash"
    assert resolve_shell("pwsh") == "pwsh"
    if platform.system() != "Windows":
        assert resolve_shell("auto") == "bash"


def test_legacy_model_shapes_normalize_to_default():
    """旧的 ModelRef 路由(qwen/openai/…)在 dsh 下不存在 → 视为用部署默认。"""
    assert normalize_model({"provider": "qwen", "name": "qwen-max"}) is None
    assert normalize_model({"provider": "anthropic", "name": "claude-x"}) is None
    assert normalize_model({}) is None
    assert normalize_model(None) is None
    assert normalize_model({"provider": "", "model": "x"}) is None
    # dsh 路由原样保留;旧键名 name 也认
    assert normalize_model({"provider": "deepseek-official", "model": "deepseek-v4-flash"}) == {
        "provider": "deepseek-official", "model": "deepseek-v4-flash"}
    assert normalize_model({"provider": "deepseek-official", "name": "deepseek-v4-pro"}) == {
        "provider": "deepseek-official", "model": "deepseek-v4-pro"}
    assert normalize_model({"provider": "p", "model": "m", "reasoning_effort": "low",
                            "max_tokens": 4096}) == {
        "provider": "p", "model": "m", "reasoning_effort": "low", "max_tokens": 4096}


def test_worker_def_round_trip_normalizes_model():
    w = WorkerDef.from_dict({"name": "coder", "model": {"provider": "ollama", "name": "llama3"}})
    assert w.model is None
    assert w.to_dict()["model"] is None
