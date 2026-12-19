"""群聊守门员 demo:旁听 → 人工转正 → 蒸馏校准 → 自动立项(两周演化)。

产品故事(竞品缺口:所有 IM→工单方案都是"上线即分流+管理员手配静态规则"):
- 第 1 周 observe(旁听): gate 快筛 + 三事实研判 → 真需求记 would_accept(不执行),
  闲聊/咨询/模糊想法拒绝;领导一键转正 3 条 → InboundDistiller 蒸馏出校准规则
  (人可审的 data/memory/inbound/eval_rules.md)
- 转正仪式: 源 mode observe → auto(校准完成才放开自动立项)
- 第 2 周 auto: 已校准类型直接立项(零人工);模糊/新类型仍拒绝(拿不准倾向不行动)

研判/蒸馏用确定性模拟 stub(标注「模拟」),回路/账本/规则文件/工单全是真实现。
幂等: 同线程同文本 trigger 不重放(模拟 external_id 去重),重复执行安全。
"""
from __future__ import annotations

import hashlib
import sys
import threading
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentteam.storage.utils import utcnow_iso as _now  # noqa: E402
from agentteam.v2.domain import events as ev  # noqa: E402
from agentteam.v2.domain.events import TicketStatus  # noqa: E402
from agentteam.v2.domain.mandate import Mandate  # noqa: E402
from agentteam.v2.domain.ticket import Ticket  # noqa: E402
from agentteam.v2.kernel.eval_distill import EvalRules, InboundDistiller  # noqa: E402
from agentteam.v2.kernel.eval_engine import EvalDecision  # noqa: E402
from agentteam.v2.kernel.inbound import InboundEngine  # noqa: E402
from agentteam.v2.sources.protocol import Trigger  # noqa: E402
from agentteam.v2.storage.db import init_db  # noqa: E402
from agentteam.v2.storage.events import EventBus, EventRepo  # noqa: E402
from agentteam.v2.storage.sources import EvaluationRepo, SourceRepo  # noqa: E402
from agentteam.v2.storage.threads import SubscriptionRepo, ThreadRepo  # noqa: E402
from agentteam.v2.storage.tickets import MessageRepo, SessionRepo, TicketRepo  # noqa: E402

TODAY = datetime.now().strftime("%Y-%m-%d")
SRC = "feishu_demo_gate"
DISTILL_ROOT = Path("data/memory_demo_gate/inbound")  # 独立目录,不污染真应用记忆

# —— 模拟研判词表(真实部署 = dsh Judge:Eval 研判 / 蒸馏) ——
CHAT_HINTS = ["谁", "值班", "吃饭", "哈哈", "好了吗", "又崩", "是不是挂", "吗?"]
VAGUE_HINTS = ["漂亮", "好看", "好一点", "优化一下", "看看", "改进下"]
ACTION_VERBS = ["修", "修复", "加", "新增", "导出", "删", "上线", "发布", "定时", "自动"]
RULE_NOUNS = ["登录页", "500", "接口", "CSV", "Excel", "活跃用户数", "日报", "验证码",
              "限流", "注册页", "报表页", "超时"]


class _StubJudge:
    """蒸馏研判模拟:从 prompt 内样本确定性提炼规则(真实部署 = dsh Judge)。

    与真实研判一致:只看 prompt(蒸馏器调用前已取走样本文件内容)。"""

    def structured(self, schema, prompt: str):  # noqa: ANN001
        body = prompt.split("样本:", 1)[-1]
        samples = [ln.strip().lstrip("- ").strip()
                   for ln in body.splitlines() if ln.strip().startswith("- ")]
        rules: list[str] = []
        for s in samples:
            verb = next((v for v in ACTION_VERBS if v in s), None)
            nouns = [n for n in RULE_NOUNS if n in s]
            if verb and nouns:
                rule = f"含实施动词「{verb}」且指向「{'/'.join(nouns[:2])}」的请求应立项"
                if rule not in rules:
                    rules.append(rule)
        if not rules:
            rules = ["含明确验收标准的实施请求应立项"]
        return EvalRules(rules=rules[:8])


