"""模拟部门晨报生成(P7 demo):逐人事实 + 红旗检测 + 催办草稿落审批。

数据来源:
- 工单统计: data/agentteam_v2.db 真实数据(TicketRepo.daily_stats)
- 禅道/考勤/代码: 渠道未接入,用确定性模拟数据(按人名哈希稳定生成,标注「模拟」)

产出:
1. 终端打印部门报告(逐人事实 / 关注红旗 / 催办待审批)
2. 每部门落为晨报工单(done,worker=部门领导),控制台工单详情/组织过滤可见
3. 催办级红旗 → 每人一条催办消息草稿,落为领导名下 waiting_human 工单
   (审批通过后经 outbox webhook 发送;demo 不真发)
幂等: 固定工单 id(重复执行不重复立项,内容变化时重写 result)。

设计红线(管理副驾驶,不是 AI 主管):
- 红旗只报事实,每条带证据回溯,不做绩效评级;
- 催办消息必须经领导审批(waiting_human)后才可发出。
"""
from __future__ import annotations

import hashlib
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentteam.storage.utils import utcnow_iso as _now  # noqa: E402
from agentteam.v2.domain import events as ev  # noqa: E402
from agentteam.v2.domain.events import SessionStatus, TicketStatus  # noqa: E402
from agentteam.v2.domain.mandate import Mandate  # noqa: E402
from agentteam.v2.domain.ticket import Ticket  # noqa: E402
from agentteam.v2.kernel.workspace import WorkspaceManager  # noqa: E402
from agentteam.v2.storage.db import init_db  # noqa: E402
from agentteam.v2.storage.events import EventRepo  # noqa: E402
from agentteam.v2.storage.org import OrgRepo  # noqa: E402
from agentteam.v2.storage.tickets import MessageRepo, SessionRepo, TicketRepo  # noqa: E402
from agentteam.v2.storage.workers import WorkerRepo  # noqa: E402

TODAY = datetime.now().strftime("%Y-%m-%d")

STALL_TITLES = ["支付对账单导出", "报表权限优化", "接口异常修复",
                "数据迁移脚本", "监控告警改造"]


def _stable(name: str, salt: str, lo: int, hi: int) -> int:
    """按人名确定性生成模拟数(重复执行结果一致)。"""
    h = int(hashlib.md5(f"{name}:{salt}".encode("utf-8")).hexdigest()[:8], 16)
    return lo + h % (hi - lo + 1)


def _mock_person(name: str) -> dict:
    """禅道/代码/考勤结构化模拟事实(渠道未接入;接入后由 webhook/MCP 真实数据替换)。"""
    stall_days = _stable(name, "stall_days", 0, 9)
    commits = _stable(name, "commits", 0, 6)
    return {
        "zen_done": _stable(name, "zen_done", 0, 3),
        "zen_doing": _stable(name, "zen_doing", 1, 4),
        "zen_block": _stable(name, "zen_block", 0, 1),
        "commits": commits,
        "prs": _stable(name, "prs", 0, 2),
        "late": _stable(name, "late", 0, 1),
        # 零提交时的连续零提交天数(口径: 含昨日在内)
        "zero_streak": _stable(name, "zero_streak", 2, 5) if commits == 0 else 0,
        # 停滞任务: 停滞天数 >=4 视为红旗
        "stalled": (
            {"id": f"T2{_stable(name, 'stall_id', 10, 99)}",
             "title": STALL_TITLES[_stable(name, "stall_t", 0, len(STALL_TITLES) - 1)],
             "days": stall_days,
             "last": (datetime.now() - timedelta(days=stall_days)).strftime("%m-%d")}
            if stall_days >= 4 else None
        ),
    }


