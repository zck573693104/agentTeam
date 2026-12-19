"""TicketRuntime —— 一张工单(一个 dsh Session)独占一个 DeepSeek Harness 进程。

为什么一工单一进程(SDK 0.3.0rc2 的硬约束):
- 线路上没有取消方法:"a client abandons a turn by closing the runtime process"
  → 撤权 / 预算止损 / 步数止损 = 关进程
- provider / model / 启动补丁都是进程级,没有按会话的接口
  → 按工人配模型、角色、MCP 天然成立

线程模型:
- 池线程(Scheduler 的有界线程池)只在 RUNNING 期间阻塞在 wait();进入
  waiting_human 即返回、释放坑位 —— 与旧 WorkerSession 的语义一致
- 轮次线程阻塞在 Session.run();runtime 暂停在审批/提问上时它一直挂着
- 请求读取线程接 approval/request;提问走 SDK 的 on_user_question 回调线程
"""
from __future__ import annotations

import os
import platform
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from agentteam.logging_config import get_logger
from agentteam.v2.domain import events as ev
from agentteam.v2.domain.events import SessionStatus
from agentteam.v2.domain.worker import WorkerDef
from agentteam.v2.kernel.dsh import backend
from agentteam.v2.kernel.dsh.mapper import EventMapper, preview_args
from agentteam.v2.kernel.dsh.patches import build_patch, git_bash_dir, resolve_shell
from agentteam.v2.kernel.workspace import unified_diff_for_write
from agentteam.v2.storage.attentions import AttentionRepo
from agentteam.v2.storage.events import EventBus, EventRepo
from agentteam.v2.storage.tickets import MessageRepo, SessionRepo, TicketRepo

logger = get_logger("v2.kernel.dsh.runtime")

DEFAULT_PROVIDER = "deepseek-official"
DEFAULT_MODEL = "deepseek-v4-flash"

# 人工决定 → dsh 审批结果。allowed-once 是唯一的放行态,只授权被问的那一次操作。
_OUTCOMES = {"approve": "allowed-once", "reject": "rejected", "answer": "rejected",
             "revoked": "cancelled"}

_TERMINAL_STATES = {"done", "failed", "cancelled"}


@dataclass
class SessionResult:
    status: SessionStatus
    reply: str | None = None
    error: str | None = None
    attention_id: str | None = None


@dataclass(frozen=True)
class ModelRoute:
    """一条 dsh 模型路由。provider/model 是进程级的:一个 runtime 一条路由。"""

    provider: str = DEFAULT_PROVIDER
    model: str = DEFAULT_MODEL

    def as_dict(self) -> dict[str, str]:
        return {"provider": self.provider, "model": self.model}


@dataclass(frozen=True)
class RuntimeConfig:
    """dsh 执行层的部署级配置(工人级差异走每工单启动补丁)。"""

    dsh_home: Path
    provider: str = DEFAULT_PROVIDER
    model: str = DEFAULT_MODEL
    profile: str = "sdk"
    permission_mode: str = "workspace-write"
    shell: str = "auto"                    # auto | bash | pwsh
    git_bash_dir: str = ""                 # 空 = 自动探测 Git Bash
    env: dict[str, str] = field(default_factory=dict)
    request_timeout_seconds: float = 0.0   # 0 = 不限(步数/预算闸门兜底)
    initialize_timeout_seconds: float = 60.0


@dataclass
class _Pending:
    """一个在等人工的决定(审批 / 提问)。"""

    attention_id: str
    decision: str | None = None
    answer: str | None = None
    cancelled: bool = False


def tolerate_stderr(client: Any) -> None:
    """SDK 0.3.0rc2 以 strict UTF-8 读 runtime stderr。

    中文 Windows 上启动失败的子进程(如不存在的 MCP 命令,经 cmd 打印
    "不是内部或外部命令")会写 GBK,读取线程随即 UnicodeDecodeError 退出,
    stderr 管道从此无人排空;坏 MCP 还会无限重连、输出不停,管道写满后
    runtime 被堵死。改为 errors="replace" 后再交给原线程读。
    """
    original = getattr(client, "_start_stderr_thread", None)
    if original is None:
        return  # SDK 内部变了(或是测试替身)→ 保持原生行为

    def start() -> None:
        proc = client._proc
        if proc is not None and proc.stderr is not None:
            try:
                proc.stderr.reconfigure(errors="replace")
            except (ValueError, OSError, AttributeError):
                pass
        original()

    client._start_stderr_thread = start


