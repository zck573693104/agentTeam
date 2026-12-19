"""假的 deepseek_harness 模块:按真实 wire 形状脚本化,驱动真实的 TicketRuntime。

只实现 TicketRuntime 用到的那部分 SDK 表面(DeepSeekHarness / Session.run /
client.next_request / respond …)。通知的方法名与 payload 结构对齐 0.3.0rc2,
所以事件映射、线程协调、审批 / 提问 / 撤权这些真实代码路径都能被测到。

脚本按 dsh session id 保存,跨「进程」存活 —— 重启恢复走 resume_session 时接着往下跑。

    fake = FakeSDK()
    fake.set_script(use("write", {"path": "a.txt", "content": "hi"}), say("已写入"))
    v2 = make_v2(fake_dsh=fake)
"""
from __future__ import annotations

import json
import threading
import uuid
from collections import deque
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, Callable


class TransportClosedError(Exception):
    """runtime 子进程退出或关闭了 stdout(与真实 SDK 同名同义)。"""


@dataclass
class Notification:
    method: str
    payload: dict


@dataclass
class IncomingRequest:
    id: str
    method: str
    payload: dict


@dataclass
class UserQuestionRequest:
    request_id: str
    session_id: str
    questions: list


@dataclass
class RunResult:
    session_id: str
    final_response: str
    finish_reason: str | None
    events: list
    notifications: list


class DeepSeekHarnessConfig:
    """真实 SDK 是 slots dataclass;这里只需要能存关键字参数。"""

    def __init__(self, **kwargs: Any) -> None:
        for key in ("dsh_home", "cwd", "provider", "model", "profile"):
            if key not in kwargs:
                raise TypeError(f"DeepSeekHarnessConfig missing {key!r}")
        self.__dict__.update(kwargs)


# —— 脚本步骤 ——
@dataclass
class Step:
    kind: str                          # say | use | escalate | ask | fail | call
    data: dict = field(default_factory=dict)


def say(text: str, usage: tuple[int, int] | None = None) -> Step:
    """模型给出最终文本,本轮结束(completed)。usage = (输入 token, 输出 token)。"""
    return Step("say", {"text": text, "usage": usage})


def use(tool: str, args: dict | None = None, result: str = "ok",
        effect: Callable[[Path], str] | None = None, error: bool = False) -> Step:
    """调一个免审批的工具(工作区内)。effect(workspace) 可模拟副作用;error = 工具报错。"""
    return Step("use", {"tool": tool, "args": args or {}, "result": result,
                        "effect": effect, "error": error})


def escalate(tool: str, args: dict | None = None, result: str = "done",
             effect: Callable[[Path], str] | None = None) -> Step:
    """越出工作区的工具调用:触发 approval/request,等到 respond 才继续。"""
    return Step("escalate", {"tool": tool, "args": args or {}, "result": result, "effect": effect})


def ask(question: str, options: tuple[str, ...] = ()) -> Step:
    """调 ask_user_question(走 SDK 的 on_user_question 回调)。"""
    return Step("ask", {"question": question, "options": list(options)})


def fail(message: str, code: str = "provider_error") -> Step:
    """本轮以 error 结束(模型调用失败)。"""
    return Step("fail", {"message": message, "code": code})


def call(fn: Callable[["FakeSession"], Any]) -> Step:
    """在轮次线程上执行任意函数(Barrier / 等待关停等)。"""
    return Step("call", {"fn": fn})


class Script:
    def __init__(self, steps: list[Step]) -> None:
        self.steps = list(steps)
        self.cursor = 0

    def next(self) -> Step | None:
        if self.cursor >= len(self.steps):
            return None
        step = self.steps[self.cursor]
        self.cursor += 1
        return step


# —— runtime 替身 ——
class FakeClient:
    """HarnessClient 的替身:请求队列 + 应答槽 + 关停信号。"""

    def __init__(self, harness: "FakeHarness") -> None:
        self.harness = harness
        self._lock = threading.Lock()
        self._requests: deque[IncomingRequest] = deque()
        self._wakeup = threading.Event()
        self._responses: dict[Any, list[Any]] = {}
        self._response_events: dict[Any, threading.Event] = {}
        self._cancelled: list[threading.Event] = []
        self.closed = False
        self.closed_event = threading.Event()

    # —— 关停(= 关进程):所有在等的人一律收到 TransportClosedError ——
    def close(self) -> None:
        with self._lock:
            if self.closed:
                return
            self.closed = True
        self.closed_event.set()
        for event in self._cancelled:
            event.set()
        self._wakeup.set()

    def track_cancel(self, event: threading.Event) -> None:
        with self._lock:
            self._cancelled.append(event)
        if self.closed:
            event.set()

    # —— server → client 请求(approval/request) ——
    def open_request(self, request: IncomingRequest) -> None:
        """登记应答槽并投递请求(先登记后投递:读取线程抢先应答也不会扑空)。"""
        with self._lock:
            self._responses[request.id] = []
            self._response_events[request.id] = threading.Event()
            self._requests.append(request)
        self._wakeup.set()

    def next_request(self) -> IncomingRequest:
        while True:
            with self._lock:
                if self._requests:
                    return self._requests.popleft()
                if self.closed:
                    raise TransportClosedError("DeepSeek Harness runtime closed")
            self._wakeup.wait(timeout=0.05)

    def respond(self, request_id: Any, result: Any) -> None:
        with self._lock:
            slot = self._responses.get(request_id)
            if slot is None:
                raise TransportClosedError("runtime is not running")
            slot.append(result)
            self._response_events[request_id].set()
            self.harness.sdk.responded.append((request_id, result))

    def respond_error(self, request_id: Any, *, code: int, message: str, data: Any = None) -> None:
        self.respond(request_id, {"error": code, "message": message})

    def await_response(self, request_id: Any) -> Any:
        """轮次线程在工具执行中间等审批结果;关停即抛。"""
        with self._lock:
            slot = self._responses[request_id]
            event = self._response_events[request_id]
        while not slot:
            if self.closed:
                raise TransportClosedError("DeepSeek Harness runtime closed")
            event.wait(timeout=0.02)
        return slot[0]


