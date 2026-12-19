"""Judge —— 轻量研判的统一入口(Router 派工 / Eval 三事实 / 复盘蒸馏 / 校准蒸馏)。

dsh 没有单次补全接口:任何模型调用都是一个 agent turn。研判走一个常驻共享的
sdk-minimal 进程,补丁关掉全部工具 —— 实测(0.3.0rc2)请求里不再有 tools,
系统消息就是 DSH_SYSTEM_PROMPT 那一句。每次研判开一个新 session,
结果从最终文本里解 JSON;解不出来一律返回 None,由各调用点走自己的兜底。

研判进程要有自己的 DSH 主目录(不能与工单 runtime 共用):profile 不同,会话
存储的压缩格式也不同,共用一个 sessions 根会读不了对方写下的会话文件。
"""
from __future__ import annotations

import json
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, ValidationError

from agentteam.logging_config import get_logger
from agentteam.v2.kernel.dsh import backend
from agentteam.v2.kernel.dsh.runtime import DEFAULT_MODEL, DEFAULT_PROVIDER, tolerate_stderr

logger = get_logger("v2.kernel.dsh.judge")

SYSTEM_PROMPT = "你是研判助手。只输出一个 JSON 对象,不要输出 markdown 代码块,不要输出其他文字。"

SESSION_PREFIX = "judge-"

# sdk-minimal 的全部工具行;关掉之后研判进程只剩纯文本补全
_PATCH = """\
# AgentTeam 研判补丁(由 agentteam/v2/kernel/dsh/judge.py 生成,勿手改)
- id: tool-fs
  config:
    read: false
    readImage: false
    write: false
    edit: false
- id: persistent-bash
  disabled: true
- id: persistent-pwsh
  disabled: true
- id: terminal-bash
  disabled: true
- id: terminal-pwsh
  disabled: true
"""


class Judge(Protocol):
    """研判接口:给一个 pydantic 模型和一段提示词,返回模型实例;失败返回 None。"""

    def structured(self, schema: type[BaseModel], prompt: str) -> BaseModel | None: ...

    def close(self) -> None: ...


def with_schema(prompt: str, schema: type[BaseModel]) -> str:
    """提示词尾部附上输出靶子 —— dsh 没有结构化输出,字段只能写进提示里。"""
    spec = json.dumps(schema.model_json_schema(), ensure_ascii=False)
    return (f"{prompt}\n\n【输出格式】只输出一个符合以下 JSON Schema 的 JSON 对象,"
            f"不要输出其他文字:\n{spec}")


def extract_json(text: str) -> dict | None:
    """从模型输出里取第一个 JSON 对象(容忍 ```json 围栏与前后闲话)。"""
    if not text:
        return None
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    in_string = False
    escaped = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start:i + 1])
                except ValueError:
                    return None
    return None


class DshJudge:
    """常驻一个 sdk-minimal 进程;线程安全(研判可并发,各开各的 session)。"""

    def __init__(
        self,
        *,
        home: Path,
        cwd: Path,
        provider: str = DEFAULT_PROVIDER,
        model: str = DEFAULT_MODEL,
        profile: str = "sdk-minimal",
        reasoning_effort: str = "low",  # 研判是小型 JSON 判断;适配器默认 high(实测)
        max_tokens: int = 0,            # 0 = 用适配器默认
        env: dict[str, str] | None = None,
        initialize_timeout_seconds: float = 60.0,
        sdk: Any = None,
    ) -> None:
        self._home = Path(home)
        self._cwd = Path(cwd)
        self._provider = provider
        self._model = model
        self._profile = profile
        self._effort = reasoning_effort
        self._max_tokens = max_tokens
        self._env = dict(env or {})
        self._init_timeout = initialize_timeout_seconds
        self._sdk = sdk
        self._lock = threading.Lock()
        self._harness: Any = None

    def structured(self, schema: type[BaseModel], prompt: str) -> BaseModel | None:
        try:
            harness = self._ensure()
        except Exception as exc:  # noqa: BLE001 — 研判不可用不该拖垮调用方
            logger.warning("judge runtime start failed: %s", exc)
            return None
        try:
            result = harness.run(with_schema(prompt, schema),
                                 session_id=SESSION_PREFIX + uuid.uuid4().hex)
        except Exception as exc:  # noqa: BLE001
            logger.warning("judge runtime failed, will restart next time: %s", exc)
            self.close()
            return None
        response = str(getattr(result, "final_response", "") or "")
        data = extract_json(response)
        if data is None:
            logger.warning("judge returned non-JSON (finish=%s): %r",
                           getattr(result, "finish_reason", None), response[:200])
            return None
        try:
            return schema.model_validate(data)
        except ValidationError as exc:
            logger.warning("judge output does not match %s: %s", schema.__name__,
                           str(exc)[:300])
            return None

    def close(self) -> None:
        with self._lock:
            harness, self._harness = self._harness, None
        if harness is not None:
            try:
                harness.close()
            except Exception:  # noqa: BLE001
                logger.warning("judge runtime close failed", exc_info=True)

    def _ensure(self) -> Any:
        with self._lock:
            if self._harness is not None:
                return self._harness
            self._home.mkdir(parents=True, exist_ok=True)
            self._cwd.mkdir(parents=True, exist_ok=True)
            patch = self._home / "judge.cordis.yml"
            patch.write_text(_PATCH, encoding="utf-8")
            sdk = self._sdk or backend.load_sdk()
            env = dict(self._env)
            env.setdefault("DSH_SYSTEM_PROMPT", SYSTEM_PROMPT)
            harness = sdk.DeepSeekHarness(sdk.DeepSeekHarnessConfig(
                dsh_home=str(self._home), cwd=str(self._cwd),
                provider=self._provider, model=self._model,
                reasoning_effort=self._effort or None, max_tokens=self._max_tokens or None,
                profile=self._profile, patches=(str(patch),), env=env,
                initialize_timeout_seconds=self._init_timeout,
            ))
            tolerate_stderr(harness.client)
            harness.start()
            self._harness = harness
            return harness


def sweep_judge_sessions(home: Path, max_age_days: int = 7) -> int:
    """清掉过期的研判 session(每次研判落一份 JSONL,没有保留价值)。

    dsh 的落盘布局:<home>/sessions/<按 cwd 生成的目录>--/<session_id>/。
    返回删掉的 session 数;max_age_days <= 0 不做任何事。
    """
    if max_age_days <= 0:
        return 0
    sessions_root = Path(home) / "sessions"
    if not sessions_root.is_dir():
        return 0
    cutoff = time.time() - max_age_days * 86400
    removed = 0
    for session_dir in sessions_root.glob(f"*/{SESSION_PREFIX}*"):
        try:
            if session_dir.is_dir() and session_dir.stat().st_mtime < cutoff:
                shutil.rmtree(session_dir, ignore_errors=True)
                removed += 1
        except OSError:
            continue
    return removed


def close_judges(*judges: Judge | None) -> None:
    """关停用:关掉若干 Judge(同一个对象出现多次只关一次;替身缺 close 也不报错)。"""
    for judge in {id(j): j for j in judges if j is not None}.values():
        try:
            judge.close()
        except Exception:  # noqa: BLE001
            logger.warning("judge close failed", exc_info=True)
