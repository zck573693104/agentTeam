"""P1 Attention 测试:审批 / ask_user_question / 暂停恢复 / 一次一个 / 撤权 / 重启恢复。

执行层是 dsh:审批 = dsh 沙箱在问「越出工作区的操作放不放行」;
提问 = 工人调用 ask_user_question。两者都映射成 AgentTeam 的 Attention。
"""
from __future__ import annotations

import time
from pathlib import Path

from agentteam.v2.domain import events as ev
from agentteam.v2.domain.events import SessionStatus, TicketStatus
from agentteam.v2.domain.worker import WorkerDef
from tests.dsh import fake_sdk as fk
from tests.dsh.fake_sdk import FakeSDK
from tests.v2.conftest import wait_ticket_terminal


def _wait_status(v2, ticket_id: str, status: TicketStatus, timeout: float = 10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        t = v2.ticket_repo.get(ticket_id)
        if t and t.status == status:
            return t
        time.sleep(0.05)
    t = v2.ticket_repo.get(ticket_id)
    raise TimeoutError(f"ticket {ticket_id} not {status.value}, now {t.status if t else None}")


def _wait_attention(v2, ticket_id: str, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        pending = [a for a in v2.attention_repo.list_by_status("pending")
                   if a["ticket_id"] == ticket_id]
        if pending:
            return pending[0]
        time.sleep(0.05)
    raise TimeoutError("no pending attention")


def _wait_closed(fake: FakeSDK, timeout: float = 10.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if fake.harnesses and all(h.client.closed for h in fake.harnesses):
            return
        time.sleep(0.02)
    raise TimeoutError("runtime not closed")


def _wait_released(v2, ticket_id: str, timeout: float = 10.0) -> None:
    """进程关掉之后轮次线程还要收尾几步(落会话状态、从工厂摘除);摘除即收尾完毕。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if ticket_id not in v2.runtimes._live:
            return
        time.sleep(0.02)
    raise TimeoutError(f"runtime for {ticket_id} not released")


def _write_file(path: str, content: str):
    def effect(workspace: Path) -> str:
        (workspace / path).write_text(content, encoding="utf-8")
        return f"Wrote {path}"
    return effect


# —— 审批:越界操作 ——
def test_approval_pause_and_approve(make_v2):
    fake = FakeSDK()
    fake.set_script(fk.escalate("write", {"path": "x.txt", "content": "hi"},
                                effect=_write_file("x.txt", "hi")),
                    fk.say("写入完成"))
    v2 = make_v2(fake_dsh=fake)
    v2.worker_repo.upsert(WorkerDef(name="coder", approval_targets=["*"]))
    resp = v2.scheduler.submit_request("写 x.txt", worker_name="coder")
    tid = resp["ticket_id"]
    # 暂停在审批上
    _wait_status(v2, tid, TicketStatus.WAITING_HUMAN)
    att = _wait_attention(v2, tid)
    assert att["type"] == "approval"
    assert att["payload"]["tool"] == "write"
    assert att["payload"]["args"]["path"] == "x.txt"
    assert att["payload"]["reason"] == "operation outside the workspace"
    # 未批准前工具没有执行
    workspace = v2.session_repo.get(att["session_id"])["workspace_dir"]
    assert not (Path(workspace) / "x.txt").exists()
    assert fake.responded == []  # 也没有人替人做决定
    # 批准 → 授权延续并执行 → done
    v2.scheduler.resume_attention(att["id"], decision="approve", decided_by="boss")
    t = wait_ticket_terminal(v2, tid)
    assert t.status == TicketStatus.DONE
    assert t.result == "写入完成"
    assert (Path(workspace) / "x.txt").read_text(encoding="utf-8") == "hi"
    assert fake.responded[-1][1] == {"outcome": "allowed-once"}
    # 事件链:attention_created → attention_decided → approval_decided
    events = v2.event_repo.list_after(tid)
    types = [e["type"] for e in events]
    assert ev.ATTENTION_CREATED in types and ev.ATTENTION_DECIDED in types
    decided = next(e for e in events if e["type"] == ev.APPROVAL_DECIDED)
    assert decided["payload"]["outcome"] == "allowed-once"
    # 等待人工期间不占线程池坑位,回到 running 由池线程继续等
    assert v2.session_repo.get(att["session_id"])["status"] == SessionStatus.DONE.value


def test_legacy_named_targets_still_route_to_human(make_v2):
    """存量数据里的工具名(write_file 等旧名)不再是白名单:非空即「越界转人工」。"""
    fake = FakeSDK()
    fake.set_script(fk.escalate("bash", {"command": "del x.txt"}), fk.say("done"))
    v2 = make_v2(fake_dsh=fake)
    v2.worker_repo.upsert(WorkerDef(name="coder", approval_targets=["write_file"]))
    resp = v2.scheduler.submit_request("x", worker_name="coder")
    _wait_status(v2, resp["ticket_id"], TicketStatus.WAITING_HUMAN)
    att = _wait_attention(v2, resp["ticket_id"])
    v2.scheduler.resume_attention(att["id"], decision="reject")
    assert wait_ticket_terminal(v2, resp["ticket_id"]).status == TicketStatus.DONE


def test_approval_reject_lets_worker_retry(make_v2):
    fake = FakeSDK()
    fake.set_script(fk.escalate("write", {"path": "x.txt", "content": "hi"},
                                effect=_write_file("x.txt", "hi")),
                    fk.say("被拒后改用汇报结束"))
    v2 = make_v2(fake_dsh=fake)
    v2.worker_repo.upsert(WorkerDef(name="coder", approval_targets=["*"]))
    resp = v2.scheduler.submit_request("写 x.txt", worker_name="coder")
    tid = resp["ticket_id"]
    _wait_status(v2, tid, TicketStatus.WAITING_HUMAN)
    att = _wait_attention(v2, tid)
    v2.scheduler.resume_attention(att["id"], decision="reject", decided_by="boss")
    t = wait_ticket_terminal(v2, tid)
    assert t.status == TicketStatus.DONE
    assert t.result == "被拒后改用汇报结束"
    assert fake.responded[-1][1] == {"outcome": "rejected"}
    workspace = v2.session_repo.get(att["session_id"])["workspace_dir"]
    assert not (Path(workspace) / "x.txt").exists()
    # transcript 中有拒绝结果,worker 看到后自纠
    msgs = v2.message_repo.list_for_session(att["session_id"])
    assert any(m["role"] == "tool" and "未获批准" in m["content"] for m in msgs)


def test_escalation_auto_rejected_without_human(make_v2):
    """没开人工审批的工人:越界一律自动拒绝 —— 不出工作区,也不打扰人。"""
    fake = FakeSDK()
    fake.set_script(fk.escalate("bash", {"command": "rm -rf C:/x"},
                                effect=_write_file("x.txt", "hi")),
                    fk.say("留在工作区内完成"))
    v2 = make_v2(fake_dsh=fake)
    v2.worker_repo.upsert(WorkerDef(name="coder"))  # approval_targets 为空
    resp = v2.scheduler.submit_request("x", worker_name="coder")
    t = wait_ticket_terminal(v2, resp["ticket_id"])
    assert t.status == TicketStatus.DONE
    assert t.result == "留在工作区内完成"
    assert v2.attention_repo.list_by_status("pending") == []
    assert [r for _, r in fake.responded] == [{"outcome": "rejected"}]
    workspace = v2.session_repo.list_for_ticket(t.id)[0]["workspace_dir"]
    assert not (Path(workspace) / "x.txt").exists()
    denied = next(e for e in v2.event_repo.list_after(t.id)
                  if e["type"] == ev.TOOL_RESULT and e["payload"].get("denied"))
    assert "自动拒绝" in denied["payload"]["result_preview"]


# —— 提问:ask_user_question ——
def test_question_attention_and_answer(make_v2):
    fake = FakeSDK()
    fake.set_script(fk.ask("部署到哪个环境?", ("测试环境", "生产环境")), fk.say("已部署到测试环境"))
    v2 = make_v2(fake_dsh=fake)
    v2.worker_repo.upsert(WorkerDef(name="coder"))
    resp = v2.scheduler.submit_request("部署", worker_name="coder")
    tid = resp["ticket_id"]
    _wait_status(v2, tid, TicketStatus.WAITING_HUMAN)
    att = _wait_attention(v2, tid)
    assert att["type"] == "question"
    assert att["payload"]["question"] == "部署到哪个环境?"
    # 回答命中选项 → 解除阻塞 → done
    v2.scheduler.resume_attention(att["id"], decision="answer", decided_by="boss",
                                  answer="测试环境")
    t = wait_ticket_terminal(v2, tid)
    assert t.status == TicketStatus.DONE
    assert t.result == "已部署到测试环境"
    assert fake.question_answers[-1]["answers"][0]["selected"] == ["测试环境"]
    # transcript 包含人工回答
    msgs = v2.message_repo.list_for_session(att["session_id"])
    assert any("【人工回答】测试环境" in m["content"] for m in msgs)


def test_question_free_text_answer(make_v2):
    fake = FakeSDK()
    fake.set_script(fk.ask("用哪个分支?", ("main", "dev")), fk.say("ok"))
    v2 = make_v2(fake_dsh=fake)
    v2.worker_repo.upsert(WorkerDef(name="coder"))
    resp = v2.scheduler.submit_request("x", worker_name="coder")
    _wait_status(v2, resp["ticket_id"], TicketStatus.WAITING_HUMAN)
    att = _wait_attention(v2, resp["ticket_id"])
    v2.scheduler.resume_attention(att["id"], decision="answer", answer="feature/login")
    assert wait_ticket_terminal(v2, resp["ticket_id"]).status == TicketStatus.DONE
    answer = fake.question_answers[-1]["answers"][0]
    assert answer["selected"] == [] and answer["custom"] == "feature/login"


def test_attention_decide_race(make_v2):
    fake = FakeSDK()
    fake.set_script(fk.ask("选 A 还是 B?", ("A", "B")), fk.say("ok"))
    v2 = make_v2(fake_dsh=fake)
    v2.worker_repo.upsert(WorkerDef(name="coder"))
    resp = v2.scheduler.submit_request("x", worker_name="coder")
    _wait_status(v2, resp["ticket_id"], TicketStatus.WAITING_HUMAN)
    att = _wait_attention(v2, resp["ticket_id"])
    v2.scheduler.resume_attention(att["id"], decision="answer", answer="A")
    time.sleep(0.3)  # 让恢复线程启动
    import pytest
    with pytest.raises(RuntimeError, match="already decided"):
        v2.scheduler.resume_attention(att["id"], decision="answer", answer="B")


# —— 撤权 ——
def test_cancel_while_waiting_revokes_attention_and_closes_runtime(make_v2):
    fake = FakeSDK()
    fake.set_script(fk.ask("继续?", ("是", "否")), fk.say("never"))
    v2 = make_v2(fake_dsh=fake)
    v2.worker_repo.upsert(WorkerDef(name="coder"))
    resp = v2.scheduler.submit_request("x", worker_name="coder")
    tid = resp["ticket_id"]
    _wait_status(v2, tid, TicketStatus.WAITING_HUMAN)
    att = _wait_attention(v2, tid)
    v2.scheduler.deliver_follow_up(tid, "等人期间投的追问", by="boss")  # 没等到就撤权
    # 撤权 → ticket cancelled + attention revoked + 进程关掉
    assert v2.scheduler.cancel(tid, by="boss")
    assert v2.ticket_repo.get(tid).status == TicketStatus.CANCELLED
    assert tid not in v2.scheduler._follow_ups
    decided = v2.attention_repo.get(att["id"])
    assert decided["status"] == "decided" and decided["decision"] == "revoked"
    _wait_closed(fake)
    _wait_released(v2, tid)
    assert v2.session_repo.get(att["session_id"])["status"] == SessionStatus.CANCELLED.value
    assert not v2.runtimes._live
    # 撤权后再决定 → 409(RuntimeError)
    import pytest
    with pytest.raises(RuntimeError):
        v2.scheduler.resume_attention(att["id"], decision="answer", answer="y")


def test_cancel_running_closes_runtime(make_v2):
    """人的停止 = 撤权:关掉工单的 dsh 进程,后续脚本不会再跑。"""
    fake = FakeSDK()
    fake.set_script(fk.call(lambda s: s.harness.client.closed_event.wait(10)),
                    fk.say("late"))
    v2 = make_v2(fake_dsh=fake)
    v2.worker_repo.upsert(WorkerDef(name="coder"))
    resp = v2.scheduler.submit_request("x", worker_name="coder")
    tid = resp["ticket_id"]
    deadline = time.time() + 10
    while time.time() < deadline and not fake.harnesses:
        time.sleep(0.02)
    assert fake.harnesses, "runtime 尚未启动"
    assert v2.scheduler.cancel(tid, by="boss")
    t = wait_ticket_terminal(v2, tid)
    assert t.status == TicketStatus.CANCELLED
    assert t.result != "late"
    _wait_closed(fake)


# —— 热更新 ——
def test_policy_expiry_note_on_active_ticket(make_v2):
    fake = FakeSDK()
    fake.set_script(fk.ask("继续?", ("是", "否")), fk.say("ok"))
    v2 = make_v2(fake_dsh=fake)
    v2.worker_repo.upsert(WorkerDef(name="coder"))
    resp = v2.scheduler.submit_request("x", worker_name="coder")
    tid = resp["ticket_id"]
    _wait_status(v2, tid, TicketStatus.WAITING_HUMAN)
    # 热更新 worker 配置 → 在途工单记授权依据过期
    v2.worker_repo.upsert(WorkerDef(name="coder", system_prompt="新职责"))
    noted = v2.scheduler.on_pool_changed()
    assert noted >= 1
    events = [e for e in v2.event_repo.list_after(tid) if e["type"] == ev.POLICY_EXPIRED]
    assert len(events) == 1
    # 同版本重复调用 → 不重复注记
    assert v2.scheduler.on_pool_changed() == 0


def test_session_one_attention_at_a_time(make_v2):
    """铁律:一次最多一个 Attention——waiting 期间不会有第二个。"""
    fake = FakeSDK()
    fake.set_script(fk.ask("参数?", ("1", "2")), fk.say("ok"))
    v2 = make_v2(fake_dsh=fake)
    v2.worker_repo.upsert(WorkerDef(name="coder"))
    resp = v2.scheduler.submit_request("x", worker_name="coder")
    _wait_status(v2, resp["ticket_id"], TicketStatus.WAITING_HUMAN)
    pendings = [a for a in v2.attention_repo.list_by_status("pending")
                if a["ticket_id"] == resp["ticket_id"]]
    assert len(pendings) == 1
    time.sleep(0.2)
    assert len([a for a in v2.attention_repo.list_by_status("pending")
                if a["ticket_id"] == resp["ticket_id"]]) == 1
    sess = v2.session_repo.list_for_ticket(resp["ticket_id"])[-1]
    assert sess["status"] == SessionStatus.WAITING_HUMAN.value


# —— 重启恢复:进程没了,决定靠 resume_session 落地 ——
def test_recovery_answers_question_after_runtime_gone(make_v2):
    fake = FakeSDK()
    fake.set_script(fk.ask("部署到哪个环境?", ("测试环境", "生产环境")), fk.say("已部署到测试环境"))
    v2 = make_v2(fake_dsh=fake)
    v2.worker_repo.upsert(WorkerDef(name="coder"))
    resp = v2.scheduler.submit_request("部署", worker_name="coder")
    tid = resp["ticket_id"]
    _wait_status(v2, tid, TicketStatus.WAITING_HUMAN)
    att = _wait_attention(v2, tid)
    # 模拟服务重启:进程没了
    v2.runtimes.abort(tid, "shutdown")
    _wait_closed(fake)
    v2.scheduler.resume_attention(att["id"], decision="answer", answer="测试环境")
    t = wait_ticket_terminal(v2, tid)
    assert t.status == TicketStatus.DONE
    assert t.result == "已部署到测试环境"
    assert len(fake.harnesses) == 2          # 新进程
    assert fake.resumed == [att["session_id"]]  # 靠 resume_session 续上原会话
    msgs = v2.message_repo.list_for_session(att["session_id"])
    assert any("【人工回答】测试环境" in m["content"] for m in msgs)


def test_recovery_approve_after_runtime_gone_autos_allows_reask(make_v2):
    fake = FakeSDK()
    # 被中断的那次请求已随进程消失;续跑时 dsh 会就同一操作再问一次
    fake.set_script(fk.escalate("write", {"path": "x.txt", "content": "hi"},
                                effect=_write_file("x.txt", "hi")),
                    fk.escalate("write", {"path": "x.txt", "content": "hi"},
                                effect=_write_file("x.txt", "hi")),
                    fk.say("写入完成"))
    v2 = make_v2(fake_dsh=fake)
    v2.worker_repo.upsert(WorkerDef(name="coder", approval_targets=["*"]))
    resp = v2.scheduler.submit_request("写 x.txt", worker_name="coder")
    tid = resp["ticket_id"]
    _wait_status(v2, tid, TicketStatus.WAITING_HUMAN)
    att = _wait_attention(v2, tid)
    v2.runtimes.abort(tid, "shutdown")
    _wait_closed(fake)
    v2.scheduler.resume_attention(att["id"], decision="approve", decided_by="boss")
    t = wait_ticket_terminal(v2, tid)
    assert t.status == TicketStatus.DONE
    assert fake.resumed == [att["session_id"]]
    # 再问的那一次被自动放行,没有产生第二个要人决定的 Attention
    assert fake.responded[-1][1] == {"outcome": "allowed-once"}
    assert v2.attention_repo.list_by_status("pending") == []
    workspace = v2.session_repo.get(att["session_id"])["workspace_dir"]
    assert (Path(workspace) / "x.txt").read_text(encoding="utf-8") == "hi"