class FakeSession:
    """Session 的替身:按脚本发通知,阻塞点与真实 runtime 一致。"""

    def __init__(self, harness: "FakeHarness", session_id: str) -> None:
        self.harness = harness
        self.id = session_id
        self._turn = 0

    def run(self, input: str | list, *, on_notification=None, time_zone: str | None = None) -> RunResult:
        client = self.harness.client
        script = self.harness.sdk.script_for(self.id)
        self.harness.inputs.append(input)  # 断言「模型实际收到了什么」用
        events: list[dict] = []
        notifications: list[Notification] = []
        final, finish = "", None

        def emit(method: str, payload: dict) -> None:
            nonlocal notifications
            notification = Notification(method, payload)
            notifications.append(notification)
            if method == "session.event":
                events.append(payload["event"])
            if on_notification is not None:
                on_notification(notification)
            if client.closed:
                raise TransportClosedError("DeepSeek Harness runtime closed")

        def event(event_type: str, data: dict) -> None:
            emit("session.event", {"sessionId": self.id,
                                   "event": {"type": event_type, "data": data}})

        def assistant(content: list[dict], usage: dict | None = None) -> None:
            data: dict[str, Any] = {"turn": self._turn, "step": step_no,
                                    "message": {"id": uuid.uuid4().hex, "role": "assistant",
                                                "content": content, "source": {"kind": "model"}}}
            if usage:
                data["usage"] = usage
            event("assistant/message", data)

        self._turn += 1
        step_no = 0
        emit("session.status", {"sessionId": self.id, "status": "running"})
        event("turn/start", {"turn": self._turn})
        while True:
            step = script.next() or say("(脚本已耗尽)")
            step_no += 1
            event("step/start", {"turn": self._turn, "step": step_no})
            if step.kind == "say":
                usage = step.data["usage"]
                assistant([{"type": "text", "text": step.data["text"]}],
                          {"inputTokens": usage[0], "outputTokens": usage[1]} if usage else None)
                event("step/end", {"turn": self._turn, "step": step_no})
                final, finish = step.data["text"], "completed"
                event("turn/end", {"turn": self._turn, "reason": {"kind": "completed"}})
                break
            if step.kind == "fail":
                assistant([])
                event("step/end", {"turn": self._turn, "step": step_no})
                finish = "error"
                event("turn/end", {"turn": self._turn, "reason": {
                    "kind": "error",
                    "error": {"message": step.data["message"], "code": step.data["code"]},
                }})
                break
            if step.kind == "call":
                step.data["fn"](self)
            elif step.kind == "ask":
                self._ask(step, assistant, event)
            else:
                self._tool(step, assistant, event, client)
            event("step/end", {"turn": self._turn, "step": step_no})
        emit("session.status", {"sessionId": self.id, "status": "idle"})
        return RunResult(self.id, final, finish, events, notifications)

    # —— 工具调用(免审批 use / 越界 escalate) ——
    def _tool(self, step: Step, assistant: Callable, event: Callable, client: FakeClient) -> None:
        tool, args = step.data["tool"], step.data["args"]
        call_id = f"call-{uuid.uuid4().hex[:10]}"
        assistant([{"type": "tool-call", "id": call_id, "name": tool, "arguments": args}])
        event("tool/call", {"turn": self._turn, "callId": call_id, "name": tool,
                            "arguments": json.dumps(args, ensure_ascii=False)})
        is_error, result = step.data.get("error", False), step.data["result"]
        if step.kind == "escalate":
            event("approval/asked", {"id": call_id, "toolName": tool, "callId": call_id,
                                     "reason": "sandbox escalation requested"})
            request = IncomingRequest(id=f"req-{call_id}", method="approval/request", payload={
                "sessionId": self.id, "toolName": tool, "callId": call_id,
                "reason": "operation outside the workspace",
            })
            # 等读取线程把请求取走并应答;人工决定经由 TicketRuntime 落到 respond 上
            client.open_request(request)
            outcome = client.await_response(request.id)
            event("approval/decided", {"id": call_id, "callId": call_id, "toolName": tool,
                                       "outcome": outcome.get("outcome")})
            if outcome.get("outcome") == "allowed-once":
                pass
            else:
                is_error, result = True, f"操作未获批准({outcome.get('outcome')}): {tool}"
        effect = step.data["effect"]
        if not is_error and effect is not None:
            result = effect(Path(self.harness.config.cwd))
        event("tool/result", {"turn": self._turn, "message": {
            "id": uuid.uuid4().hex, "role": "tool", "content": result, "toolCallId": call_id,
            "isError": is_error,
        }})

    def _ask(self, step: Step, assistant: Callable, event: Callable) -> None:
        call_id = f"call-{uuid.uuid4().hex[:10]}"
        question = {"id": "q1", "question": step.data["question"], "header": "确认",
                    "options": [{"label": label, "description": ""} for label in step.data["options"]]}
        assistant([{"type": "tool-call", "id": call_id, "name": "ask_user_question",
                    "arguments": {"questions": [question]}}])
        event("tool/call", {"turn": self._turn, "callId": call_id, "name": "ask_user_question",
                            "arguments": json.dumps({"questions": [question]}, ensure_ascii=False)})
        handler = self.harness.config.__dict__.get("on_user_question")
        answer: Any = {"cancelled": True}
        if handler is not None:
            cancelled = threading.Event()
            self.harness.client.track_cancel(cancelled)
            box: list[Any] = []
            request = UserQuestionRequest(f"req-{call_id}", self.id, [question])
            threading.Thread(target=lambda: box.append(handler(request, cancelled)),
                             daemon=True, name="fake-user-question").start()
            while not box and not cancelled.is_set():
                cancelled.wait(timeout=0.02)
            if box:
                answer = box[0]
        self.harness.sdk.question_answers.append(answer)
        is_error = not (isinstance(answer, dict) and answer.get("answers"))
        event("tool/result", {"turn": self._turn, "message": {
            "id": uuid.uuid4().hex, "role": "tool",
            "content": json.dumps(answer, ensure_ascii=False), "toolCallId": call_id,
            "isError": is_error,
        }})


