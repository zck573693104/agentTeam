"""dsh 通知 → AgentTeam 事件 / transcript 投影 / 用量(纯映射,不起进程)。

wire 形状(0.3.0rc2):
- session.event   payload = {sessionId, event: {type, seq, time, data}}
- subagent.started / subagent.finished   payload = {parentSessionId, childSessionId, …}

Session.run 的回调收到的是整棵会话树的通知:根会话 + 经 subagent 生命周期边发现的
后代会话。根会话的事件投影成 transcript;后代会话只把用量记到工单账上。

transcript 是 dsh 会话存储的**只读投影**,给控制台和复盘用;真相在 dsh 那边。
"""
from __future__ import annotations

import json
from typing import Any, Protocol

from agentteam.v2.domain import events as ev


class RunSink(Protocol):
    """映射结果的落点(TicketRuntime 实现;闸门回调也在这一层)。"""

    def emit(self, event_type: str, payload: dict) -> None: ...

    def append_message(
        self, role: str, content: str = "", tool_calls: list[dict] | None = None,
        tool_call_id: str | None = None,
    ) -> None: ...

    def add_tokens(self, tokens_in: int, tokens_out: int) -> None: ...
    def set_iterations(self, iterations: int) -> None: ...
    def on_usage(self) -> None: ...
    def on_step_starting(self, completed_steps: int) -> None: ...