def answer_for_questions(questions: list[dict], text: str) -> dict:
    """人工的自由文本回答 → dsh user-question 应答。

    文本命中某个选项的 label 即视为选中该项,否则作为 custom 自由回答。
    多问一批时只回答第一问(纪律要求工人一次只问一个),其余注明未答。
    """
    answers = []
    for i, q in enumerate(questions):
        item: dict[str, Any] = {"id": q.get("id"), "selected": []}
        labels = [
            str(o.get("label") or "") for o in (q.get("options") or [])
            if isinstance(o, dict) and o.get("label")
        ]
        hit = next((lb for lb in labels if lb.strip().casefold() == text.strip().casefold()), None)
        if i > 0:
            item["custom"] = "(未单独回答)"
        elif hit:
            item["selected"] = [hit]
        else:
            item["custom"] = text
        answers.append(item)
    return {"answers": answers}


class RuntimeFactory:
    """每张工单造一个 TicketRuntime(= 一个进程);测试可注入假 SDK。"""

    def __init__(self, config: RuntimeConfig, *, sdk: Any = None) -> None:
        self.config = config
        self._sdk = sdk
        self._lock = threading.Lock()
        self._live: dict[str, TicketRuntime] = {}   # ticket_id → runtime

    @property
    def patches_dir(self) -> Path:
        return Path(self.config.dsh_home) / "patches"

    def _load_sdk(self) -> Any:
        if self._sdk is None:
            self._sdk = backend.load_sdk()
        return self._sdk

    def child_env(self) -> dict[str, str]:
        """runtime 子进程的附加环境变量(其余继承本进程,DEEPSEEK_API_KEY 等照常生效)。"""
        env = dict(self.config.env)
        env.setdefault("DSH_PERMISSION_MODE", self.config.permission_mode)
        if platform.system() == "Windows" and resolve_shell(self.config.shell) == "bash":
            bash_dir = Path(self.config.git_bash_dir) if self.config.git_bash_dir else git_bash_dir()
            if bash_dir is None:
                logger.warning(
                    "未找到 PowerShell 7(pwsh)也未找到 Git Bash:工单将无法执行 shell 命令")
            else:
                env["PATH"] = f"{bash_dir};{os.environ.get('PATH', '')}"
        return env

    def acquire(self, **kw: Any) -> TicketRuntime:
        """取工单的 runtime:已有活的就复用(人工决定后的恢复),否则新建。"""
        ticket = kw["ticket"]
        with self._lock:
            live = self._live.get(ticket.id)
            if live is not None and live.session_id == kw["session_id"]:
                return live
            runtime = TicketRuntime(
                config=self.config, sdk=self._load_sdk(), env=self.child_env(),
                patches_dir=self.patches_dir, on_release=self.release, **kw,
            )
            self._live[ticket.id] = runtime
            return runtime

    def release(self, runtime: "TicketRuntime") -> None:
        with self._lock:
            if self._live.get(runtime.ticket.id) is runtime:
                del self._live[runtime.ticket.id]

    def abort(self, ticket_id: str, reason: str = "cancelled") -> bool:
        """撤权 / 止损:关掉工单的 runtime 进程。返回是否有活 runtime。"""
        with self._lock:
            runtime = self._live.get(ticket_id)
        if runtime is None:
            return False
        runtime.abort(reason)
        return True

    def close_all(self) -> None:
        """关停:释放所有活进程,不改工单状态(等待人工的照旧等人工)。

        会等到各轮次线程收尾才返回 —— 它们收尾时还要写事件,底层连接不能先关。
        """
        with self._lock:
            runtimes = list(self._live.values())
        for runtime in runtimes:
            runtime.abort("shutdown")
        for runtime in runtimes:
            runtime.join()


