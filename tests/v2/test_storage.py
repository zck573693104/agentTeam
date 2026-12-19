"""v2 存储层测试:schema 幂等 / CAS 状态机 / transcript 投影。"""
from __future__ import annotations

from agentteam.v2.domain import events as ev
from agentteam.v2.domain.events import SessionStatus, TicketStatus
from agentteam.v2.domain.mandate import Mandate, policy_version_for_pool
from agentteam.v2.domain.ticket import Ticket
from agentteam.v2.domain.worker import WorkerDef
from agentteam.v2.storage.db import init_db
from agentteam.v2.storage.tickets import SessionRepo, TicketRepo
from agentteam.v2.storage.workers import WorkerRepo
from tests.dsh.fake_sdk import Notification


def test_init_db_idempotent(tmp_path):
    db = str(tmp_path / "a.db")
    conn1 = init_db(db)
    v1 = conn1.execute("PRAGMA user_version").fetchone()[0]
    conn1.close()
    conn2 = init_db(db)
    v2 = conn2.execute("PRAGMA user_version").fetchone()[0]
    conn2.close()
    assert v1 == v2 == 5  # v5 迁移: max_iterations 量纲随执行层换成 dsh 而变


def test_migration_v5_bumps_legacy_max_iterations(tmp_path):
    """存量工人的步数上限 < 30(旧 ReAct 量纲的默认与预置)一次性抬到 100;
    0(不限)与 >= 30 的取值不动;只走一次,之后人工调小不再被改。"""
    db = str(tmp_path / "a.db")
    conn = init_db(db)
    repo = WorkerRepo(conn)
    for name, limit in (("old-default", 10), ("old-preset", 5),
                        ("unlimited", 0), ("explicit", 50)):
        repo.upsert(WorkerDef(name=name, max_iterations=limit))
    conn.execute("PRAGMA user_version = 4")  # 退回 v4,重放 v5
    conn.close()
    conn = init_db(db)
    limits = {w.name: w.max_iterations for w in WorkerRepo(conn).list_all()}
    assert limits == {"old-default": 100, "old-preset": 100, "unlimited": 0, "explicit": 50}
    WorkerRepo(conn).upsert(WorkerDef(name="old-default", max_iterations=20))
    conn.close()
    conn = init_db(db)
    assert WorkerRepo(conn).get("old-default").max_iterations == 20
    conn.close()


def test_worker_repo_roundtrip(tmp_path):
    conn = init_db(str(tmp_path / "a.db"))
    repo = WorkerRepo(conn)
    route = {"provider": "deepseek-official", "model": "deepseek-v4-flash"}
    w = WorkerDef(name="coder", system_prompt="写代码", model=route,
                  tools=["search_web"], skills=["dev-delivery"], approval_targets=["*"],
                  max_iterations=12)
    repo.upsert(w)
    got = repo.get("coder")
    assert got.name == "coder"
    assert got.model == route  # dsh 路由 dict 原样往返
    assert got.approval_targets == ["*"]
    # 存量数据里的 ModelRef 形状(qwen/openai/...)是自维护执行层的路由 → 读入归一为部署默认
    repo.upsert(WorkerDef(name="legacy", model={"provider": "qwen", "name": "qwen-max"}))
    assert WorkerRepo(conn).get("legacy").model is None
    # upsert 更新
    w2 = WorkerDef(name="coder", system_prompt="改代码")
    repo.upsert(w2)
    assert repo.get("coder").system_prompt == "改代码"
    assert repo.get("coder").tools == []
    assert repo.delete("coder")
    assert repo.get("coder") is None
    conn.close()


