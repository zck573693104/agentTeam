"""P0 全链路流测试:请求 → Router → Ticket → dsh runtime → 终态(假 SDK,无真实 Key)。"""
from __future__ import annotations

import threading
from pathlib import Path

from agentteam.v2.domain import events as ev
from agentteam.v2.domain.events import TicketStatus
from agentteam.v2.domain.worker import WorkerDef
from agentteam.v2.kernel.router import RouterDecision
from tests.dsh import fake_sdk as fk
from tests.dsh.fake_sdk import FakeSDK
from tests.v2.conftest import FakeJudge, wait_ticket_terminal


def _add_worker(v2, name="coder", **kw):
    v2.worker_repo.upsert(WorkerDef(name=name, **kw))
    return name


def _write_file(path: str, content: str):
    """模拟 write 工具的副作用:往工单工作区写文件(审批通过后才会执行)。"""
    def effect(workspace: Path) -> str:
        (workspace / path).write_text(content, encoding="utf-8")
        return f"Wrote {path}"
    return effect


def test_explicit_worker_dispatch_done(make_v2):
    fake = FakeSDK()
    fake.set_script(fk.say("done"))
    v2 = make_v2(fake_dsh=fake)
    _add_worker(v2)
    resp = v2.scheduler.submit_request("实现一个函数", worker_name="coder")
    assert resp["action"] == "dispatch"
    t = wait_ticket_terminal(v2, resp["ticket_id"])
    assert t.status == TicketStatus.DONE
    assert t.result == "done"
    assert t.mandate.basis == "explicit"
    assert t.worker_name == "coder"
    # transcript 是 dsh 会话的投影:角色卡 + 任务 + 模型回复
    roles = [m["role"] for m in v2.message_repo.list_for_session(
        v2.session_repo.list_for_ticket(t.id)[-1]["id"])]
    assert roles == ["system", "user", "assistant"]


def test_router_llm_dispatch(make_v2):
    llm = FakeJudge()
    llm.set_structured_responses([
        RouterDecision(action="dispatch", worker="coder", goal="g", acceptance="a", note="n"),
    ])
    fake = FakeSDK()
    fake.set_script(fk.say("done"))
    v2 = make_v2(llm, fake_dsh=fake)
    _add_worker(v2)
    resp = v2.scheduler.submit_request("写个排序")
    assert resp["action"] == "dispatch"
    assert resp["note"] == "n"
    t = wait_ticket_terminal(v2, resp["ticket_id"])
    assert t.status == TicketStatus.DONE
    assert t.result == "done"


def test_worker_skills_are_a_priority_hint_not_injected_content(make_v2, tmp_path):
    """worker.skills 只在角色里点名提示;dsh 技能库里的正文由模型经 skill 工具按需加载。"""
    shipped = tmp_path / "shipped"
    shipped.mkdir()
    (shipped / "deploy-check.md").write_text(
        "---\nname: deploy-check\ndescription: 部署前自检\n---\n\n"
        "SECRET-BODY 只在 skill 工具加载时可见\n", encoding="utf-8")
    fake = FakeSDK()
    fake.set_script(fk.say("done"))
    v2 = make_v2(FakeJudge(), skills_dir=shipped, fake_dsh=fake)
    _add_worker(v2, skills=["deploy-check", "ghost-skill"])
    resp = v2.scheduler.submit_request("x", worker_name="coder")
    assert wait_ticket_terminal(v2, resp["ticket_id"]).status == TicketStatus.DONE
    # 技能库 = dsh 的用户技能根目录;随包技能启动时已补进库
    assert v2.skill_loader.skills_dir == tmp_path / "dsh_home" / "skills"
    assert v2.skill_loader.list_available() == ["deploy-check"]
    system = v2.message_repo.list_for_session(
        v2.session_repo.list_for_ticket(resp["ticket_id"])[-1]["id"])[0]
    assert system["role"] == "system"
    assert "【优先技能】deploy-check" in system["content"]
    assert "ghost-skill" not in system["content"]   # 库里没有的名字不提示
    assert "SECRET-BODY" not in system["content"]   # 正文不进提示词


def test_router_reply_no_ticket(make_v2):
    llm = FakeJudge()
    llm.set_structured_responses([
        RouterDecision(action="reply", reply="这是说明,不需要动工"),
    ])
    v2 = make_v2(llm)
    _add_worker(v2)
    resp = v2.scheduler.submit_request("什么是 dsh 架构?")
    assert resp["action"] == "reply"
    assert resp["reply"] == "这是说明,不需要动工"
    assert v2.ticket_repo.list_by_status() == []