class FakeHarness:
    """DeepSeekHarness 的替身:一个实例 = 一个「进程」。"""

    def __init__(self, config: DeepSeekHarnessConfig, *, sdk: "FakeSDK") -> None:
        self.config = config
        self.sdk = sdk
        self.client = FakeClient(self)
        self._initialized = False
        self.inputs: list[str | list] = []                  # 各 session 收到的输入,按轮次顺序
        sdk.harnesses.append(self)

    def start(self) -> None:
        self._initialized = True

    def close(self) -> None:
        self.client.close()

    def start_session(self, session_id: str | None = None) -> FakeSession:
        self.start()
        return FakeSession(self, session_id or f"session-{uuid.uuid4().hex}")

    def resume_session(self, session_id: str, options: dict | None = None) -> FakeSession:
        self.start()
        self.sdk.resumed.append(session_id)
        return FakeSession(self, session_id)

    def run(self, input: str | list, *, session_id: str | None = None,
            on_notification=None, time_zone: str | None = None) -> RunResult:
        """一步到位的便捷入口(研判用):开 session 并跑一轮。"""
        return self.start_session(session_id).run(
            input, on_notification=on_notification, time_zone=time_zone)


class FakeSDK:
    """冒充 deepseek_harness 模块:RuntimeFactory(config, sdk=FakeSDK()) 即可注入。"""

    def __init__(self) -> None:
        self.TransportClosedError = TransportClosedError
        self.Notification = Notification
        self.IncomingRequest = IncomingRequest
        self.RunResult = RunResult
        self.UserQuestionRequest = UserQuestionRequest
        self.DeepSeekHarnessConfig = DeepSeekHarnessConfig
        self.DeepSeekHarness = partial(FakeHarness, sdk=self)
        self.queue: deque[Script] = deque()
        self.scripts: dict[str, Script] = {}
        self.harnesses: list[FakeHarness] = []
        self.resumed: list[str] = []                      # 走过 resume_session 的 session id
        self.responded: list[tuple[Any, Any]] = []        # 审批应答记录
        self.question_answers: list[Any] = []             # ask_user_question 收到的应答
        self._lock = threading.Lock()

    def set_script(self, *steps: Step) -> None:
        """清空队列,为接下来创建的第一个 dsh session 排脚本。"""
        with self._lock:
            self.queue = deque([Script(list(steps))])

    def add_script(self, *steps: Step) -> None:
        """追加一段脚本;多张工单按各自 dsh session 的创建顺序依次消费。"""
        with self._lock:
            self.queue.append(Script(list(steps)))

    def script_for(self, session_id: str) -> Script:
        with self._lock:
            if session_id not in self.scripts:
                self.scripts[session_id] = (self.queue.popleft() if self.queue
                                            else Script([say("done")]))
            return self.scripts[session_id]
