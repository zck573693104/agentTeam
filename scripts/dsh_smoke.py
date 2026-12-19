"""dsh runtime 冒烟实测(阶段 0 关口 + 每次改补丁后的回归)。

无 API Key 可跑到「runtime 启动 + 补丁加载 + 并发/进程回收 + 落盘请求头核对」;
设了 DEEPSEEK_API_KEY 再加跑一轮真实对话(`--prompt`)。

用法:
    python scripts/dsh_smoke.py                      # 不需要 Key
    python scripts/dsh_smoke.py --prompt "回复 OK"   # 需要 DEEPSEEK_API_KEY

隔离的 DSH_HOME 建在系统临时目录,跑完即删(--keep 保留)。
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

GIT_BASH_HINT = r"C:\Program Files\Git\bin"

PERSONA = "你是 AgentTeam 的测试工人。\n只做被要求的事。\n"


def build_patch(path: Path, *, bash: bool = False,
                mcp_servers: list[dict] | None = None) -> Path:
    """复用生产补丁生成器:冒烟验证的就是每张工单真正会用的那份补丁。"""
    from agentteam.v2.kernel.dsh.patches import build_patch as _build

    return _build(path, persona=PERSONA, mcp_servers=mcp_servers,
                  shell="bash" if bash else "auto")


def parse_rows(text: str) -> dict[str, dict]:
    """`--dump-config` 输出 → {id: {name, disabled, raw}}(行级扫描,够冒烟用)。"""
    rows: dict[str, dict] = {}
    cur = None
    for ln in text.splitlines():
        m = re.match(r"^- id: (\S+)\s*$", ln)
        if m:
            cur = {"name": None, "disabled": None, "raw": []}
            rows[m.group(1)] = cur
            continue
        if cur is None:
            continue
        cur["raw"].append(ln)
        m = re.match(r"^  name: (.*)$", ln)
        if m:
            cur["name"] = m.group(1).strip()
        m = re.match(r"^  disabled: (.*)$", ln)
        if m:
            cur["disabled"] = m.group(1).strip()
    return rows


def runtime_exe() -> str:
    from deepseek_harness_runtime import resolve_bundled_launch_args

    return resolve_bundled_launch_args()[0]


def dump_config(home: Path, patch: Path | None) -> tuple[int, str, str]:
    cmd = [runtime_exe(), "--profile", "sdk", "--dump-config"]
    if patch is not None:
        cmd += ["--patch", str(patch)]
    r = subprocess.run(cmd, env={**os.environ, "DSH_HOME": str(home)}, capture_output=True,
                       text=True, encoding="utf-8", timeout=180)
    return r.returncode, r.stdout, r.stderr


def check(label: str, ok: bool, detail: str = "") -> bool:
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}" + (f" — {detail}" if detail else ""))
    return ok


def make_harness(home: Path, cwd: Path, patches: tuple, env: dict | None, **kw):
    """建 DeepSeekHarness,并给 runtime stderr 装上容错垫片。"""
    from deepseek_harness import DeepSeekHarness

    from agentteam.v2.kernel.dsh.runtime import tolerate_stderr

    h = DeepSeekHarness(dsh_home=str(home), cwd=str(cwd), patches=patches, env=env or {},
                        initialize_timeout_seconds=90, **kw)
    tolerate_stderr(h.client)
    return h


def _proc_tree(pid: int):
    import psutil

    try:
        root = psutil.Process(pid)
        return [root, *root.children(recursive=True)]
    except psutil.Error:
        return []


def boot_once(home: Path, cwd: Path, patches: tuple, env: dict | None, label: str) -> dict:
    """启动一个 runtime:计时 initialize、量内存、关闭后确认进程树退干净。"""
    cwd.mkdir(parents=True, exist_ok=True)
    h = make_harness(home, cwd, patches, env)
    t0 = time.perf_counter()
    info: dict = {"label": label}
    try:
        h.start()
        info["boot_s"] = round(time.perf_counter() - t0, 2)
        pid = h.client._proc.pid
        info["pid"] = pid
        tree = _proc_tree(pid)
        info["rss_mb"] = round(sum(p.memory_info().rss for p in tree) / 1e6, 1)
        info["procs"] = len(tree)
        info["ok"] = True
    except Exception as exc:  # noqa: BLE001 — 冒烟脚本要把失败原因带回去
        info["ok"] = False
        info["error"] = f"{type(exc).__name__}: {str(exc)[:600]}"
    finally:
        info["stderr_lines"] = len(h.client._stderr_lines)
        info["stderr_tail"] = h.client._stderr_lines[-1] if h.client._stderr_lines else ""
        h.close()
    gone_by = None
    for i in range(100):  # 最多等 5s
        if not _proc_tree(info.get("pid", -1)):
            gone_by = i / 20
            break
        time.sleep(0.05)
    info["gone_s"] = gone_by
    info["leaked"] = [f"{p.pid}:{p.name()}" for p in _proc_tree(info.get("pid", -1))]
    return info


def read_session(home: Path, session_id: str) -> list[dict]:
    """读 dsh 落盘的会话记录(<home>/sessions/<按 cwd 生成的目录>--/<sid>/session.v4.jsonl[.zstd])。

    请求头(system / 技能目录 / 工具表)在发往模型之前就落盘了,所以没有 Key
    也能核对「runtime 实际给模型看了什么」。压缩格式因 profile 而异:需要 zstandard。
    """
    import json

    artifact = next((home / "sessions").glob(f"*/{session_id}/session.v4.jsonl*"), None)
    if artifact is None:
        return []
    raw = artifact.read_bytes()
    if artifact.name.endswith(".zstd"):
        import zstandard

        raw = zstandard.ZstdDecompressor().stream_reader(io.BytesIO(raw)).read()
    return [json.loads(ln) for ln in raw.decode("utf-8").splitlines() if ln.strip()]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--prompt", help="有 DEEPSEEK_API_KEY 时跑一轮真实对话")
    ap.add_argument("--keep", action="store_true", help="保留临时 DSH_HOME")
    args = ap.parse_args()

    hard_fail = False
    print("== 1. 环境 ==")
    print(f"  pwsh: {shutil.which('pwsh') or '未安装'}")
    print(f"  bash: {shutil.which('bash') or '未安装'}")
    git_bash = Path(GIT_BASH_HINT) / "bash.exe"
    print(f"  Git Bash: {git_bash if git_bash.exists() else '未找到'}")
    print(f"  DEEPSEEK_API_KEY: {'已设置' if os.environ.get('DEEPSEEK_API_KEY') else '未设置'}")

    home = Path(tempfile.mkdtemp(prefix="dsh-smoke-")).resolve()
    ws = home / "ws"
    try:
        use_bash = sys.platform == "win32" and not shutil.which("pwsh")
        child_env = {}
        if use_bash and git_bash.exists():
            child_env["PATH"] = f"{git_bash.parent};{os.environ.get('PATH', '')}"
        patch = build_patch(home / "smoke.cordis.yml", bash=use_bash)
        print(f"  DSH_HOME: {home}(bash 补丁: {use_bash})")

        print("== 2. 补丁加载(--dump-config --patch) ==")
        rc, out, err = dump_config(home, patch)
        hard_fail |= not check("补丁可加载", rc == 0, f"rc={rc} {err.strip()[-300:]}")
        rows = parse_rows(out)
        hard_fail |= not check("personaPrefix 生效", any(
            "AgentTeam 的测试工人" in ln for ln in rows["system-prompt"]["raw"]),
            f"实际: {rows['system-prompt']['raw'][:6]}")
        hard_fail |= not check("tool-schedule 关闭", rows["tool-schedule"]["disabled"] == "true")
        hard_fail |= not check("tool-plugin-manager 关闭",
                               rows["tool-plugin-manager"]["disabled"] == "true")
        hard_fail |= not check("tool-cordis 关闭", rows["tool-cordis"]["disabled"] == "true")
        if use_bash:
            for rid, want in (("bash-sandbox", "false"), ("tool-bash", "false"),
                              ("pwsh-sandbox", "true"), ("tool-pwsh", "true")):
                hard_fail |= not check(f"{rid}.disabled == {want}",
                                       rows[rid]["disabled"] == want,
                                       f"实际 {rows[rid]['disabled']}")

        print("== 3. 冷启动 ×3(无 Key,只到 initialize) ==")
        boots = [boot_once(home, ws, (str(patch),), child_env, f"#{i + 1}") for i in range(3)]
        for b in boots:
            if not b["ok"]:
                hard_fail |= not check(f"启动 {b['label']}", False, b.get("error", ""))
                continue
            leak = bool(b["leaked"])
            hard_fail |= leak
            print(f"  [INFO] 启动 {b['label']}: {b['boot_s']}s · RSS {b['rss_mb']}MB · "
                  f"进程 {b['procs']} 个 · 关闭后 {b['gone_s']}s 退净"
                  + (f" · 泄漏: {b['leaked']}" if leak else ""))

        print("== 4. 3 个 runtime 共享同一 DSH_HOME ==")
        import threading

        hs = [make_harness(home, ws, (str(patch),), child_env) for _ in range(3)]
        errs: list[str] = []

        def _start(h):
            try:
                h.start()
            except Exception as exc:  # noqa: BLE001
                errs.append(f"{type(exc).__name__}: {str(exc)[:200]}")

        threads = [threading.Thread(target=_start, args=(h,)) for h in hs]
        t0 = time.perf_counter()
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        elapsed = round(time.perf_counter() - t0, 2)
        live = [h for h in hs if getattr(h, "_initialized", False)]
        hard_fail |= not check("3 个并发启动全部成功", len(live) == 3 and not errs,
                               f"{len(live)}/3 · {elapsed}s · {errs[:1]}")
        for h in hs:
            h.close()

        print("== 5. MCP 连不上时启动会不会被拖住 ==")
        bad = build_patch(home / "bad-mcp.cordis.yml", bash=use_bash, mcp_servers=[{
            # WorkerDef.mcp_servers 的形状:options 里的 dsh 专属设置原样透传
            "name": "ghost", "transport": "stdio", "command": "agentteam-no-such-mcp-server",
            "args": [], "options": {"startupTimeoutMs": 5000},
        }])
        b = boot_once(home, ws, (str(bad),), child_env, "bad-mcp")
        if b["ok"]:
            print(f"  [INFO] 坏 MCP 下启动成功: {b['boot_s']}s(泄漏: {b['leaked'] or '无'})")
            hard_fail |= bool(b["leaked"])
            # 坏 MCP 会无限重连:cmd 的 GBK 报错不停写 stderr,读取线程必须活着(垫片)
            print(f"  [INFO] stderr 行数 {b['stderr_lines']} · 末行: "
                  f"{b['stderr_tail'][:90]!r}")
        else:
            print(f"  [INFO] 坏 MCP 下启动失败: {b.get('error', '')[:300]}")

        print("== 6. 跑一轮(无 Key 也行):核对 runtime 实际发给模型的内容 ==")
        # 技能库 = <DSH_HOME>/skills:放一个探针技能,看它进不进模型的技能目录
        (home / "skills").mkdir(parents=True, exist_ok=True)
        (home / "skills" / "smoke-probe-skill.md").write_text(
            "---\nname: smoke-probe-skill\ndescription: 冒烟探针技能\n---\n\n只用于冒烟。\n",
            encoding="utf-8")
        h = make_harness(home, ws, (str(patch),), child_env, approval_requests=True)
        try:
            h.start()
            r = h.run("回复 OK", session_id="smoke-probe")
        finally:
            h.close()
        reason = next((e["data"].get("reason") for e in reversed(r.events)
                       if e.get("type") == "turn/end"), {}) or {}
        if os.environ.get("DEEPSEEK_API_KEY"):
            print(f"  [INFO] 有 Key:finish={r.finish_reason} response={r.final_response[:80]!r}")
        else:
            hard_fail |= not check("无 Key → 轮次以 MISSING_CREDENTIAL 干净失败",
                                   (reason.get("error") or {}).get("code") == "MISSING_CREDENTIAL",
                                   str(reason.get("error") or reason)[:200])
        records = read_session(home, "smoke-probe")
        if not records:
            hard_fail |= not check("读会话落盘记录", False, "没有 session.v4.jsonl(需要 zstandard)")
        else:
            def rec(record_type: str) -> list[dict]:
                return [x.get("data") or {} for x in records if x.get("type") == record_type]

            presets = [x.get("preset") for x in rec("permission/preset")]
            hard_fail |= not check("沙箱预设 = workspace-write", presets == ["workspace-write"],
                                   str(presets))
            header = (rec("request/header") or [{}])[-1].get("header") or {}
            names = sorted(t.get("name", "") for t in header.get("tools") or [])
            print(f"  [INFO] 工具表({len(names)}): {names}")
            must = {"skill", "ask_user_question", "read", "write", "edit"}
            hard_fail |= not check("工具表含 skill / ask_user_question / read / write / edit",
                                   must <= set(names), f"缺 {sorted(must - set(names))}")
            hard_fail |= not check("cordis_inspect 不在工具表", "cordis_inspect" not in names)
            expect = "pwsh" if (sys.platform == "win32" and not use_bash) else "bash"
            other = "bash" if expect == "pwsh" else "pwsh"
            hard_fail |= not check(f"shell 工具是 {expect}(补丁后)",
                                   expect in names and other not in names)
            hard_fail |= not check("角色卡(personaPrefix)进了系统消息", any(
                "AgentTeam 的测试工人" in json.dumps(x, ensure_ascii=False)
                for x in rec("system/message")))
            hard_fail |= not check("<DSH_HOME>/skills 下的技能进了模型技能目录", any(
                "<available_skills>" in json.dumps(x, ensure_ascii=False)
                and "smoke-probe-skill" in json.dumps(x, ensure_ascii=False)
                for x in rec("user/message")))
            config = header.get("config") or {}
            print(f"  [INFO] 请求配置: provider={config.get('provider')} model={config.get('model')} "
                  f"maxTokens={config.get('maxTokens')} reasoningEffort={config.get('reasoningEffort')}")

        if args.prompt:
            print("== 7. 真实对话(需要 Key) ==")
            if not os.environ.get("DEEPSEEK_API_KEY"):
                hard_fail |= not check("DEEPSEEK_API_KEY", False, "未设置,跳过")
            else:
                h = make_harness(home, ws, (str(patch),), child_env, approval_requests=True)
                try:
                    h.start()
                    t0 = time.perf_counter()
                    methods: dict[str, int] = {}
                    types: dict[str, int] = {}

                    def on_n(n):
                        methods[n.method] = methods.get(n.method, 0) + 1
                        if n.method == "session.event":
                            et = (n.payload.get("event") or {}).get("type", "?")
                            types[et] = types.get(et, 0) + 1

                    r = h.run(args.prompt, session_id="smoke-live", on_notification=on_n)
                    print(f"  [INFO] 耗时 {time.perf_counter() - t0:.1f}s · "
                          f"finish_reason={r.finish_reason}")
                    print(f"  [INFO] final_response: {r.final_response[:300]!r}")
                    print(f"  [INFO] notification methods: {methods}")
                    print(f"  [INFO] event types: {types}")
                    for e in r.events:
                        if e.get("type") == "assistant/message":
                            print(f"  [INFO] usage 样例: "
                                  f"{(e.get('data') or {}).get('usage')}")
                            break
                finally:
                    h.close()
    finally:
        if args.keep:
            print(f"  (保留 DSH_HOME: {home})")
        else:
            shutil.rmtree(home, ignore_errors=True)

    print("== 结论 ==")
    print("  存在硬失败" if hard_fail else "  全部通过")
    return 1 if hard_fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