def _red_flags(name: str, facts: dict, s: dict) -> list[dict]:
    """工单真实统计 + 渠道模拟事实 → 结构化红旗。

    每条: {kind, level(关注|催办), fact(带证据), trace(回溯链)}。
    只报事实不做评级;只有「催办」级进入审批草稿。"""
    flags: list[dict] = []
    failed = s.get("failed", 0)
    waiting = s.get("waiting_human", 0)
    if failed:
        flags.append({"kind": "工单", "level": "关注",
                      "fact": f"近 24h 有 {failed} 单失败",
                      "trace": "工单列表按人过滤 failed 状态"})
    if waiting:
        flags.append({"kind": "工单", "level": "关注",
                      "fact": f"{waiting} 单等待人工决策",
                      "trace": "注意件收件箱"})
    st = facts["stalled"]
    if st:
        flags.append({"kind": "禅道", "level": "催办",
                      "fact": f"任务「{st['id']} {st['title']}」自 {st['last']} 起 {st['days']} 天未更新",
                      "trace": f"禅道任务 {st['id']} 最后修改时间"})
    if facts["zen_block"]:
        flags.append({"kind": "禅道", "level": "关注",
                      "fact": f"有 {facts['zen_block']} 项任务阻塞,需协调资源",
                      "trace": "禅道 blocked 状态任务"})
    if facts["commits"] == 0 and facts["zero_streak"] >= 3:
        flags.append({"kind": "代码", "level": "催办",
                      "fact": f"昨日 0 次提交,已连续 {facts['zero_streak']} 天",
                      "trace": "git log 按作者过滤近 N 天"})
    elif facts["commits"] == 0:
        flags.append({"kind": "代码", "level": "关注",
                      "fact": "昨日 0 次提交",
                      "trace": "git log 按作者过滤昨日"})
    if facts["late"]:
        flags.append({"kind": "考勤", "level": "关注",
                      "fact": f"昨日迟到 {facts['late']} 次",
                      "trace": "考勤打卡记录"})
    return flags


def _facts_text(name: str, facts: dict) -> str:
    zen = f"已完成 {facts['zen_done']} / 进行中 {facts['zen_doing']}"
    if facts["zen_block"]:
        zen += f" / **阻塞 {facts['zen_block']}**(模拟)"
    att = "正常" if not facts["late"] else f"迟到 {facts['late']} 次(模拟)"
    return (
        f"- 禅道任务: {zen}\n"
        f"- 代码: 昨日提交 {facts['commits']} 次,待审 PR {facts['prs']} 个(模拟)\n"
        f"- 考勤: {att}"
    )


def _nudge_draft(name: str, dept: str, flags: list[dict]) -> str:
    """催办消息草稿(以领导口吻;事实行 + 请求动作 + 截止)。"""
    facts = [f"- {f['fact']}({f['kind']},证据: {f['trace']})" for f in flags]
    return "\n".join([
        f"**{name} 你好:**",
        "",
        "晨报巡检发现以下情况需要更新进展:",
        *facts,
        "",
        "- 请今日下班前在对应系统更新进展;如有阻塞,请写明原因与所需支持,我会安排协调。",
        "",
        f"_本消息由 {dept} 晨报 agent 拟稿,经领导审批后通过飞书(outbox)发送。禅道/代码为模拟数据。_",
    ])


def _dept_report(dept: str, members: list[tuple[str, str]], stats: dict,
                 lead: str | None, facts_map: dict[str, dict],
                 flags_map: dict[str, list[dict]],
                 nudge_ids: dict[str, str]) -> str:
    """单个部门的晨报(markdown)。members: (worker_name, 组名) 已去重。"""
    lines = [f"# {dept} 晨报 · {TODAY}", ""]
    y_done = sum(s.get("done", 0) for n, _ in members for s in [stats.get(n, {})])
    y_fail = sum(s.get("failed", 0) for n, _ in members for s in [stats.get(n, {})])
    y_cancel = sum(s.get("cancelled", 0) for n, _ in members for s in [stats.get(n, {})])
    active = sum(s.get("pending", 0) + s.get("running", 0) + s.get("waiting_human", 0)
                 for n, _ in members for s in [stats.get(n, {})])
    lines += [
        "## 总览",
        f"- 近 24 小时工单: 完成 **{y_done}** / 失败 **{y_fail}** / 取消 {y_cancel};当前在途 **{active}**",
        f"- 部门负责人: {lead or '—'}(本报告由 cron 晨报流程生成,外部渠道数据为模拟)",
        "",
        "## 逐人情况",
    ]
    watch: list[str] = []
    nudge: list[tuple[str, list[dict]]] = []
    current_group: str | None = None
    for name, group in members:
        if group != current_group:
            lines.append(f"### {group or '部门直属'}")
            current_group = group
        s = stats.get(name, {})
        failed = s.get("failed", 0)
        doing = s.get("pending", 0) + s.get("running", 0)
        waiting = s.get("waiting_human", 0)
        line = f"- **{name}**: 近24h完成 {s.get('done', 0)} / 失败 {failed};在途 {doing}"
        if waiting:
            line += f";等待人工 {waiting}(注意件待处理)"
        lines.append(line)
        lines.append(_facts_text(name, facts_map[name]))
        person_flags = flags_map.get(name, [])
        watch.extend(f"{name}: {f['fact']}" for f in person_flags if f["level"] == "关注")
        person_nudge = [f for f in person_flags if f["level"] == "催办"]
        if person_nudge:
            nudge.append((name, person_nudge))

    lines += ["", "## 催办待审批"]
    if nudge:
        for name, person_nudge in nudge:
            brief = ";".join(f["fact"] for f in person_nudge)
            lines.append(f"- **{name}**: {brief}")
            lines.append(f"  - 草稿工单 `{nudge_ids[name]}`(待审批,通过后经飞书发送)")
    else:
        lines.append("- 今日无需催办")

    lines += ["", "## 风险与建议(关注级,仅事实)"]
    if watch:
        lines += [f"- {r}" for r in watch]
    else:
        lines.append("- 无异常,按计划推进")
    lines.append("- 数据口径: 工单=AgentTeam 真实统计;禅道/代码/考勤=模拟(渠道未接入)")
    lines.append("- 设计红线: 红旗仅报事实不评级;催办必须领导审批后发出")
    return "\n".join(lines)


