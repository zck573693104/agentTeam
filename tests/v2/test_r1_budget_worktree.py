"""R1 测试:预算治理 / worktree / diff review / 双向 pass-through。

工人执行走 dsh 假 SDK:用量来自 fk.say(..., usage=...),预算闸门由真实 TicketRuntime 判定。
"""
from __future__ import annotations

import subprocess
import threading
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
    raise TimeoutError(f"not {status.value}")


def _wait_attention_type(v2, ticket_id: str, att_type: str, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        for a in v2.attention_repo.list_by_status("pending"):
            if a["ticket_id"] == ticket_id and a["type"] == att_type:
                return a
        time.sleep(0.05)
    raise TimeoutError(f"no {att_type} attention")


def _wait_closed(fake: FakeSDK, timeout: float = 10.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if fake.harnesses and all(h.client.closed for h in fake.harnesses):
            return
        time.sleep(0.02)
    raise TimeoutError("runtime not closed")


def _write_file(path: str, content: str):
    """模拟 write 工具的副作用:往工单工作区写文件。"""
    def effect(workspace: Path) -> str:
        (workspace / path).write_text(content, encoding="utf-8")
        return f"Wrote {path}"
    return effect


# —— A1 预算闸门真实链路(模型 usage 记账 → 超限 Attention → 人工加额 / 终止) ——
def test_budget_exceeded_pauses_and_double_continues(make_v2):
    """超预算 → Attention(budget) + 关进程止损;approve → 预算翻倍继续 → done。"""
    fake = FakeSDK()
    # 第一个模型步就报 12 token(8 进 + 4 出)> 预算 10
    fake.set_script(fk.say("第一轮:已读完代码", usage=(8, 4)), fk.say("预算加额后完成"))
    v2 = make_v2(fake_dsh=fake)
    v2.worker_repo.upsert(WorkerDef(name="coder"))
    resp = v2.scheduler.submit_request("x", worker_name="coder", budget_tokens=10)
    tid = resp["ticket_id"]
    assert v2.ticket_repo.get(tid).budget_tokens == 10  # 参数透传
    att = _wait_attention_type(v2, tid, "budget")
    assert att["payload"]["used"] == 12 and att["payload"]["limit"] == 10
    assert "翻倍" in att["payload"]["decision_effect"]
    # 止损:工单与会话都停在等待人工,进程关掉,回复没有落成终态
    _wait_status(v2, tid, TicketStatus.WAITING_HUMAN)
    assert v2.session_repo.get(att["session_id"])["status"] == SessionStatus.WAITING_HUMAN.value
    _wait_closed(fake)
    # approve → 预算翻倍 → 续跑余下脚本 → done
    v2.scheduler.resume_attention(att["id"], decision="approve", decided_by="boss")
    assert v2.ticket_repo.get(tid).budget_tokens == 20
    t = wait_ticket_terminal(v2, tid)
    assert t.status == TicketStatus.DONE
    assert t.result == "预算加额后完成"


def test_budget_not_gated_without_usage(make_v2):
    """报了预算但模型没报用量 → token 恒 0,不触发闸门(不限额路径)。"""
    fake = FakeSDK()
    fake.set_script(fk.say("done"))
    v2 = make_v2(fake_dsh=fake)
    v2.worker_repo.upsert(WorkerDef(name="coder"))
    resp = v2.scheduler.submit_request("x", worker_name="coder", budget_tokens=1)
    tid = resp["ticket_id"]
    assert wait_ticket_terminal(v2, tid).status == TicketStatus.DONE
    assert v2.ticket_repo.get(tid).budget_tokens == 1
    assert v2.attention_repo.list_by_status("pending") == []


def test_budget_gate_pauses_and_double_resume(make_v2):
    """真实闸门:第一轮 usage 12 > budget 10 → budget Attention;
    approve → 预算翻倍 20 → 新进程 resume_session 续上原会话 → done。"""
    fake = FakeSDK()
    fake.set_script(fk.say("第一轮:已读完代码", usage=(8, 4)), fk.say("预算加额后完成"))
    v2 = make_v2(fake_dsh=fake)
    v2.worker_repo.upsert(WorkerDef(name="coder"))
    resp = v2.scheduler.submit_request("x", worker_name="coder", budget_tokens=10)
    tid = resp["ticket_id"]
    att = _wait_attention_type(v2, tid, "budget")
    assert att["payload"]["used"] == 12
    assert att["payload"]["limit"] == 10
    v2.scheduler.resume_attention(att["id"], decision="approve", decided_by="boss")
    assert v2.ticket_repo.get(tid).budget_tokens == 20
    t = wait_ticket_terminal(v2, tid)
    assert t.status == TicketStatus.DONE
    assert t.result == "预算加额后完成"
    # 续跑细节:同一个 dsh 会话、换了个新进程、从脚本游标处接着跑
    assert fake.resumed == [att["session_id"]]
    assert len(fake.harnesses) == 2
    assert v2.session_repo.get(att["session_id"])["status"] == SessionStatus.DONE.value
    started = [e["payload"] for e in v2.event_repo.list_after(tid)
               if e["type"] == ev.SESSION_STARTED]
    assert [s["resumed"] for s in started] == [False, True]
    msgs = v2.message_repo.list_for_session(att["session_id"])
    assert any(m["role"] == "user" and "【人工决定】预算已追加" in m["content"] for m in msgs)


def test_budget_gate_reject_terminates(make_v2):
    """真实闸门:超限 → budget Attention;reject → 工单 failed(预算耗尽终止),不再起新进程。"""
    fake = FakeSDK()
    fake.set_script(fk.say("第一轮:已读完代码", usage=(8, 4)), fk.say("never"))
    v2 = make_v2(fake_dsh=fake)
    v2.worker_repo.upsert(WorkerDef(name="coder"))
    resp = v2.scheduler.submit_request("x", worker_name="coder", budget_tokens=10)
    tid = resp["ticket_id"]
    att = _wait_attention_type(v2, tid, "budget")
    v2.scheduler.resume_attention(att["id"], decision="reject", decided_by="boss")
    t = wait_ticket_terminal(v2, tid)
    assert t.status == TicketStatus.FAILED
    assert t.result == "预算耗尽,人工选择终止"
    assert v2.session_repo.get(att["session_id"])["status"] == SessionStatus.FAILED.value
    assert v2.ticket_repo.get(tid).budget_tokens == 10  # reject 不加额
    assert fake.resumed == [] and len(fake.harnesses) == 1  # 没有再起新进程


def test_budget_gate_rearms_after_each_doubling(make_v2):
    """一次批准只买一段预算:翻倍后接着超支 → 闸门再问一次,不是从此放行。"""
    fake = FakeSDK()
    fake.set_script(fk.say("第1步", usage=(8, 4)), fk.say("第2步", usage=(8, 4)),
                    fk.say("第3步", usage=(8, 4)))
    v2 = make_v2(fake_dsh=fake)
    v2.worker_repo.upsert(WorkerDef(name="coder"))
    resp = v2.scheduler.submit_request("x", worker_name="coder", budget_tokens=10)
    tid = resp["ticket_id"]
    att = _wait_attention_type(v2, tid, "budget")
    assert (att["payload"]["used"], att["payload"]["limit"]) == (12, 10)
    v2.scheduler.resume_attention(att["id"], decision="approve", decided_by="boss")
    att2 = _wait_attention_type(v2, tid, "budget")
    assert (att2["payload"]["used"], att2["payload"]["limit"]) == (24, 20)
    v2.scheduler.resume_attention(att2["id"], decision="approve", decided_by="boss")
    t = wait_ticket_terminal(v2, tid)
    assert t.status == TicketStatus.DONE and t.result == "第3步"
    assert v2.ticket_repo.get(tid).budget_tokens == 40


# —— A2 worktree + B7 diff ——
def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=path, check=True)
    (path / "base.txt").write_text("base", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True)


def test_worktree_workspace_and_changeset(make_v2, tmp_path):
    """git 仓库工单 → worktree 隔离;done 后 /diff 输出与基线的变更集。"""
    repo = tmp_path / "repo"
    _init_repo(repo)
    fake = FakeSDK()
    fake.set_script(
        fk.use("write", {"path": "feature.txt", "content": "new feature"},
               effect=_write_file("feature.txt", "new feature")),
        fk.say("写完了"),
    )
    v2 = make_v2(fake_dsh=fake)
    v2.worker_repo.upsert(WorkerDef(name="coder"))
    resp = v2.scheduler.submit_request("写 feature.txt", worker_name="coder",
                                       repo_path=str(repo))
    tid = resp["ticket_id"]
    t = wait_ticket_terminal(v2, tid)
    assert t.status == TicketStatus.DONE
    assert t.result == "写完了"
    ws = Path(v2.session_repo.list_for_ticket(tid)[-1]["workspace_dir"])
    assert (ws / ".git").exists()          # worktree 而非普通目录
    assert (ws / "feature.txt").read_text(encoding="utf-8") == "new feature"
    # runtime 以 worktree 为 cwd(dsh 沙箱的写入边界)
    assert Path(fake.harnesses[0].config.cwd) == ws
    # 原仓库工作区未被污染
    assert not (repo / "feature.txt").exists()
    # 变更集
    from agentteam.v2.kernel.workspace import ticket_change_set
    cs = ticket_change_set(ws)
    assert cs["is_git"] and cs["base"] == "main"
    assert "feature.txt" in cs["stat"]


def test_write_file_attention_includes_diff(make_v2):
    """B7: 越界写文件的审批 Attention 带 unified diff(旧→新)。"""
    fake = FakeSDK()
    fake.set_script(
        fk.use("write", {"path": "x.txt", "content": "old line"},
               effect=_write_file("x.txt", "old line")),       # 工作区内:免审批
        fk.escalate("write", {"path": "x.txt", "content": "new line"},
                    effect=_write_file("x.txt", "new line")),  # 越界:转人工
        fk.say("done"),
    )
    v2 = make_v2(fake_dsh=fake)
    v2.worker_repo.upsert(WorkerDef(name="coder", approval_targets=["*"]))
    resp = v2.scheduler.submit_request("x", worker_name="coder")
    tid = resp["ticket_id"]
    att = _wait_attention_type(v2, tid, "approval")
    assert "diff" in att["payload"]
    assert "-old line" in att["payload"]["diff"] and "+new line" in att["payload"]["diff"]
    # 未批准前文件没动
    workspace = v2.session_repo.get(att["session_id"])["workspace_dir"]
    assert (Path(workspace) / "x.txt").read_text(encoding="utf-8") == "old line"
    # 批准 → 授权延续并执行
    v2.scheduler.resume_attention(att["id"], decision="approve", decided_by="boss")
    t = wait_ticket_terminal(v2, tid)
    assert t.status == TicketStatus.DONE
    assert (Path(workspace) / "x.txt").read_text(encoding="utf-8") == "new line"


# —— A4 双向 pass-through ——
def test_thread_fanout_to_active_tickets(make_v2):
    """工单运行中广播线程事件 → 轮次边界作为追问喂给 worker(只入不回)。"""
    running, go = threading.Event(), threading.Event()

    def _hold_first_turn(session):
        running.set()  # 第一轮已在跑:此刻广播才算「活跃工单」
        go.wait(10)    # 等测试把追问塞进去,再收尾本轮

    fake = FakeSDK()
    fake.set_script(fk.call(_hold_first_turn), fk.say("第一轮结束"),
                    fk.say("读完,收到追问后结束"))
    v2 = make_v2(fake_dsh=fake)
    v2.worker_repo.upsert(WorkerDef(name="coder"))
    thread = v2.thread_repo.get_or_create("feishu", "chat-fanout")
    resp = v2.scheduler.submit_request("x", worker_name="coder", thread_id=thread["id"])
    tid = resp["ticket_id"]
    assert running.wait(10), "工单轮次尚未启动"
    delivered = v2.scheduler.fan_out_thread(thread["id"], "补充需求: 加验收标准", by="alice")
    assert delivered == 1
    go.set()
    t = wait_ticket_terminal(v2, tid)
    assert t.status == TicketStatus.DONE
    assert t.result == "读完,收到追问后结束"
    msgs = v2.message_repo.list_for_session(
        v2.session_repo.list_for_ticket(tid)[-1]["id"]
    )
    assert any(m["role"] == "user" and "【追问·alice】补充需求" in m["content"] for m in msgs)
    fanout_events = [e for e in v2.event_repo.list_after(tid)
                     if e["type"] == ev.FOLLOW_UP_DELIVERED
                     and e["payload"].get("via") == "thread_fanout"]
    assert len(fanout_events) == 1