def test_router_fallback_unknown_worker(make_v2):
    llm = FakeJudge()
    llm.set_structured_responses([
        RouterDecision(action="dispatch", worker="ghost", goal="g"),
    ])
    fake = FakeSDK()
    fake.set_script(fk.say("done"))
    v2 = make_v2(llm, fake_dsh=fake)
    _add_worker(v2, "coder")
    resp = v2.scheduler.submit_request("随便派")
    t = wait_ticket_terminal(v2, resp["ticket_id"])
    # 兜底派给第一个 enabled worker
    assert t.worker_name == "coder"
    assert t.status == TicketStatus.DONE


def test_no_worker_replies_error(make_v2):
    v2 = make_v2()
    resp = v2.scheduler.submit_request("没人")
    assert resp["action"] == "reply"
    assert "没有可用" in resp["reply"]


def test_worker_tool_write_then_finish(make_v2, tmp_path):
    fake = FakeSDK()
    fake.set_script(
        fk.use("write", {"path": "hello.txt", "content": "hi v2"},
               effect=_write_file("hello.txt", "hi v2")),
        fk.say("已写入 hello.txt"),
    )
    v2 = make_v2(fake_dsh=fake)
    _add_worker(v2)
    resp = v2.scheduler.submit_request("写 hello.txt", worker_name="coder")
    t = wait_ticket_terminal(v2, resp["ticket_id"])
    assert t.status == TicketStatus.DONE
    assert t.result == "已写入 hello.txt"
    # runtime 以该 ticket 的隔离工作区为 cwd(= dsh 沙箱的写入边界),工具落在那里
    workspace = v2.session_repo.list_for_ticket(resp["ticket_id"])[0]["workspace_dir"]
    assert Path(fake.harnesses[0].config.cwd) == Path(workspace)
    assert (Path(workspace) / "hello.txt").read_text(encoding="utf-8") == "hi v2"
    # 事件流包含工具轨迹
    events = v2.event_repo.list_after(resp["ticket_id"])
    types = [e["type"] for e in events]
    assert ev.TOOL_CALLED in types and ev.TOOL_RESULT in types
    called = next(e for e in events if e["type"] == ev.TOOL_CALLED)
    assert called["payload"]["tool"] == "write"
    assert called["payload"]["args"]["path"] == "hello.txt"
    # transcript:工具调用进 assistant 行,工具结果进 tool 行
    msgs = v2.message_repo.list_for_session(v2.session_repo.list_for_ticket(t.id)[-1]["id"])
    tool_rows = [m for m in msgs if m["role"] == "tool"]
    assert tool_rows[0]["content"] == "Wrote hello.txt"
    call_rows = [m for m in msgs if m["tool_calls"]]
    assert call_rows[0]["tool_calls"][0]["name"] == "write"


def test_failed_tool_result_is_projected(make_v2):
    """工具报错不终结会话:结果照常进 transcript,worker 自己纠错。"""
    fake = FakeSDK()
    fake.set_script(
        fk.use("bash", {"command": "nope --version"}, result="command not found: nope",
               error=True),
        fk.say("换了方法,done"),
    )
    v2 = make_v2(fake_dsh=fake)
    _add_worker(v2)
    resp = v2.scheduler.submit_request("x", worker_name="coder")
    t = wait_ticket_terminal(v2, resp["ticket_id"])
    assert t.status == TicketStatus.DONE
    msgs = v2.message_repo.list_for_session(
        v2.session_repo.list_for_ticket(resp["ticket_id"])[-1]["id"])
    tool_msgs = [m for m in msgs if m["role"] == "tool"]
    assert "command not found" in tool_msgs[0]["content"]
    results = [e for e in v2.event_repo.list_after(t.id) if e["type"] == ev.TOOL_RESULT]
    assert results[0]["payload"]["ok"] is False


def test_model_failure_fails_ticket(make_v2):
    fake = FakeSDK()
    fake.set_script(fk.fail("rate limited", code="rate_limit"))
    v2 = make_v2(fake_dsh=fake)
    _add_worker(v2)
    resp = v2.scheduler.submit_request("x", worker_name="coder")
    t = wait_ticket_terminal(v2, resp["ticket_id"])
    assert t.status == TicketStatus.FAILED
    assert "rate limited" in t.result