class _StubEval:
    """三事实研判模拟:词表启发式 + 校准规则注入(与 EvalEngine 同接口)。"""

    def __init__(self, rules_provider) -> None:
        self._rules_provider = rules_provider

    def evaluate(self, text: str) -> EvalDecision:
        if any(h in text for h in CHAT_HINTS):
            return EvalDecision(accept=False, reason="三事实不成立:无实施意图(闲聊/求助)")
        if any(h in text for h in VAGUE_HINTS):
            return EvalDecision(accept=False, reason="三事实不成立:方向未定(拿不准倾向不行动)")
        for line in (self._rules_provider() or []):
            for kw in line.split("「")[1:]:
                if kw[: kw.index("」")] in text:
                    return EvalDecision(accept=True, reason=f"命中校准规则:{line}")
        if any(v in text for v in ACTION_VERBS):
            return EvalDecision(accept=True, reason="三事实成立(针对本项目/实施意图/方向已定)")
        return EvalDecision(accept=False, reason="三事实不成立(拿不准倾向不行动)")


def _msg(actor: str, text: str) -> Trigger:
    return Trigger(actor=actor, thread_key=f"feishu-chat-{actor}-{hash(text) % 97}",
                   text=text, raw={"demo": True, "channel": "feishu"})


def main() -> None:
    db_path = Path("data/agentteam_v2.db")
    conn = init_db(str(db_path))
    lock = threading.Lock()
    tickets = TicketRepo(conn, lock=lock)
    sessions = SessionRepo(conn, lock=lock)
    messages = MessageRepo(conn, lock=lock)
    events = EventRepo(conn, lock=lock)
    sources = SourceRepo(conn, lock=lock)
    threads = ThreadRepo(conn, lock=lock)
    subs = SubscriptionRepo(conn, lock=lock)
    evaluations = EvaluationRepo(conn, lock=lock)
    bus = EventBus()

    distiller = InboundDistiller(DISTILL_ROOT, _StubJudge(), threshold=3)
    eval_engine = _StubEval(rules_provider=distiller.lines)

    def _submit(text: str, source_name: str, thread_id: str,
                worker_name: str | None) -> dict:
        tid = f"demo_gate_{hashlib.md5(text.encode('utf-8')).hexdigest()[:8]}"
        worker = worker_name or "coder"
        if tickets.get(tid) is None:
            tickets.create(Ticket(
                id=tid, title=text[:24], task=text,
                status=TicketStatus.PENDING, worker_name=worker,
                thread_id=thread_id, repo_path=None, budget_tokens=0,
                mandate=Mandate(basis="inferred", submitted_by=f"source:{source_name}",
                                policy_version="demo-pool-v1", scope=None),
                created_at=_now(), updated_at=_now(),
            ))
            events.insert(tid, ev.TICKET_CREATED,
                          actor=f"source:{source_name}", session_id=None,
                          payload={"via": "inferred", "text": text[:50]})
            subs.bind(tid, thread_id)
        return {"ticket_id": tid, "worker": worker}

    engine = InboundEngine(
        source_repo=sources, thread_repo=threads, evaluation_repo=evaluations,
        eval_engine=eval_engine, event_repo=events, bus=bus,
        submit_from_source=_submit, fanout=None,
        on_confirmed=distiller.record_confirm,
    )

    if sources.get(SRC) is None:
        sources.create(SRC, "webhook",
                       {"mode": "observe", "allowed_actors": ["*"], "keywords": ["*"]})

    def _handle(thread_key: str, actor: str, text: str, week: str) -> dict:
        th = threads.get_or_create(SRC, thread_key)
        dup = conn.execute("SELECT id FROM triggers WHERE thread_id=? AND text=?",
                           (th["id"], text)).fetchone()
        if dup:
            print(f"  (已处理过,幂等跳过) {actor}: {text}")
            return {}
        res = engine.handle(SRC, _msg(actor, text))
        tag = {"accepted": "✓ 自动立项", "would_accept": "👀 旁听(建议立项)",
               "rejected": "✗ 拒绝", "duplicate": "- 去重"}[res.get("decision", "duplicate")]
        tid = res.get("ticket_id", "")
        print(f"  {tag} {actor}: {text[:34]}"
              + (f" → 工单 {tid}" if tid else f"  [{res.get('reason', '')[:28]}]"))
        if res.get("decision") == "would_accept":
            _week1_pending.append(res["evaluation_id"])
        if res.get("decision") == "accepted":
            _auto_tickets.append(tid)
        return res

    _week1_pending: list[str] = []
    _auto_tickets: list[str] = []

    print("════ 第 1 周 · observe 旁听模式(只记录不执行) ════")
    w1 = [
        ("alice", "把登录页 500 报错修掉,验收:该路径返回 200"),
        ("bob", "导出接口加个 CSV 格式,验收:能下载"),
        ("alice", "这周的周报谁来写?"),
        ("bob", "哈哈周末谁值班"),
        ("carol", "帮我把昨天的活跃用户数拉出来看看"),
        ("carol", "把每日活跃用户数自动导出发群里,每天早上九点"),
        ("dave", "系统是不是挂了?登不上去"),
        ("alice", "登录页 500 修好了吗?"),
    ]
    for actor, text in w1:
        _handle("feishu-chat-2001", actor, text, "w1")

    if _week1_pending:
        print("\n── 领导旁听审阅:3 条转正,1 条留在账本 ──")
        confirmed = 0
        for eid in _week1_pending:
            if confirmed < 3:
                res = engine.confirm(eid, confirmed_by="pms_lead")
                confirmed += 1
                print(f"  ✓ 转正 → 工单 {res['ticket_id']}(pending,承接人开始处理)")
            else:
                print(f"  · 暂不转正,留观察账本({eid[:12]}…)")
        rules = distiller.maybe_distill()
        print(f"\n── 蒸馏({distiller.pending_count()} 条样本待蒸馏,阈值 3)──")
        if rules:
            for r in rules:
                print(f"  规则: {r}")
            print(f"  → 已写入 {DISTILL_ROOT / 'eval_rules.md'}(人可审可改)")
        else:
            print("  样本未达阈值,规则保持不变")

        print("\n── 转正仪式:源 observe → auto(校准完成,放开自动立项)──")
        sources.update(SRC, {"mode": "auto", "allowed_actors": ["*"], "keywords": ["*"]})
        print("  ✓ feishu_demo_gate mode=auto")

    print("\n════ 第 2 周 · auto 模式(已校准类型零人工) ════")
    w2 = [
        ("alice", "把注册页手机号验证码 60s 限流问题修一下"),
        ("bob", "报表页加个导出 Excel"),
        ("dave", "今天食堂吃什么"),
        ("carol", "能不能把首页改漂亮点?"),
        ("bob", "服务器又崩了!!!"),
    ]
    for actor, text in w2:
        _handle("feishu-chat-2002", actor, text, "w2")

    # —— 旁听周报工单(复用晨报落库模式) ——
    stats = conn.execute(
        "SELECT decision, COUNT(*) FROM evaluations e "
        "JOIN triggers t ON e.trigger_id = t.id "
        "JOIN threads th ON t.thread_id = th.id "
        "WHERE th.source = ? GROUP BY decision", (SRC,)).fetchall()
    stat_map = dict(stats)
    report = "\n".join([
        f"# 群聊守门员 · 旁听周报 · {TODAY}",
        "",
        "## 漏斗统计(模拟数据,回路为真实实现)",
        f"- 第 1 周(observe): 处理 8 条,建议立项 3 条,拒绝 5 条;领导转正 3 条",
        f"- 第 2 周(auto): 已校准类型自动立项 **{len(_auto_tickets)}** 条,人工介入 **0** 次",
        f"- 全程闲聊/咨询误立项: **0** 条(两周 8 条拒绝全部拦住)",
        "",
        "## 校准规则(蒸馏产物,人可审)",
        *(f"- {r}" for r in (distiller.lines() or [])),
        "",
        "## 设计红线",
        "- 观察模式默认:主动行为先记录不执行,人工确认才转正",
        "- 拿不准倾向不行动:模糊请求(改漂亮点)即使 auto 模式也不立项",
        "- 校准规则是人工确认的蒸馏,不是管理员手配的静态规则",
    ])
    rid = f"demo_gate_report_{TODAY.replace('-', '')}"
    if tickets.get(rid) is None:
        tickets.create(Ticket(
            id=rid, title=f"群聊守门员旁听周报 {TODAY}",
            task="汇总守门员两周漏斗与校准规则。",
            status=TicketStatus.DONE, worker_name="reviewer",
            thread_id=None, repo_path=None, budget_tokens=0,
            mandate=Mandate(basis="explicit", submitted_by="source:chat_gate_demo",
                            policy_version="demo-pool-v1", scope=None),
            result=report, created_at=_now(), updated_at=_now(), ended_at=_now(),
        ))
    print("\n" + report)
    print(f"\n✓ 周报工单: {rid};转正/自动立项工单见 demo_gate_*(pending,控制台可见)")
    conn.close()


if __name__ == "__main__":
    main()