def text_of(content: Any) -> str:
    """content 块数组(或裸字符串)→ 纯文本;thinking / tool-call 块不计入。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            str(b.get("text") or "") for b in content
            if isinstance(b, dict) and b.get("type") == "text"
        )
    return "" if content is None else str(content)


def parse_args(raw: Any) -> Any:
    """工具入参:模型给的原始 JSON 串 → dict;解析不了就留截断的原文。"""
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError:
            return raw[:300]
    return raw


def preview_args(args: Any, limit: int = 300) -> dict:
    """事件流里的参数预览(长文本截断,防事件表膨胀)。"""
    if not isinstance(args, dict):
        return {"raw": str(args)[:limit]}
    out: dict[str, Any] = {}
    for k, v in args.items():
        s = v if isinstance(v, (int, float, bool)) else str(v)
        if isinstance(s, str) and len(s) > limit:
            s = s[:limit] + "…"
        out[k] = s
    try:
        json.dumps(out, ensure_ascii=False)
    except (TypeError, ValueError):
        return {"raw": str(args)[:limit]}
    return out


def usage_tokens(usage: Any) -> tuple[int, int]:
    """dsh TokenUsage → (输入, 输出)。inputTokens 只含未命中缓存的输入,计费口径要加缓存读写。"""
    if not isinstance(usage, dict):
        return 0, 0
    tokens_in = (
        int(usage.get("inputTokens") or 0)
        + int(usage.get("cacheReadTokens") or 0)
        + int(usage.get("cacheWriteTokens") or 0)
    )
    return tokens_in, int(usage.get("outputTokens") or 0)


class EventMapper:
    """一个 dsh Session 的通知处理器(在 Session.run 的调用线程上被回调)。"""

    def __init__(self, *, session_id: str, worker_name: str, sink: RunSink) -> None:
        self.session_id = session_id
        self.worker_name = worker_name
        self.sink = sink
        self.calls: dict[str, tuple[str, Any]] = {}   # callId → (工具名, 入参)
        self.steps_completed = 0
        self.tokens_in = 0
        self.tokens_out = 0
        self.last_finish: str | None = None          # 最近一次 turn/end 的 reason.kind
        self.last_error: str | None = None

    def call_for(self, call_id: str | None) -> tuple[str, Any]:
        return self.calls.get(call_id or "", ("", {}))

    def reset_turn(self) -> None:
        """新的一轮开始:轮次结论清零(calls / 步数 / 用量是会话累计,保留)。"""
        self.last_finish = None
        self.last_error = None

    def handle(self, notification: Any) -> None:
        method = getattr(notification, "method", None)
        payload = getattr(notification, "payload", None) or {}
        if method == "session.event":
            event = payload.get("event") or {}
            if payload.get("sessionId") != self.session_id:
                # 子 agent(后代会话)的事件不进根 transcript,但用量记在工单账上:
                # SDK 会把整棵会话树的通知都送到这里,预算闸门得管得住子 agent 的花销
                if event.get("type") == "assistant/message":
                    self._account((event.get("data") or {}).get("usage"))
                return
            self._event(event.get("type"), event.get("data") or {})
        elif method == "subagent.started":
            self.sink.emit(ev.SUBAGENT_STARTED, {
                "child_session_id": payload.get("childSessionId"),
                "parent_session_id": payload.get("parentSessionId"),
            })
        elif method == "subagent.finished":
            self.sink.emit(ev.SUBAGENT_FINISHED, {
                "child_session_id": payload.get("childSessionId"),
                "status": payload.get("status"), "stop_reason": payload.get("stopReason"),
                "reply_preview": str(payload.get("lastAssistantMessage") or "")[:400],
            })

    # —— 内部 ——
    def _event(self, event_type: str | None, data: dict) -> None:
        if event_type == "assistant/message":
            content = (data.get("message") or {}).get("content")
            text = text_of(content)
            calls = [
                {"name": b.get("name") or "", "args": parse_args(b.get("arguments")),
                 "id": b.get("id") or ""}
                for b in (content if isinstance(content, list) else [])
                if isinstance(b, dict) and b.get("type") == "tool-call"
            ]
            if text or calls:
                self.sink.append_message("assistant", text, tool_calls=calls or None)
            self._account(data.get("usage"))
        elif event_type == "tool/call":
            call_id = data.get("callId") or ""
            name = data.get("name") or ""
            args = parse_args(data.get("arguments"))
            self.calls[call_id] = (name, args)
            self.sink.emit(ev.TOOL_CALLED, {
                "tool": name, "args": preview_args(args), "worker": self.worker_name,
            })
        elif event_type == "tool/result":
            message = data.get("message") or {}
            call_id = message.get("toolCallId") or ""
            name, _ = self.call_for(call_id)
            text = text_of(message.get("content"))
            failed = bool(message.get("isError") or data.get("error"))
            self.sink.append_message("tool", text, tool_call_id=call_id)
            self.sink.emit(ev.TOOL_RESULT, {
                "tool": name, "ok": not failed, "result_preview": text[:400],
            })
        elif event_type == "step/end":
            self.steps_completed += 1
            self.sink.set_iterations(self.steps_completed)
            self.sink.emit(ev.SESSION_ITERATION, {"iteration": self.steps_completed})
        elif event_type == "step/start":
            self.sink.on_step_starting(self.steps_completed)
        elif event_type == "turn/end":
            reason = data.get("reason")
            self.last_finish = reason.get("kind") if isinstance(reason, dict) else None
            error = reason.get("error") if isinstance(reason, dict) else None
            if isinstance(error, dict) and error.get("message"):
                self.last_error = str(error["message"])[:500]
        elif event_type == "approval/decided":
            _, args = self.call_for(data.get("callId"))
            self.sink.emit(ev.APPROVAL_DECIDED, {
                "tool": data.get("toolName") or "",
                "outcome": data.get("outcome"),
                "args": preview_args(args),
            })
        elif event_type == "compaction/end":
            self.sink.emit(ev.SESSION_ITERATION, {"compacted": True})

    def _account(self, usage: Any) -> None:
        """一次模型调用的用量入账(本会话与子 agent 都走这里),随后过预算闸门。"""
        tokens_in, tokens_out = usage_tokens(usage)
        if tokens_in or tokens_out:
            self.tokens_in += tokens_in
            self.tokens_out += tokens_out
            self.sink.add_tokens(tokens_in, tokens_out)
            self.sink.on_usage()  # A1 预算闸门:每个模型步之后