def test_ticket_cas_status(tmp_path):
    conn = init_db(str(tmp_path / "a.db"))
    repo = TicketRepo(conn)
    t = Ticket(id="t1", title="x", task="y", status=TicketStatus.PENDING,
               mandate=Mandate(basis="explicit", policy_version="abc"))
    repo.create(t)
    # 错误的期望状态 → False
    assert repo.cas_status("t1", TicketStatus.RUNNING, TicketStatus.RUNNING) is False
    # pending → running
    assert repo.cas_status("t1", TicketStatus.PENDING, TicketStatus.RUNNING) is True
    # running → done(终态,写 ended_at + result)
    assert repo.cas_status("t1", TicketStatus.RUNNING, TicketStatus.DONE, result="ok") is True
    got = repo.get("t1")
    assert got.status == TicketStatus.DONE
    assert got.result == "ok"
    assert got.ended_at is not None
    assert got.mandate.policy_version == "abc"
    conn.close()


class _RecordingSink:
    """记录型 RunSink:收集 EventMapper 投影出的事件 / transcript 行 / 用量 / 步数。"""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []
        self.messages: list[dict] = []
        self.tokens: list[tuple[int, int]] = []
        self.iterations: list[int] = []
        self.usage_checks = 0
        self.step_checks: list[int] = []

    def emit(self, event_type, payload):
        self.events.append((event_type, payload))

    def append_message(self, role, content="", tool_calls=None, tool_call_id=None):
        self.messages.append({"role": role, "content": content,
                              "tool_calls": tool_calls, "tool_call_id": tool_call_id})

    def add_tokens(self, tokens_in, tokens_out):
        self.tokens.append((tokens_in, tokens_out))

    def set_iterations(self, n):
        self.iterations.append(n)

    def on_usage(self):
        self.usage_checks += 1

    def on_step_starting(self, completed_steps):
        self.step_checks.append(completed_steps)


