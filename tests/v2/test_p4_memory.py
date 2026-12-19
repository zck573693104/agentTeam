"""P4 学习闭环测试:终态复盘蒸馏 → 文件式记忆 → 注入 → 技能晋升(FakeSDK 工人执行 + FakeJudge 复盘)。

工人执行走 dsh 假 SDK(tests/dsh/fake_sdk.py);复盘蒸馏走 Judge(FakeJudge 按序吐应答)。
"""
from __future__ import annotations

import time
from pathlib import Path

from agentteam.v2.domain import events as ev
from agentteam.v2.domain.events import TicketStatus
from agentteam.v2.domain.worker import WorkerDef
from agentteam.v2.kernel.memory import LessonDraft, MemoryStore
from agentteam.v2.kernel.postmortem import LessonItem, PostmortemResult, SkillProposal
from agentteam.v2.kernel.skills import parse_frontmatter
from tests.dsh import fake_sdk as fk
from tests.dsh.fake_judge import FakeJudge
from tests.dsh.fake_sdk import FakeSDK
from tests.v2.conftest import wait_ticket_terminal


def _add_worker(v2, name="coder", **kw):
    v2.worker_repo.upsert(WorkerDef(name=name, **kw))
    return name


def _wait_until(cond, what: str, timeout: float = 5.0) -> None:
    """轮询直到条件成立(复盘在独立线程池,需等待)。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return
        time.sleep(0.05)
    raise TimeoutError(f"{what} not seen in {timeout}s")


def _wait_for_event(v2, ticket_id: str, event_type: str, timeout: float = 5.0) -> dict:
    """轮询事件流直到出现指定事件(复盘在独立线程池,需等待)。"""
    _wait_until(
        lambda: any(e["type"] == event_type for e in v2.event_repo.list_after(ticket_id)),
        f"{event_type} for ticket {ticket_id}", timeout,
    )
    return next(e for e in v2.event_repo.list_after(ticket_id) if e["type"] == event_type)


def _tool_then_done(text: str = "done") -> tuple:
    """一次「工具调用 + 收尾」的脚本:投影出 5 行 transcript(> _MIN_MESSAGES),确保触发复盘。"""
    return (fk.use("write", {"path": "a.txt", "content": "x"}, result="Wrote a.txt"),
            fk.say(text))


def _spy_postmortem(v2) -> list[str]:
    """给 postmortem.run 记一笔调用:「复盘没发生」要等它真正跑过这一单才算数,不靠 sleep 蒙窗口。"""
    seen: list[str] = []
    original = v2.postmortem.run

    def run(ticket_id: str) -> None:
        try:
            original(ticket_id)
        finally:
            seen.append(ticket_id)

    v2.postmortem.run = run
    return seen


def test_done_ticket_distills_lesson(make_v2, tmp_path: Path):
    mem = tmp_path / "memory"
    llm = FakeJudge()
    llm.set_structured_responses([PostmortemResult(
        outcome_summary="完成",
        lessons=[LessonItem(condition="写文件前先确认目录存在", lesson="先 list_dir 再 write_file",
                            scope="global")],
    )])
    fake = FakeSDK()
    fake.set_script(*_tool_then_done())
    v2 = make_v2(llm, memory_dir=mem, fake_dsh=fake)
    _add_worker(v2)
    resp = v2.scheduler.submit_request("写 a.txt", worker_name="coder")
    assert wait_ticket_terminal(v2, resp["ticket_id"]).status == TicketStatus.DONE
    event = _wait_for_event(v2, resp["ticket_id"], ev.POSTMORTEM_COMPLETED)
    assert event["payload"]["lesson_count"] == 1
    # L2 教训文件 + L0 索引落盘
    lesson_files = list((mem / "lessons").glob("les_*.md"))
    assert len(lesson_files) == 1
    text = lesson_files[0].read_text(encoding="utf-8")
    assert "list_dir" in text and "use_count: 0" in text
    index = (mem / "lessons" / "_index.md").read_text(encoding="utf-8")
    assert "- les_" in index


def test_postmortem_dedup_merges_identical_lesson(make_v2, tmp_path: Path):
    mem = tmp_path / "memory"
    same = LessonItem(condition="运行测试前先清理产物目录", lesson="先清 dist 再构建",
                      scope="global")
    llm = FakeJudge()
    llm.set_structured_responses([
        PostmortemResult(lessons=[same]), PostmortemResult(lessons=[same]),
    ])
    fake = FakeSDK()
    fake.set_script(*_tool_then_done())
    fake.add_script(*_tool_then_done())
    v2 = make_v2(llm, memory_dir=mem, fake_dsh=fake)
    _add_worker(v2)
    # 顺序提交(共享 FakeJudge 队列,并发会交错消费响应;复盘等待保证确定性)
    ids = []
    for _ in range(2):
        tid = v2.scheduler.submit_request("x", worker_name="coder")["ticket_id"]
        assert wait_ticket_terminal(v2, tid).status == TicketStatus.DONE
        _wait_for_event(v2, tid, ev.POSTMORTEM_COMPLETED)
        ids.append(tid)
    # 同文判重 → 合并,不重复立项
    assert len(list((mem / "lessons").glob("les_*.md"))) == 1


def test_failed_ticket_also_distills(make_v2, tmp_path: Path):
    mem = tmp_path / "memory"
    llm = FakeJudge()
    llm.set_structured_responses([PostmortemResult(
        outcome_summary="失败",
        lessons=[LessonItem(condition="步数快用完时", lesson="先规划再动手,一步到位少试错",
                            scope="global")],
    )])
    # max_iterations=1 且脚本要连调两次工具 → 第 2 步一开工就迭代耗尽 FAILED
    fake = FakeSDK()
    fake.set_script(fk.use("read", {"path": "a.py"}), fk.use("read", {"path": "b.py"}),
                    fk.say("never"))
    v2 = make_v2(llm, memory_dir=mem, fake_dsh=fake)
    _add_worker(v2, max_iterations=1)
    resp = v2.scheduler.submit_request("x", worker_name="coder")
    t = wait_ticket_terminal(v2, resp["ticket_id"])
    assert t.status == TicketStatus.FAILED and "迭代耗尽" in t.result
    _wait_for_event(v2, resp["ticket_id"], ev.POSTMORTEM_COMPLETED)
    assert len(list((mem / "lessons").glob("les_*.md"))) == 1


def test_trivial_session_skips_postmortem(make_v2, tmp_path: Path):
    """直答会话(system+user+终答 = 3 行)不值得蒸馏 → 无 postmortem 事件。"""
    mem = tmp_path / "memory"
    fake = FakeSDK()
    fake.set_script(fk.say("done"))
    v2 = make_v2(memory_dir=mem, fake_dsh=fake)
    _add_worker(v2)
    seen = _spy_postmortem(v2)
    resp = v2.scheduler.submit_request("x", worker_name="coder")
    tid = resp["ticket_id"]
    wait_ticket_terminal(v2, tid)
    # 等异步复盘真正跑过这一单,再看它确实什么都没留下
    _wait_until(lambda: tid in seen, f"postmortem run for {tid}")
    types = [e["type"] for e in v2.event_repo.list_after(tid)]
    assert ev.POSTMORTEM_COMPLETED not in types and ev.POSTMORTEM_FAILED not in types
    assert not list((mem / "lessons").glob("les_*.md"))


def test_memory_injected_into_worker_prompt(make_v2, tmp_path: Path):
    mem = tmp_path / "memory"
    MemoryStore(mem).add_lessons(None, [
        LessonDraft(condition="在该仓库跑测试要加 -x", lesson="pytest -x 防止超时"),
    ])
    fake = FakeSDK()
    fake.set_script(fk.say("done"))
    v2 = make_v2(memory_dir=mem, fake_dsh=fake)
    _add_worker(v2)
    resp = v2.scheduler.submit_request("跑一下测试", worker_name="coder")
    tid = resp["ticket_id"]
    wait_ticket_terminal(v2, tid)
    # 角色卡 = dsh system-prompt.personaPrefix:transcript 的 system 行是它的投影
    msgs = v2.message_repo.list_for_session(v2.session_repo.list_for_ticket(tid)[0]["id"])
    system = msgs[0]["content"]
    assert msgs[0]["role"] == "system"
    assert "【历史教训】" in system and "pytest -x" in system
    # 同一份角色卡写进该工单的 dsh 启动补丁(真正注入模型的位置)
    patch = (tmp_path / "dsh_home" / "patches" / f"{tid}.cordis.yml").read_text(encoding="utf-8")
    assert "【历史教训】" in patch and "pytest -x" in patch
    # 命中即计数(record_use)
    lesson_file = next((mem / "lessons").glob("les_*.md"))
    assert "use_count: 1" in lesson_file.read_text(encoding="utf-8")


def test_skill_proposal_promote_and_reject(make_v2, tmp_path: Path):
    mem = tmp_path / "memory"
    llm = FakeJudge()
    llm.set_structured_responses([
        PostmortemResult(outcome_summary="ok", skill_proposal=SkillProposal(
            name="Deploy Check!", content="# deploy check\n1. 先跑测试\n2. 再发布",
            summary="部署前自检流程")),
        PostmortemResult(outcome_summary="ok", skill_proposal=SkillProposal(
            name="another one", content="# another\n流程 B", summary="另一流程")),
    ])
    fake = FakeSDK()
    fake.set_script(*_tool_then_done())
    fake.add_script(*_tool_then_done())
    v2 = make_v2(llm, memory_dir=mem, fake_dsh=fake)
    _add_worker(v2)
    # 顺序提交(原因同上:共享 FakeJudge 队列需确定性消费)
    ids = []
    for _ in range(2):
        tid = v2.scheduler.submit_request("x", worker_name="coder")["ticket_id"]
        assert wait_ticket_terminal(v2, tid).status == TicketStatus.DONE
        _wait_for_event(v2, tid, ev.POSTMORTEM_COMPLETED)
        ids.append(tid)
    proposals = [a for a in v2.attention_repo.list_by_status("pending")
                 if a["type"] == "proposal"]
    assert len(proposals) == 2
    # 工单已终态:提案决定不恢复会话、不改工单状态(dsh 状态机红线)
    status_before = v2.ticket_repo.get(ids[0]).status
    v2.scheduler.resume_attention(proposals[0]["id"], decision="approve", decided_by="test")
    assert v2.ticket_repo.get(ids[0]).status == status_before
    # 批准 → 写进技能库(dsh 的技能根目录;名字收敛,带 frontmatter)
    library = v2.skill_loader.skills_dir
    assert library == tmp_path / "dsh_home" / "skills"
    promoted = library / "deploy-check.md"
    assert promoted.exists()
    assert "deploy-check" in v2.skill_loader.list_available()
    meta, body = parse_frontmatter(promoted.read_text(encoding="utf-8"))
    assert meta["name"] == "deploy-check" and meta["description"] == "部署前自检流程"
    assert body.startswith("# deploy check")
    # 拒绝 → 不落盘
    v2.scheduler.resume_attention(proposals[1]["id"], decision="reject", decided_by="test")
    assert not (library / "another-one.md").exists()
    decided = {a["id"]: a["decision"] for a in v2.attention_repo.list_by_status("decided")}
    assert decided[proposals[0]["id"]] == "approve"
    assert decided[proposals[1]["id"]] == "reject"


def test_postmortem_llm_failure_isolated(make_v2, tmp_path: Path):
    """复盘 LLM 失败 → postmortem_failed 事件;工单状态与记忆库零污染。"""
    mem = tmp_path / "memory"
    llm = FakeJudge()  # 队列空 → structured 抛 IndexError
    fake = FakeSDK()
    fake.set_script(*_tool_then_done())
    v2 = make_v2(llm, memory_dir=mem, fake_dsh=fake)
    _add_worker(v2)
    resp = v2.scheduler.submit_request("x", worker_name="coder")
    assert wait_ticket_terminal(v2, resp["ticket_id"]).status == TicketStatus.DONE
    _wait_for_event(v2, resp["ticket_id"], ev.POSTMORTEM_FAILED)
    assert not list((mem / "lessons").glob("les_*.md"))


def test_recall_prefers_repo_scope_and_no_hit_is_empty(tmp_path: Path):
    store = MemoryStore(tmp_path / "memory")
    store.add_lessons(None, [
        LessonDraft(condition="git pull 前先 stash", lesson="stash 后 pull"),
    ])
    store.add_lessons("D:/proj/alpha", [
        LessonDraft(condition="alpha 仓库构建用 build.cmd", lesson="build.cmd --fast"),
    ])
    # 仓库级命中且排前(相关性 + repo 加权)
    r = store.recall("alpha 仓库怎么构建", repo_path="D:/proj/alpha")
    assert r.block and "build.cmd" in r.block.splitlines()[1]
    assert len(r.ids) == 1
    # 零命中 → 空块(不注入噪音)
    r2 = store.recall("完全无关的任务文本", repo_path=None)
    assert r2.block == "" and r2.ids == []
    # L0 摘要供 Router/复盘判重
    assert any("build.cmd" in line for line in store.l0_lines("D:/proj/alpha"))


def test_aux_model_used_for_postmortem(make_v2, tmp_path: Path):
    """复盘蒸馏走轻量辅助模型的研判进程(README「轻量模型」设计意图兑现);主模型不被征用。"""
    mem = tmp_path / "memory"
    main, aux = FakeJudge(), FakeJudge()
    aux.set_structured_responses([PostmortemResult(
        lessons=[LessonItem(condition="c", lesson="l", scope="global")])])
    fake = FakeSDK()
    fake.set_script(*_tool_then_done())
    v2 = make_v2(main, aux_judge=aux, memory_dir=mem, fake_dsh=fake)
    _add_worker(v2)
    resp = v2.scheduler.submit_request("x", worker_name="coder")  # 显式派工 → 不经 Router
    wait_ticket_terminal(v2, resp["ticket_id"])
    _wait_for_event(v2, resp["ticket_id"], ev.POSTMORTEM_COMPLETED)
    assert len(aux.calls) == 1
    assert main.calls == []  # 工人在 dsh 上执行,主模型的研判一次都没被调用