class TicketRuntime:
    """一张工单的一次执行尝试(dsh 进程 + 协调状态机)。"""

    def __init__(
        self,
        *,
        config: RuntimeConfig,
        sdk: Any,
        env: dict[str, str],
        patches_dir: Path,
        ticket,
        session_id: str,
        worker: WorkerDef,
        workspace_dir: Path,
        persona: str,
        ticket_repo: TicketRepo,
        session_repo: SessionRepo,
        message_repo: MessageRepo,
        event_repo: EventRepo,
        attention_repo: AttentionRepo,
        bus: EventBus,
        pop_follow_ups: Callable[[], list[tuple[str, str]]] | None = None,
        on_release: Callable[["TicketRuntime"], None] | None = None,
    ) -> None:
        self.config = config
        self._sdk = sdk
        self._env = env
        self._patches_dir = Path(patches_dir)
        self.ticket = ticket
        self.session_id = session_id
        self.worker = worker
        self.workspace_dir = Path(workspace_dir)
        self.persona = persona
        self.ticket_repo = ticket_repo
        self.session_repo = session_repo
        self.message_repo = message_repo
        self.event_repo = event_repo
        self.attention_repo = attention_repo
        self.bus = bus
        self._pop_follow_ups = pop_follow_ups or (lambda: [])
        self._on_release = on_release or (lambda _rt: None)

        self._cond = threading.Condition()
        self._close_lock = threading.Lock()
        self._state = "idle"              # idle | running | waiting_human | done | failed | cancelled
        self._result: SessionResult | None = None
        self._attention_id: str | None = None
        self._pending: dict[str, _Pending] = {}
        self._abort_reason: str | None = None
        self._closed = False              # 进程已关(或正在关)
        self._turn_thread: threading.Thread | None = None
        self._harness: Any = None
        self._session: Any = None
        self._preapproved: set[str] = set()   # 重启恢复:批准过一次的工具,下次被问自动放行
        self._budget_hit = False
        self._mapper = EventMapper(session_id=session_id, worker_name=worker.name, sink=self)

    @property
    def state(self) -> str:
        with self._cond:
            return self._state

    # —— 入口(池线程) ——
    def run(self) -> SessionResult:
        """首次执行:跑到终态或暂停等人。异常不外抛(转 failed + 事件)。"""
        with self._cond:
            if self._state != "idle":
                raise RuntimeError(f"runtime 不在初始态: {self._state}")
            self._state = "running"
        self.append_message("system", self.persona)
        return self._start(resume=False, text=self._task_message())

    def resume_after_decision(self, attention: dict, decision: str, answer: str | None) -> SessionResult:
        """人工决定一个 Attention 后继续。

        - 进程还活着、正卡在这个决定上 → 把决定交给它,轮次原地续跑
        - 没有活进程(重启之后 / 预算止损后)→ 新进程 resume_session + 一条新输入
        """
        attention_id = attention["id"]
        with self._cond:
            pending = self._pending.get(attention_id)
            live = pending is not None and not self._closed
            if live:
                pending.decision = decision
                pending.answer = answer
                self._attention_id = None
                self._state = "running"
                self._cond.notify_all()
        if live:
            return self._wait()
        return self._resume_without_runtime(attention, decision, answer)

    def abort(self, reason: str = "cancelled") -> None:
        """取消 / 止损:关进程。轮次线程会收到 TransportClosedError 并按 reason 收尾。"""
        with self._cond:
            if self._abort_reason is not None:
                return
            self._abort_reason = reason
            self._closed = True
            for pending in self._pending.values():
                pending.cancelled = True
            self._cond.notify_all()
        threading.Thread(target=self._close_harness, daemon=True, name="dsh-close").start()

    def join(self, timeout: float = 10.0) -> None:
        """等轮次线程收尾。关停后它可能还在往库里写事件——连接不能先关。"""
        thread = self._turn_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    # —— RunSink:mapper 的落点(轮次线程) ——
    def emit(self, event_type: str, payload: dict) -> None:
        envelope = self.event_repo.insert(
            self.ticket.id, event_type, actor=self.worker.name,
            session_id=self.session_id, payload=payload,
        )
        self.bus.publish(self.ticket.id, envelope)

    def append_message(
        self, role: str, content: str = "", tool_calls: list[dict] | None = None,
        tool_call_id: str | None = None,
    ) -> None:
        self.message_repo.append(self.session_id, role, content,
                                 tool_calls=tool_calls, tool_call_id=tool_call_id)

    def add_tokens(self, tokens_in: int, tokens_out: int) -> None:
        self.session_repo.add_tokens(self.session_id, tokens_in, tokens_out)

    def set_iterations(self, iterations: int) -> None:
        self.session_repo.set_iterations(self.session_id, iterations)

    def on_usage(self) -> None:
        """A1 预算闸门:每个模型步之后记账;超限 → 预算 Attention + 关进程止损。"""
        if self._budget_hit:
            return
        limit = self._budget_limit()
        if not limit:
            return
        used = self.ticket_repo.ticket_tokens(self.ticket.id)
        if used <= limit:
            return
        self._budget_hit = True
        att = self.attention_repo.create(
            self.ticket.id, self.session_id, "budget",
            {"used": used, "limit": limit,
             "decision_effect": "approve = 预算翻倍继续;reject = 终止工单"},
        )
        self.emit(ev.ATTENTION_CREATED, {
            "attention_id": att["id"], "type": "budget", "used": used, "limit": limit,
        })
        self._pause(att["id"])
        self.abort("budget")

    def _budget_limit(self) -> int:
        """现时的预算:人工批准后会翻倍,不能认工单快照里的旧值。"""
        current = self.ticket_repo.get(self.ticket.id)
        return int((current.budget_tokens if current else self.ticket.budget_tokens) or 0)

    def on_step_starting(self, completed_steps: int) -> None:
        """步数闸门:旧 max_iterations 是 ReAct 轮数上限,dsh 一步一记,口径一致。"""
        limit = self.worker.max_iterations
        if limit and completed_steps >= limit:
            self.abort("iterations")

    # —— 启动与轮次 ——
    def _start(self, *, resume: bool, text: str) -> SessionResult:
        try:
            self._ensure_harness(resume=resume)
        except Exception as exc:  # noqa: BLE001 — 启动失败要落成工单 failed
            logger.exception("dsh runtime start failed for ticket %s", self.ticket.id)
            return self._finalize(SessionStatus.FAILED,
                                  error=f"dsh runtime 启动失败: {exc}"[:500])
        if self._abort_reason is not None:  # 启动期间被撤权
            return self._finalize(SessionStatus.CANCELLED)
        self.emit(ev.SESSION_STARTED, {
            "worker": self.worker.name, "resumed": resume, "runtime": "dsh",
        })
        self._turn_thread = threading.Thread(
            target=self._turn_loop, args=(text,), daemon=True,
            name=f"dsh-turn-{self.ticket.id[:8]}",
        )
        self._turn_thread.start()
        return self._wait()

    def _ensure_harness(self, *, resume: bool) -> None:
        patch = build_patch(
            self._patches_dir / f"{self.ticket.id}.cordis.yml",
            persona=self.persona, mcp_servers=self.worker.mcp_servers,
            shell=self.config.shell,
        )
        cfg = self.config
        model = self.worker.model or {}
        harness = self._sdk.DeepSeekHarness(self._sdk.DeepSeekHarnessConfig(
            dsh_home=str(cfg.dsh_home), cwd=str(self.workspace_dir),
            provider=model.get("provider") or cfg.provider,
            model=model.get("model") or cfg.model,
            reasoning_effort=model.get("reasoning_effort") or None,
            max_tokens=model.get("max_tokens") or None,
            profile=cfg.profile, patches=(str(patch),), env=self._env,
            approval_requests=True, on_user_question=self._on_user_question,
            request_timeout_seconds=cfg.request_timeout_seconds or None,
            initialize_timeout_seconds=cfg.initialize_timeout_seconds,
        ))
        self._harness = harness
        self._close_lock.acquire()  # 与并发的 abort/close 互斥:关停不能插在启动中间
        try:
            tolerate_stderr(harness.client)
            harness.start()
        finally:
            self._close_lock.release()
        # 注意:这里不重置 _abort_reason —— 启动期间到达的撤权由 _start 在后面结算
        self._mapper.reset_turn()
        self._session = (harness.resume_session(self.session_id) if resume
                         else harness.start_session(self.session_id))
        threading.Thread(target=self._request_loop, daemon=True, name="dsh-requests").start()

    def _turn_loop(self, first_text: str) -> None:
        """轮次线程:一轮跑完先看有没有积压的追问,有就再跑一轮,没有才收尾。"""
        text = first_text
        try:
            while True:
                self.append_message("user", text)
                self._mapper.reset_turn()
                result = self._session.run(text, on_notification=self._mapper.handle)
                if self._abort_reason is not None:
                    self._finish_aborted()
                    return
                follow_ups = [f for f in (self._pop_follow_ups() or []) if f[0]]
                if not follow_ups:
                    self._finish_from_result(result)
                    return
                text = "\n".join(f"【追问·{by}】{t}" for t, by in follow_ups)
        except Exception as exc:  # noqa: BLE001 — 线程池外,异常只能落成事件
            if self._abort_reason is not None:
                self._finish_aborted()
                return
            logger.exception("dsh turn crashed for ticket %s", self.ticket.id)
            self._finalize(SessionStatus.FAILED, error=f"执行异常: {exc}"[:500])

    def _finish_from_result(self, result: Any) -> None:
        kind = self._mapper.last_finish
        reply = str(getattr(result, "final_response", "") or "").strip()
        if kind == "error":
            self._finalize(
                SessionStatus.FAILED, reply=reply or None,
                error=self._mapper.last_error or "模型调用失败",
            )
        elif reply:
            self._finalize(SessionStatus.DONE, reply=reply)
        else:
            self._finalize(
                SessionStatus.FAILED,
                error=f"会话没有产生结果(turn/end: {kind or '无'})",
            )

    def _finish_aborted(self) -> None:
        reason = self._abort_reason
        if reason == "iterations":
            self._finalize(SessionStatus.FAILED,
                           error=f"迭代耗尽(超过 {self.worker.max_iterations} 步上限)")
        elif reason == "cancelled":
            self._finalize(SessionStatus.CANCELLED)
        else:
            # budget:已停在 waiting_human 等人工;shutdown:状态留给重启恢复。
            # 两者都不从工厂摘除——后续决定要回到同一个对象上续跑。
            self._close_harness()

    def _finalize(self, status: SessionStatus, reply: str | None = None,
                  error: str | None = None) -> SessionResult:
        self._set_session_status(status)
        if status == SessionStatus.DONE:
            self.emit(ev.SESSION_ITERATION, {
                "iteration": self._mapper.steps_completed, "final": True,
            })
        self.emit(ev.SESSION_ENDED, {
            "status": status.value,
            "reply": reply[:2000] if reply else None,
            "error": error,
        })
        result = SessionResult(status=status, reply=reply, error=error)
        with self._cond:
            self._result = result
            self._state = {"done": "done", "failed": "failed", "cancelled": "cancelled"}[status.value]
            self._cond.notify_all()
        self._close_harness()
        self._on_release(self)
        return result

    def _resume_without_runtime(self, attention: dict, decision: str, answer: str | None) -> SessionResult:
        """没有活进程时的决定落地:新进程 resume_session(dsh 会修补被中断的轮次)+ 一条新输入。"""
        attention_type = attention["type"]
        if attention_type == "budget" and decision != "approve":
            return self._finalize(SessionStatus.FAILED, error="预算耗尽,人工选择终止")
        if attention_type == "approval" and decision == "approve":
            # 被中断的那次审批请求已随进程消失;续跑时同一操作会被再问一次,直接放行
            self._preapproved.add(str((attention.get("payload") or {}).get("tool") or ""))
        try:
            self._join_turn()
        except RuntimeError as exc:
            return self._finalize(SessionStatus.FAILED, error=str(exc))
        with self._cond:
            if self._state in _TERMINAL_STATES:
                return self._result or SessionResult(self._state_to_status(), error="已终态")
            self._state = "running"
            self._attention_id = None
            self._abort_reason = None   # 旧轮次已收尾,这是一次全新的执行尝试
            self._closed = False
            # 一次批准只买一段预算:翻倍后的额度再用超,闸门要接着问
            self._budget_hit = False
        return self._start(resume=True, text=self._decision_text(attention, decision, answer))

    def _wait(self) -> SessionResult:
        """池线程在这里等:状态离开 running 就返回(等待人工也算离开)。"""
        with self._cond:
            while self._state == "running":
                self._cond.wait(timeout=0.5)
            if self._state == "waiting_human":
                return SessionResult(SessionStatus.WAITING_HUMAN,
                                     attention_id=self._attention_id)
            return self._result or SessionResult(
                SessionStatus.FAILED, error=f"runtime 无结果结束({self._state})")

    def _join_turn(self) -> None:
        thread = self._turn_thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=30)
            if thread.is_alive():
                raise RuntimeError("上一轮次尚未结束,无法恢复会话")

    def _state_to_status(self) -> SessionStatus:
        return {"done": SessionStatus.DONE, "failed": SessionStatus.FAILED}.get(
            self._state, SessionStatus.CANCELLED)

    # —— 人工介入:审批(请求读取线程) ——
    def _request_loop(self) -> None:
        harness = self._harness
        if harness is None:
            return
        client = harness.client
        while True:
            try:
                request = client.next_request()
            except Exception:  # noqa: BLE001 — runtime 已关
                return
            if request.method != "approval/request":
                try:
                    client.respond_error(request.id, code=-32601, message="unsupported client request")
                except Exception:  # noqa: BLE001
                    return
                continue
            try:
                self._handle_approval(request)
            except Exception:  # noqa: BLE001
                logger.exception("approval handling failed for ticket %s", self.ticket.id)
                self._leave_waiting()

    def _handle_approval(self, request: Any) -> None:
        """approval/request = dsh 沙箱在问「这次越出工作区的操作放不放行」。"""
        payload = getattr(request, "payload", None) or {}
        tool = str(payload.get("toolName") or "")
        call_id = payload.get("callId")
        _, args = self._mapper.call_for(call_id)
        if self._is_closing():
            return  # runtime 已在关停:这次请求无处可送,也别留下一个没人能决定的 Attention
        if tool in self._preapproved:
            self._preapproved.discard(tool)
            self._respond(request.id, {"outcome": "allowed-once"})
            return
        if not self.worker.approval_targets:
            # 没开人工审批的工人:越界一律拒,不出工作区,也不打扰人
            self._respond(request.id, {"outcome": "rejected"})
            self.emit(ev.TOOL_RESULT, {
                "tool": tool, "ok": False, "denied": True,
                "result_preview": "越出工作区的操作已自动拒绝(该工人未开启人工审批)",
            })
            return
        if self._has_pending():
            self._respond(request.id, {"outcome": "rejected"})  # 铁律:一次最多一个 Attention
            return
        att = self.attention_repo.create(
            self.ticket.id, self.session_id, "approval",
            self._approval_payload(tool, args, call_id, payload.get("reason")),
        )
        self.emit(ev.ATTENTION_CREATED, {
            "attention_id": att["id"], "type": "approval", "tool": tool,
        })
        pending = self._register(att["id"])
        self._pause(att["id"])
        decision, _ = self._await_pending(pending)
        self._respond(request.id, {"outcome": _OUTCOMES.get(decision or "", "cancelled")})

    def _approval_payload(self, tool: str, args: Any, call_id: Any, reason: Any) -> dict:
        shown = preview_args(args)
        payload: dict[str, Any] = {
            "tool": tool, "args": shown, "worker": self.worker.name,
            "tool_call_id": call_id, "reason": reason,
            "decision_effect": "approve=授权延续并执行;reject=该操作终止(worker 可改道)",
        }
        # 审批预览:整文件写入给 unified diff(旧→新)
        if isinstance(args, dict) and isinstance(args.get("content"), str) and args.get("path"):
            try:
                payload["diff"] = unified_diff_for_write(
                    self.workspace_dir, str(args["path"]), args["content"],
                )[:8000]
            except Exception:  # noqa: BLE001 — 预览失败不挡审批
                pass
        return payload

    # —— 人工介入:提问(SDK 回调线程) ——
    def _on_user_question(self, request: Any, cancelled: threading.Event) -> dict:
        """ask_user_question 工具的应答方:把结构化问题转成 Attention,等人工回答。"""
        try:
            return self._ask_human(request, cancelled)
        except Exception:  # noqa: BLE001 — 回调里抛异常会变成协议错误
            logger.exception("user question handling failed for ticket %s", self.ticket.id)
            self._leave_waiting()
            return {"cancelled": True}

    def _ask_human(self, request: Any, cancelled: threading.Event) -> dict:
        questions = [q for q in (getattr(request, "questions", None) or []) if isinstance(q, dict)]
        if not questions or self._has_pending() or self._is_closing():
            return {"cancelled": True}
        payload = {
            "question": str(questions[0].get("question") or ""),
            "questions": [{
                "id": q.get("id"), "question": q.get("question"),
                "header": q.get("header"),
                "options": [o.get("label") for o in (q.get("options") or []) if isinstance(o, dict)],
            } for q in questions],
            "worker": self.worker.name,
            "decision_effect": "answer = 回答后 worker 继续执行",
        }
        att = self.attention_repo.create(self.ticket.id, self.session_id, "question", payload)
        self.emit(ev.ATTENTION_CREATED, {
            "attention_id": att["id"], "type": "question", "question": payload["question"],
        })
        pending = self._register(att["id"])
        self._pause(att["id"])
        decision, answer = self._await_pending(pending, cancelled)
        if decision in (None, "reject", "revoked"):
            return {"cancelled": True}
        text = answer or ""
        self.append_message("user", f"【人工回答】{text}")
        return answer_for_questions(questions, text)

    # —— 状态与收尾 ——
    def _task_message(self) -> str:
        # 首行固定为标签:Session.run 会把以 / 开头的输入当原生命令路由
        parts = [f"【工单任务】\n{self.ticket.task}"]
        scope = self.ticket.mandate.scope if self.ticket.mandate else None
        if scope:
            parts.append(f"【授权范围】{scope}(越界操作视为失败)")
        return "\n".join(parts)

    @staticmethod
    def _decision_text(attention: dict, decision: str, answer: str | None) -> str:
        attention_type = attention["type"]
        if attention_type == "budget":
            return "【人工决定】预算已追加,请继续完成工单任务。"
        if attention_type == "question":
            return f"【人工回答】{answer or '(空)'}"
        tool = (attention.get("payload") or {}).get("tool")
        if decision == "approve":
            return (f"【人工决定】此前请求的操作({tool})已获人工批准,"
                    "请继续执行并完成工单任务。")
        return (f"【人工决定】此前请求的操作({tool})已被人工拒绝:"
                "该操作授权终止,请改道或汇报结束。")

    def _has_pending(self) -> bool:
        with self._cond:
            return bool(self._pending)

    def _is_closing(self) -> bool:
        with self._cond:
            return self._closed

    def _register(self, attention_id: str) -> _Pending:
        pending = _Pending(attention_id)
        with self._cond:
            self._pending[attention_id] = pending
        return pending

    def _await_pending(self, pending: _Pending, cancelled: threading.Event | None = None
                        ) -> tuple[str | None, str | None]:
        # runtime 一旦开始关停(撤权/止损/关停),决定就无处可送,不必再等
        with self._cond:
            while pending.decision is None and not pending.cancelled and not self._closed:
                if cancelled is not None and cancelled.is_set():
                    break
                self._cond.wait(timeout=0.25)
            decided = (pending.decision, pending.answer)
            self._pending.pop(pending.attention_id, None)
        return decided

    def _pause(self, attention_id: str) -> None:
        """暂停等人:先落库再切状态(池线程醒来时,库里的状态已经是等待人工)。"""
        self.session_repo.cas_status(self.session_id, SessionStatus.RUNNING,
                                     SessionStatus.WAITING_HUMAN)
        with self._cond:
            if self._state == "running":
                self._state = "waiting_human"
                self._attention_id = attention_id
                self._cond.notify_all()

    def _leave_waiting(self) -> None:
        with self._cond:
            if self._state == "waiting_human":
                self._state = "running"
                self._attention_id = None
                self._cond.notify_all()

    def _set_session_status(self, status: SessionStatus) -> None:
        if not self.session_repo.cas_status(self.session_id, SessionStatus.RUNNING, status):
            if status.value in _TERMINAL_STATES:  # 从 waiting_human 直接撤权
                self.session_repo.cas_status(self.session_id, SessionStatus.WAITING_HUMAN, status)

    def _respond(self, request_id: Any, result: dict) -> None:
        harness = self._harness
        if harness is None:
            return
        try:
            harness.client.respond(request_id, result)
        except Exception:  # noqa: BLE001 — runtime 已关(撤权/止损),决定无处可送
            pass

    def _close_harness(self) -> None:
        with self._close_lock:
            harness, self._harness = self._harness, None
        if harness is None:
            return
        try:
            harness.close()
        except Exception:  # noqa: BLE001
            logger.warning("dsh runtime close failed for ticket %s", self.ticket.id, exc_info=True)