def test_native_question_pauses_ticket(make_v2):
    """工人用 ask_user_question 提问 → 转 Attention 等人,不落终态。"""
    fake = FakeSDK()
    fake.set_script(fk.ask("部署到哪个环境?", ("测试环境", "生产环境")), fk.say("已部署"))
    v2 = make_v2(fake_dsh=fake)
    _add_worker(v2)
    resp = v2.scheduler.submit_request("准备部署", worker_name="coder")
    tid = resp["ticket_id"]
    import time
    deadline = time.time() + 10
    while time.time() < deadline:
        t = v2.ticket_repo.get(tid)
        if t and t.status == TicketStatus.WAITING_HUMAN:
            break
        time.sleep(0.05)
    assert t.status == TicketStatus.WAITING_HUMAN
    pendings = [a for a in v2.attention_repo.list_by_status("pending") if a["ticket_id"] == tid]
    assert pendings and pendings[0]["payload"]["question"] == "部署到哪个环境?"
    assert pendings[0]["payload"]["questions"][0]["options"] == ["测试环境", "生产环境"]


def test_worker_missing_ticket_failed(make_v2):
    v2 = make_v2()
    # Router 兜底不会选中不存在的 worker,这里直接造一个指向失效 worker 的 ticket
    from agentteam.v2.domain.mandate import Mandate
    from agentteam.v2.domain.ticket import Ticket
    t = Ticket(id="tdead", title="d", task="d", status=TicketStatus.PENDING,
               worker_name="ghost", mandate=Mandate(basis="explicit", policy_version="p"))
    v2.ticket_repo.create(t)
    v2.scheduler._queue.put("tdead")
    v2.scheduler._wake.set()
    import time
    deadline = time.time() + 5
    while time.time() < deadline:
        got = v2.ticket_repo.get("tdead")
        if got.status.is_terminal():
            break
        time.sleep(0.05)
    assert got.status == TicketStatus.FAILED
    assert "不存在" in got.result


def test_cancel_pending(make_v2):
    fake = FakeSDK()
    fake.set_script(fk.say("done"))
    v2 = make_v2(fake_dsh=fake)
    _add_worker(v2)
    resp = v2.scheduler.submit_request("x", worker_name="coder")
    # 与调度线程竞态:假 SDK 即时完成,取消赶不上 → 直接验证终态
    t = wait_ticket_terminal(v2, resp["ticket_id"])
    assert t.status == TicketStatus.DONE
    # 手工造 pending ticket 验证取消语义
    from agentteam.v2.domain.mandate import Mandate
    from agentteam.v2.domain.ticket import Ticket
    t2 = Ticket(id="tp", title="p", task="p", status=TicketStatus.PENDING,
                worker_name="coder", mandate=Mandate(basis="explicit", policy_version="p"))
    v2.ticket_repo.create(t2)
    assert v2.scheduler.cancel("tp")
    assert v2.ticket_repo.get("tp").status == TicketStatus.CANCELLED
    assert v2.scheduler.cancel("tp") is False  # 终态不可再撤权


def test_tickets_dispatched_concurrently(make_v2):
    """回归:新工单经有界线程池并发执行(每张工单各起一个 runtime)。

    三个会话必须同时到达脚本里的 Barrier 才算通过;若退化为串行,
    barrier 超时 → 会话全部 failed。
    """
    barrier = threading.Barrier(3, timeout=10)
    fake = FakeSDK()
    for _ in range(3):
        fake.add_script(fk.call(lambda s: barrier.wait()), fk.say("ok"))
    v2 = make_v2(fake_dsh=fake)
    _add_worker(v2)
    tids = [v2.scheduler.submit_request("x", worker_name="coder")["ticket_id"]
            for _ in range(3)]
    for tid in tids:
        assert wait_ticket_terminal(v2, tid).status == TicketStatus.DONE
    assert len(fake.harnesses) == 3
    assert all(h.client.closed for h in fake.harnesses)  # 跑完即关进程
    assert not v2.runtimes._live


def test_runtime_start_failure_fails_ticket(make_v2):
    """runtime 起不来(如 DSH_HOME 不可用)→ 工单 failed,不卡死。"""
    fake = FakeSDK()
    v2 = make_v2(fake_dsh=fake)

    def _explode(config, *, sdk):
        raise OSError("runtime boot failed")

    fake.DeepSeekHarness = _explode
    _add_worker(v2)
    resp = v2.scheduler.submit_request("x", worker_name="coder")
    t = wait_ticket_terminal(v2, resp["ticket_id"])
    assert t.status == TicketStatus.FAILED
    assert "dsh runtime 启动失败" in t.result
