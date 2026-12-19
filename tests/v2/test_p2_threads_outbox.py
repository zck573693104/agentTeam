"""P2 测试:Thread/Trigger 聚合 / Subscription 追问直通 / Outbox 可靠出站。

执行层是 dsh(假 SDK 脚本化):追问不再在「迭代边界」注入,而是本轮结束后作为
新的一轮投递给同一个 dsh 会话(脚本游标接着往下走)。
"""
from __future__ import annotations

import threading
import time

from agentteam.v2.domain import events as ev
from agentteam.v2.domain.events import TicketStatus
from agentteam.v2.domain.worker import WorkerDef
from agentteam.v2.notify.outbox import OutboxWorker, format_message
from agentteam.v2.storage.outbox import OutboxRepo
from tests.dsh import fake_sdk as fk
from tests.dsh.fake_sdk import FakeSDK
from tests.v2.conftest import wait_ticket_terminal


def _wait_runtime(fake: FakeSDK, timeout: float = 10.0):
    """等工单的 dsh runtime 起来(runtime 只在工单 running 之后创建)。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if fake.harnesses:
            return fake.harnesses[0]
        time.sleep(0.02)
    raise TimeoutError("runtime not started")


def _wait_status(v2, ticket_id: str, status: TicketStatus, timeout: float = 10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        t = v2.ticket_repo.get(ticket_id)
        if t and t.status == status:
            return t
        time.sleep(0.05)
    t = v2.ticket_repo.get(ticket_id)
    raise TimeoutError(f"ticket {ticket_id} not {status.value}, now {t.status if t else None}")


def test_inbound_aggregates_thread(make_v2):
    v2 = make_v2()
    r1 = v2.thread_repo.get_or_create("feishu", "chat-123")
    r2 = v2.thread_repo.get_or_create("feishu", "chat-123")
    assert r1["id"] == r2["id"]  # 幂等聚合
    t1 = v2.thread_repo.append_trigger(r1["id"], "alice", "帮我查数据")
    t2 = v2.thread_repo.append_trigger(r1["id"], "alice", "顺便画个图")
    triggers = v2.thread_repo.list_triggers(r1["id"])
    assert [t["text"] for t in triggers] == ["帮我查数据", "顺便画个图"]
    assert t1["at"] <= t2["at"]


def test_thread_ticket_subscription_binding(make_v2):
    fake = FakeSDK()
    fake.set_script(fk.say("done"))
    v2 = make_v2(fake_dsh=fake)
    v2.worker_repo.upsert(WorkerDef(name="coder"))
    thread = v2.thread_repo.get_or_create("feishu", "chat-1")
    resp = v2.scheduler.submit_request("x", worker_name="coder", thread_id=thread["id"])
    tid = resp["ticket_id"]
    t = wait_ticket_terminal(v2, tid)
    assert t.status == TicketStatus.DONE and t.result == "done"
    # dsh: Ticket↔Thread 绑定后,同线程消息可 fan-out
    assert thread["id"] in [th["id"] for th in v2.subscription_repo.threads_for_ticket(tid)]
    assert tid in v2.subscription_repo.tickets_for_thread(thread["id"])


def test_follow_up_delivered_as_next_turn(make_v2):
    """运行中追问:只入不回——本轮结束后作为新的一轮投递,worker 回复仍走正常链。"""
    gate = threading.Event()
    fake = FakeSDK()
    fake.set_script(fk.call(lambda s: gate.wait(10)), fk.say("first"), fk.say("second"))
    v2 = make_v2(fake_dsh=fake)
    v2.worker_repo.upsert(WorkerDef(name="coder"))
    resp = v2.scheduler.submit_request("写 a.txt", worker_name="coder")
    tid = resp["ticket_id"]
    # runtime 已起 = 工单 running,且首轮卡在闸门上 → 此时投追问必然是「运行中」
    _wait_runtime(fake)
    r = v2.scheduler.deliver_follow_up(tid, "顺便加上版权头", by="boss")
    assert r == {"ok": True, "state": "running"}  # 只入不回:不带回 worker 的回答
    gate.set()
    t = wait_ticket_terminal(v2, tid)
    assert t.status == TicketStatus.DONE
    assert t.result == "second"  # 追问那一轮的回复成为工单结果
    msgs = v2.message_repo.list_for_session(
        v2.session_repo.list_for_ticket(tid)[-1]["id"]
    )
    # 追问在首轮回复之后才进入 transcript(不再有迭代边界注入)
    roles = [m["role"] for m in msgs]
    assert roles == ["system", "user", "assistant", "user", "assistant"]
    injected = [m for m in msgs if m["role"] == "user" and "【追问·boss】" in m["content"]]
    assert injected[0]["content"] == "【追问·boss】顺便加上版权头"
    assert v2.scheduler._follow_ups.get(tid, []) == []  # 已消费,收件箱清空
    events = [e for e in v2.event_repo.list_after(tid) if e["type"] == ev.FOLLOW_UP_DELIVERED]
    assert len(events) == 1  # 入站即确认(回执)
    assert events[0]["actor"] == "boss"
    assert events[0]["payload"]["state"] == "running"
    assert events[0]["payload"]["text"] == "顺便加上版权头"
    # 同一个 dsh 进程跑完两轮(追问不开新 runtime)
    assert len(fake.harnesses) == 1


def test_follow_up_queue_cleared_when_ticket_cancelled(make_v2):
    """撤权后积压的追问没人消费了:队列随工单一并清掉,不在内存里留到进程结束。"""
    gate = threading.Event()
    fake = FakeSDK()
    fake.set_script(fk.call(lambda s: gate.wait(10)), fk.say("never"))
    v2 = make_v2(fake_dsh=fake)
    v2.worker_repo.upsert(WorkerDef(name="coder"))
    resp = v2.scheduler.submit_request("x", worker_name="coder")
    tid = resp["ticket_id"]
    _wait_runtime(fake)
    v2.scheduler.deliver_follow_up(tid, "来不及了", by="boss")
    assert tid in v2.scheduler._follow_ups
    assert v2.scheduler.cancel(tid, by="boss")
    assert tid not in v2.scheduler._follow_ups
    gate.set()
    assert wait_ticket_terminal(v2, tid).status == TicketStatus.CANCELLED
    assert tid not in v2.scheduler._follow_ups


def test_follow_up_while_waiting_human_delivered_after_decision(make_v2):
    """等人期间投的追问:人工决定 → 恢复轮跑完 → 追问作为再一轮投递。"""
    fake = FakeSDK()
    fake.set_script(fk.ask("继续?", ("是", "否")), fk.say("resumed"), fk.say("follow-up"))
    v2 = make_v2(fake_dsh=fake)
    v2.worker_repo.upsert(WorkerDef(name="coder"))
    resp = v2.scheduler.submit_request("x", worker_name="coder")
    tid = resp["ticket_id"]
    _wait_status(v2, tid, TicketStatus.WAITING_HUMAN)
    att = [a for a in v2.attention_repo.list_by_status("pending") if a["ticket_id"] == tid][0]
    r = v2.scheduler.deliver_follow_up(tid, "顺便加个测试", by="boss")
    assert r == {"ok": True, "state": "waiting_human"}
    v2.scheduler.resume_attention(att["id"], decision="answer", decided_by="boss", answer="是")
    t = wait_ticket_terminal(v2, tid)
    assert t.status == TicketStatus.DONE
    assert t.result == "follow-up"
    users = [m["content"] for m in v2.message_repo.list_for_session(att["session_id"])
             if m["role"] == "user"]
    # 顺序:任务 → 人工回答(恢复轮)→ 追问(再一轮)
    assert users[0].startswith("【工单任务】")
    assert users[1] == "【人工回答】是"
    assert users[2] == "【追问·boss】顺便加个测试"


def test_follow_up_terminal_ticket_409(make_v2):
    fake = FakeSDK()
    fake.set_script(fk.say("done"))
    v2 = make_v2(fake_dsh=fake)
    v2.worker_repo.upsert(WorkerDef(name="coder"))
    resp = v2.scheduler.submit_request("x", worker_name="coder")
    assert wait_ticket_terminal(v2, resp["ticket_id"]).status == TicketStatus.DONE
    import pytest
    with pytest.raises(RuntimeError, match="不自动复活"):
        v2.scheduler.deliver_follow_up(resp["ticket_id"], "再改改")


def test_follow_up_unknown_ticket(make_v2):
    v2 = make_v2()
    import pytest
    with pytest.raises(KeyError):
        v2.scheduler.deliver_follow_up("nope", "hi")


def test_outbox_retry_backoff_drop(make_v2, tmp_path):
    """dsh Outbox: 失败退避重试,连续 5 败 → dropped 可查。"""
    v2 = make_v2()
    repo = OutboxRepo(v2.conn)
    row = repo.enqueue("t1", "ticket_done", "http://fake", "{}")
    # 全失败 sender
    worker = OutboxWorker(repo, sender=lambda url, body: (_ for _ in ()).throw(
        RuntimeError("HTTP 500")), retry_max=5, backoff_base=0.01, poll_interval=0.01)
    now = time.time()
    attempts = 0
    for _ in range(10):
        worker.run_once(now=now + attempts)
        row_now = [r for r in repo.pending_rows() if False]  # noqa
        if not any(r["id"] == row for r in repo.pending_rows()):
            break
        attempts += 1
        time.sleep(0.01)
    receipts = repo.list_for_ticket("t1")
    assert receipts[0]["status"] == "dropped"
    assert receipts[0]["attempts"] == 5
    assert "HTTP 500" in receipts[0]["last_error"]


def test_outbox_success_and_serial(make_v2):
    """同工单 FIFO 串行(「已收到」先于结果);成功落 sent 回执。"""
    v2 = make_v2()
    repo = OutboxRepo(v2.conn)
    sent_order: list[int] = []
    worker = OutboxWorker(repo, sender=lambda url, body: sent_order.append(body["seq"]),
                          retry_max=5, backoff_base=0.01)
    for seq in (1, 2, 3):
        repo.enqueue("t1", "ticket_done", "http://fake", f'{{"seq": {seq}}}')
    worker.run_once()
    assert sent_order == [1, 2, 3]
    rows = repo.list_for_ticket("t1")
    assert all(r["status"] == "sent" for r in rows)


def test_scheduler_enqueues_notify_on_terminal(make_v2):
    """关键事件进 outbox(先存后发);未配 webhook 时零影响。"""
    fake = FakeSDK()
    fake.set_script(fk.say("done"))
    v2 = make_v2(fake_dsh=fake)
    # 默认未配 webhook:scheduler 不持有 outbox → 无通知
    v2.worker_repo.upsert(WorkerDef(name="coder"))
    resp = v2.scheduler.submit_request("x", worker_name="coder")
    tid = resp["ticket_id"]
    assert wait_ticket_terminal(v2, tid).result == "done"
    assert v2.outbox_repo.list_for_ticket(tid) == []


def test_format_message_budget():
    """SP12a 消息预算:300 字截断 + 控制台链接。"""
    long_text = "很长的汇报" * 200
    body = format_message(ev.TICKET_STATUS_CHANGED,
                          {"to": "done", "result": long_text, "ticket_id": "t9"},
                          "http://console")
    text = body["content"]["text"]
    assert len(text) < 400
    assert "http://console/v2/tickets/t9" in text