def main() -> None:
    db_path = Path("data/agentteam_v2.db")
    conn = init_db(str(db_path))
    lock = threading.Lock()
    tickets = TicketRepo(conn, lock=lock)
    sessions = SessionRepo(conn, lock=lock)
    messages = MessageRepo(conn, lock=lock)
    events = EventRepo(conn, lock=lock)
    workers = WorkerRepo(conn, lock=lock)
    org = OrgRepo(conn, lock=lock)
    workspaces = WorkspaceManager(db_path.parent / "workspaces")

    # 近 24 小时窗口(本地时区)
    local_now = datetime.now().astimezone()
    y0 = local_now - timedelta(hours=24)
    stats = tickets.daily_stats(y0.astimezone(timezone.utc).isoformat(),
                                local_now.astimezone(timezone.utc).isoformat())

    all_workers = workers.list_all()
    reports: list[tuple[str, str, str]] = []  # (dept_id, dept_name, report)
    nudge_count = 0

    for dept in org.tree():
        lead = next((w.name for w in all_workers if w.org_node_id == dept["id"]), None)
        seen: set[str] = set()
        members: list[tuple[str, str]] = []

        def walk(node: dict, group_name: str | None) -> None:
            for w in all_workers:
                if w.org_node_id == node["id"] and w.name != lead and w.name not in seen:
                    seen.add(w.name)
                    members.append((w.name, group_name or "部门直属"))
            for c in node.get("children") or []:
                walk(c, c["name"])

        walk(dept, "部门直属")
        if not members and not lead:
            continue

        facts_map = {n: _mock_person(n) for n, _ in members}
        flags_map = {n: _red_flags(n, facts_map[n], stats.get(n, {}))
                     for n, _ in members}

        # —— 催办草稿工单(每人一条,waiting_human,幂等) ——
        nudge_ids: dict[str, str] = {}
        if lead:
            for name, _ in members:
                person_nudge = [f for f in flags_map.get(name, []) if f["level"] == "催办"]
                if not person_nudge:
                    continue
                draft = _nudge_draft(name, dept["name"], person_nudge)
                tid = f"demo_nudge_{dept['id']}_{name}_{TODAY.replace('-', '')}"
                nudge_ids[name] = tid
                nudge_count += 1
                existing = tickets.get(tid)
                if existing is not None and existing.result != draft:
                    conn.execute(
                        "UPDATE tickets SET result = ?, updated_at = ? WHERE id = ?",
                        (draft, _now(), tid),
                    )
                    conn.commit()
                    print(f"✓ 已更新催办草稿: {tid}")
                if existing is None:
                    tickets.create(Ticket(
                        id=tid,
                        title=f"催办审批: {name}({len(person_nudge)} 条红旗)",
                        task="基于晨报红旗生成催办消息草稿;"
                             "审批通过后经 outbox webhook 发送给本人(demo 不真发)。",
                        status=TicketStatus.WAITING_HUMAN, worker_name=lead,
                        thread_id=None, repo_path=None, budget_tokens=0,
                        mandate=Mandate(basis="explicit", submitted_by="source:briefing",
                                        policy_version="demo-pool-v1", scope=None),
                        result=draft, created_at=_now(), updated_at=_now(),
                    ))
                    sid = f"demo_s_{tid}"
                    ws = workspaces.for_ticket(tid)
                    sessions.create(sid, tid, lead or "reviewer", str(ws), 6,
                                    {"provider": "qwen", "name": "qwen-max"})
                    sessions.cas_status(sid, SessionStatus.RUNNING, SessionStatus.WAITING_HUMAN)
                    messages.append(sid, "system", "你是部门领导…(催办审批 demo)")
                    messages.append(sid, "user",
                                    f"{name} 触发 {len(person_nudge)} 条催办级红旗,拟催办消息草稿待你审批。")
                    messages.append(sid, "assistant", draft)
                    for etype, payload in [
                        (ev.TICKET_CREATED, {"title": f"催办审批: {name}", "worker": lead,
                                             "via": "briefing_nudge"}),
                        (ev.TICKET_DISPATCHED, {"worker": lead,
                                                "note": "晨报红旗催办草稿,待领导审批"}),
                        (ev.TICKET_STATUS_CHANGED, {"to": "waiting_human"}),
                    ]:
                        events.insert(tid, etype, actor="postmortem", session_id=sid,
                                      payload=payload)

        report = _dept_report(dept["name"], members, stats, lead,
                              facts_map, flags_map, nudge_ids)
        reports.append((dept["id"], dept["name"], report))

        tid = f"demo_brief_{dept['id']}_{TODAY.replace('-', '')}"
        existing = tickets.get(tid)
        if existing is not None and existing.result != report:
            # 报告口径/数据更新 → 重写结果(工单壳复用,保持幂等)
            conn.execute(
                "UPDATE tickets SET result = ?, updated_at = ? WHERE id = ?",
                (report, _now(), tid),
            )
            conn.commit()
            print(f"✓ 已更新晨报工单: {tid[:30]}")
        if existing is None:
            tickets.create(Ticket(
                id=tid, title=f"{dept['name']}晨报 {TODAY}",
                task=f"生成 {dept['name']} {TODAY} 晨报:按下属逐人汇总昨日工单/禅道/代码/考勤,"
                     f"输出红旗与催办草稿(催办另行立项待审批)。",
                status=TicketStatus.DONE, worker_name=lead,
                thread_id=None, repo_path=None, budget_tokens=0,
                mandate=Mandate(basis="explicit", submitted_by="source:briefing",
                                policy_version="demo-pool-v1", scope=None),
                result=report, created_at=_now(), updated_at=_now(), ended_at=_now(),
            ))
            sid = f"demo_s_{tid}"
            ws = workspaces.for_ticket(tid)
            sessions.create(sid, tid, lead or "reviewer", str(ws), 6,
                            {"provider": "qwen", "name": "qwen-max"})
            sessions.cas_status(sid, SessionStatus.RUNNING, SessionStatus.DONE)
            messages.append(sid, "system", "你是部门领导…(晨报 demo)")
            messages.append(sid, "user", f"生成 {dept['name']} 今日晨报。")
            messages.append(sid, "assistant", report)
            for etype, payload in [
                (ev.TICKET_CREATED, {"title": f"{dept['name']}晨报", "worker": lead,
                                     "via": "explicit"}),
                (ev.TICKET_DISPATCHED, {"worker": lead, "note": "cron 晨报(模拟数据版)"}),
                (ev.TICKET_STATUS_CHANGED, {"to": "running"}),
                (ev.TICKET_STATUS_CHANGED, {"to": "done"}),
            ]:
                events.insert(tid, etype, actor="postmortem", session_id=sid, payload=payload)

    for _, dept_name, report in reports:
        print(report)
        print("\n" + "=" * 60 + "\n")
    print(f"✓ {len(reports)} 份部门晨报已生成,工单 id: demo_brief_<部门>_{TODAY.replace('-', '')}")
    print(f"✓ {nudge_count} 条催办草稿已落审批,工单 id: demo_nudge_<部门>_<人>_{TODAY.replace('-', '')}(waiting_human)")
    conn.close()


if __name__ == "__main__":
    main()