def test_event_mapper_transcript_projection():
    """dsh wire 通知 → transcript 行 / 事件 / 用量 / 步数(transcript 是 dsh 会话的只读投影)。"""
    from agentteam.v2.kernel.dsh.mapper import EventMapper

    sid = "sess-root"
    sink = _RecordingSink()
    mapper = EventMapper(session_id=sid, worker_name="coder", sink=sink)

    def event(event_type: str, data: dict, session_id: str = sid) -> Notification:
        return Notification("session.event", {
            "sessionId": session_id, "event": {"type": event_type, "data": data},
        })

    def counts() -> tuple:
        """sink 的全部计数快照(验证「某条通知什么都没产生」)。"""
        return (len(sink.messages), len(sink.events), len(sink.tokens), sink.usage_checks,
                len(sink.iterations), len(sink.step_checks))

    mapper.handle(event("step/start", {"turn": 1, "step": 1}))
    # 模型步:文本 + 工具调用 + 用量(inputTokens 只含未命中缓存的输入)
    mapper.handle(event("assistant/message", {
        "turn": 1, "step": 1,
        "message": {"id": "m1", "role": "assistant", "content": [
            {"type": "text", "text": "hi"},
            {"type": "tool-call", "id": "c1", "name": "write", "arguments": {"path": "a.txt"}},
        ]},
        "usage": {"inputTokens": 10, "outputTokens": 5,
                  "cacheReadTokens": 3, "cacheWriteTokens": 2},
    }))
    mapper.handle(event("tool/call", {"turn": 1, "callId": "c1", "name": "write",
                                      "arguments": "{\"path\": \"a.txt\"}"}))
    mapper.handle(event("tool/result", {"turn": 1, "message": {
        "id": "m2", "role": "tool", "content": "ok", "toolCallId": "c1", "isError": False,
    }}))
    mapper.handle(event("step/end", {"turn": 1, "step": 1}))
    mapper.handle(event("turn/end", {"turn": 1, "reason": {"kind": "completed"}}))
    # dsh 自己做的上下文压缩:投影不删行,只在时间线上记一笔
    mapper.handle(event("compaction/end", {}))
    assert (ev.SESSION_ITERATION, {"compacted": True}) in sink.events
    assert len(sink.messages) == 2
    # 子 agent 会话的事件:不进根 transcript、不产生事件、不计步数;
    # 但用量记在工单账上(SDK 把整棵会话树的通知都送过来,预算闸门要管得住它)
    before = counts()
    mapper.handle(event("assistant/message", {
        "turn": 1, "message": {"content": [{"type": "text", "text": "child"}]},
        "usage": {"inputTokens": 100, "outputTokens": 100},
    }, session_id="sess-child"))
    mapper.handle(event("tool/call", {"callId": "c9", "name": "rm", "arguments": "{}"},
                        session_id="sess-child"))

    # transcript:assistant 行带 tool_calls,tool 行带 tool_call_id
    assert [m["role"] for m in sink.messages] == ["assistant", "tool"]
    assert sink.messages[0]["content"] == "hi"
    assert sink.messages[0]["tool_call_id"] is None
    assert sink.messages[0]["tool_calls"] == [
        {"name": "write", "args": {"path": "a.txt"}, "id": "c1"},
    ]
    assert sink.messages[1] == {"role": "tool", "content": "ok", "tool_calls": None,
                                "tool_call_id": "c1"}
    # 用量:根会话输入 = inputTokens + cacheRead + cacheWrite = 15;子 agent 的另记一笔
    assert sink.tokens == [(15, 5), (100, 100)]
    assert sink.usage_checks == 2  # A1 预算闸门挂在每个模型步之后(含子 agent 的)
    # 事件:工具轨迹 + 步数(step/start 只走闸门回调,turn/end 不发事件)
    assert {t for t, _ in sink.events} == {ev.TOOL_CALLED, ev.TOOL_RESULT, ev.SESSION_ITERATION}
    assert (ev.TOOL_CALLED, {"tool": "write", "args": {"path": "a.txt"}, "worker": "coder"}) \
        in sink.events
    assert (ev.TOOL_RESULT, {"tool": "write", "ok": True, "result_preview": "ok"}) in sink.events
    assert (ev.SESSION_ITERATION, {"iteration": 1}) in sink.events
    assert sink.step_checks == [0]
    assert sink.iterations == [1]
    assert mapper.last_finish == "completed"
    assert mapper.last_error is None
    # 子会话事件除用量外什么都没产生:行数、事件、步数与原先一致
    after = counts()
    assert (after[0], after[1], after[4], after[5]) == (before[0], before[1], before[4], before[5])
    assert "c9" not in mapper.calls


def test_session_repo(tmp_path):
    conn = init_db(str(tmp_path / "a.db"))
    repo = SessionRepo(conn)
    repo.create("s1", "t1", "coder", "ws/t1", 100, {"provider": "deepseek-official", "model": "deepseek-v4-flash"})
    assert repo.get("s1")["status"] == "running"
    assert repo.cas_status("s1", SessionStatus.RUNNING, SessionStatus.DONE)
    assert repo.list_running() == []
    repo.create("s2", "t1", "coder", "ws/t1", 10, None)
    assert len(repo.list_for_ticket("t1")) == 2
    conn.close()


def test_policy_version_changes_with_pool():
    a = [{"name": "coder", "system_prompt": "x"}]
    b = [{"name": "coder", "system_prompt": "y"}]
    assert policy_version_for_pool(a) != policy_version_for_pool(b)
    assert policy_version_for_pool(a) == policy_version_for_pool(list(a))


def test_event_repo_replay(tmp_path):
    from agentteam.v2.storage.events import EventRepo
    conn = init_db(str(tmp_path / "a.db"))
    repo = EventRepo(conn)
    e1 = repo.insert("t1", "ticket_created", payload={"a": 1})
    e2 = repo.insert("t1", "session_started", actor="coder", session_id="s1")
    repo.insert("t2", "ticket_created")
    assert repo.latest_event_id("t1") == e2["id"]
    after = repo.list_after("t1", after_id=e1["id"])
    assert [e["type"] for e in after] == ["session_started"]
    assert after[0]["payload"] == {}
    conn.close()
