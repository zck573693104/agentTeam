"""v2 组件容器:一次装配,API/测试共用(对照 v1 server.py 20 组件散装装配的教训)。"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from agentteam.logging_config import get_logger
from agentteam.v2.kernel.dsh import (
    DEFAULT_MODEL,
    DEFAULT_PROVIDER,
    DshJudge,
    Judge,
    ModelRoute,
    RuntimeConfig,
    RuntimeFactory,
    sweep_judge_sessions,
)
from agentteam.v2.kernel.eval_engine import EvalEngine
from agentteam.v2.kernel.inbound import InboundEngine
from agentteam.v2.kernel.memory import MemoryStore
from agentteam.v2.kernel.postmortem import PostmortemEngine
from agentteam.v2.kernel.scheduler import Scheduler
from agentteam.v2.kernel.skills import SkillLoader, seed_skills
from agentteam.v2.notify.outbox import OutboxWorker
from agentteam.v2.storage.attentions import AttentionRepo
from agentteam.v2.storage.db import init_db
from agentteam.v2.storage.events import EventBus, EventRepo
from agentteam.v2.storage.outbox import OutboxRepo
from agentteam.v2.storage.org import OrgRepo
from agentteam.v2.storage.sources import EvaluationRepo, SourceRepo
from agentteam.v2.storage.threads import SubscriptionRepo, ThreadRepo
from agentteam.v2.storage.tickets import MessageRepo, SessionRepo, TicketRepo
from agentteam.v2.storage.workers import WorkerRepo

logger = get_logger("v2.api.deps")


@dataclass
class V2Components:
    """v2 全部组件的持有者。"""

    conn: object
    lock: threading.Lock
    judge: Judge                # Router 派工研判
    aux_judge: Judge            # Eval / 蒸馏 / 复盘(未单配轻量模型时与 judge 是同一个)
    runtimes: RuntimeFactory
    skill_loader: SkillLoader
    worker_repo: WorkerRepo
    ticket_repo: TicketRepo
    session_repo: SessionRepo
    message_repo: MessageRepo
    event_repo: EventRepo
    attention_repo: AttentionRepo
    thread_repo: ThreadRepo
    subscription_repo: SubscriptionRepo
    outbox_repo: OutboxRepo
    outbox_worker: OutboxWorker
    source_repo: SourceRepo
    evaluation_repo: EvaluationRepo
    inbound_engine: InboundEngine
    source_daemon: object | None
    bus: EventBus
    scheduler: Scheduler
    default_model: ModelRoute    # 工人未指定模型时的 dsh 路由
    aux_model: ModelRoute | None
    memory_store: MemoryStore | None
    postmortem: PostmortemEngine | None
    distiller: object | None
    org_repo: OrgRepo


def create_v2_components(
    *,
    db_path: str,
    workspace_root: Path,
    judge: Judge | None = None,            # 研判替身注入点(测试用);None = dsh Judge
    aux_judge: Judge | None = None,        # 同上;None = 轻量模型单配时另起一个,否则与 judge 共用
    runtime_factory: RuntimeFactory | None = None,
    dsh_home: Path | None = None,
    dsh_profile: str = "sdk",
    dsh_permission_mode: str = "workspace-write",
    dsh_shell: str = "auto",
    dsh_git_bash_dir: str = "",
    dsh_request_timeout_seconds: float = 0.0,
    dsh_initialize_timeout_seconds: float = 60.0,
    dsh_judge_profile: str = "sdk-minimal",
    dsh_judge_reasoning_effort: str = "low",
    dsh_judge_max_tokens: int = 0,
    dsh_judge_session_retention_days: int = 7,   # 研判 session 落盘保留天数;0 = 不清理
    skills_dir: Path | None = None,       # 随包技能目录:启动时补进技能库(只补缺,不覆盖)
    default_provider: str = DEFAULT_PROVIDER,
    default_model_name: str = DEFAULT_MODEL,
    max_session_workers: int = 8,
    notify_webhook_url: str = "",
    console_url: str = "",
    notify_retry_max: int = 5,
    notify_backoff_base: float = 5.0,
    notify_timeout_seconds: float = 5.0,
    source_poll_interval: float = 10.0,
    memory_dir: Path | None = None,        # P4 记忆库根目录;None = 停用
    aux_provider: str = "",                # P4 轻量辅助模型(Eval/复盘);空 = 回落默认
    aux_model_name: str = "",
    postmortem_enabled: bool = True,
    memory_evict_days: int = 0,            # P5: 从未命中教训的归档天数;0 = 关闭
    workspace_archive_days: int = 0,       # P5: 终态工作区归档天数;0 = 关闭
    eval_distill_threshold: int = 0,       # P5: 确认样本蒸馏阈值;0 = 关闭
) -> V2Components:
    """装配 v2 全部组件(独立 DB;judge / runtime_factory 可注入替身,测试用)。

    执行层与研判都是 dsh:工单各起一个 runtime 进程,研判共用一个无工具进程;
    这里之外没有任何模型调用。
    """
    conn = init_db(db_path)
    lock = threading.Lock()
    dsh_home = Path(dsh_home) if dsh_home else Path(db_path).parent / "dsh_home"
    default_model = ModelRoute(default_provider, default_model_name)
    aux_model = (ModelRoute(aux_provider or default_provider, aux_model_name or default_model_name)
                 if (aux_provider or aux_model_name) else None)

    # 研判用自己的 dsh 主目录:它和工单 runtime 的 profile 不同,会话存储的压缩格式
    # 也不同(sdk-minimal 不压缩,sdk 压缩),共用一个 sessions 根会互相读不了对方的会话
    judge_home = dsh_home / "judge"

    def _dsh_judge(route: ModelRoute) -> DshJudge:
        return DshJudge(
            home=judge_home, cwd=judge_home, provider=route.provider, model=route.model,
            profile=dsh_judge_profile, reasoning_effort=dsh_judge_reasoning_effort,
            max_tokens=dsh_judge_max_tokens, initialize_timeout_seconds=dsh_initialize_timeout_seconds,
        )

    if judge is None:
        judge = _dsh_judge(default_model)
    if aux_judge is None:
        aux_judge = _dsh_judge(aux_model) if aux_model is not None else judge

    # 技能库 = dsh 的用户技能根目录,各工单 runtime 共享;随包技能只补缺
    skills_library = dsh_home / "skills"
    seed_skills(skills_dir, skills_library)
    skill_loader = SkillLoader(skills_library)
    runtimes = runtime_factory or RuntimeFactory(RuntimeConfig(
        dsh_home=dsh_home, provider=default_model.provider, model=default_model.model,
        profile=dsh_profile, permission_mode=dsh_permission_mode, shell=dsh_shell,
        git_bash_dir=dsh_git_bash_dir, request_timeout_seconds=dsh_request_timeout_seconds,
        initialize_timeout_seconds=dsh_initialize_timeout_seconds,
    ))

    # P4 学习闭环:文件式记忆 + 终态复盘(Letta sleep-time 范式;未配目录则整体停用)
    memory_store = MemoryStore(memory_dir) if memory_dir is not None else None
    postmortem = None
    # P5: 观察模式确认信号蒸馏器(postmortem housekeeping 与 EvalEngine 都要用,先建)
    distiller = None
    if memory_store is not None and eval_distill_threshold > 0:
        from agentteam.v2.kernel.eval_distill import InboundDistiller
        distiller = InboundDistiller(memory_dir / "inbound", aux_judge,
                                     threshold=eval_distill_threshold)

    worker_repo = WorkerRepo(conn, lock=lock)
    ticket_repo = TicketRepo(conn, lock=lock)
    session_repo = SessionRepo(conn, lock=lock)
    message_repo = MessageRepo(conn, lock=lock)
    event_repo = EventRepo(conn, lock=lock)
    attention_repo = AttentionRepo(conn, lock=lock)
    thread_repo = ThreadRepo(conn, lock=lock)
    subscription_repo = SubscriptionRepo(conn, lock=lock)
    outbox_repo = OutboxRepo(conn, lock=lock)
    org_repo = OrgRepo(conn, lock=lock)   # P6: 组织架构树(任意深度)
    bus = EventBus()

    scheduler = Scheduler(
        ticket_repo=ticket_repo, session_repo=session_repo,
        message_repo=message_repo, event_repo=event_repo,
        attention_repo=attention_repo,
        worker_repo=worker_repo, bus=bus,
        judge=judge, aux_judge=aux_judge, runtimes=runtimes, skill_loader=skill_loader,
        workspace_root=workspace_root, default_model=default_model,
        max_session_workers=max_session_workers,
        thread_repo=thread_repo, subscription_repo=subscription_repo,
        outbox_repo=outbox_repo if notify_webhook_url else None,
        notify_webhook_url=notify_webhook_url, console_url=console_url,
        memory_store=memory_store, org_repo=org_repo,
    )
    if memory_store is not None and postmortem_enabled:
        # P5 工作区归档回调(终态工单只增不减的欠账;sleep-time 角色顺带保洁)
        sweeper = None
        if workspace_archive_days > 0:
            def _sweep():
                return scheduler.workspaces.archive_stale(
                    [(t.id, t.ended_at) for t in ticket_repo.list_ended()],
                    max_age_days=workspace_archive_days,
                )
            sweeper = _sweep
        # 研判每次调用落一份 session(JSONL),没有保留价值 → 复盘顺带清
        judge_sweeper = (
            (lambda: sweep_judge_sessions(judge_home, dsh_judge_session_retention_days))
            if dsh_judge_session_retention_days > 0 else None
        )
        postmortem = PostmortemEngine(
            memory_store=memory_store,
            judge=aux_judge,
            ticket_repo=ticket_repo, session_repo=session_repo,
            message_repo=message_repo, event_repo=event_repo,
            attention_repo=attention_repo, bus=bus,
            memory_evict_days=memory_evict_days,
            distiller=distiller,
            workspace_sweeper=sweeper,
            judge_sweeper=judge_sweeper,
        )
        scheduler.postmortem = postmortem
    outbox_worker = OutboxWorker(
        outbox_repo, retry_max=notify_retry_max, backoff_base=notify_backoff_base,
        send_timeout=notify_timeout_seconds,
    )

    # —— P3: Source 入站管线(gate → Eval → 立项/观察)+ 常驻 daemon ——
    source_repo = SourceRepo(conn, lock=lock)
    evaluation_repo = EvaluationRepo(conn, lock=lock)
    eval_engine = EvalEngine(aux_judge, rules_provider=distiller.lines if distiller else None)
    inbound_engine = InboundEngine(
        source_repo=source_repo, thread_repo=thread_repo,
        evaluation_repo=evaluation_repo, eval_engine=eval_engine,
        event_repo=event_repo, bus=bus,
        submit_from_source=scheduler.submit_from_source,
        fanout=scheduler.fan_out_thread,
        on_confirmed=distiller.record_confirm if distiller else None,
    )
    # poll 型源(github/feishu/cron)随库配置注册;webhook 型由 HTTP 驱动不进 daemon
    from agentteam.v2.sources.daemon import SourceDaemon
    from agentteam.v2.sources.poll import CronSource, FeishuSource, GitHubSource

    def _daily_stats() -> str:
        """P7 晨报数据:昨日每人工单终态 + 当前在途(本地时区的"昨天")。"""
        from datetime import timedelta

        local_now = datetime.now().astimezone()
        y0 = (local_now - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        t0 = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        stats = ticket_repo.daily_stats(
            y0.astimezone(timezone.utc).isoformat(),
            t0.astimezone(timezone.utc).isoformat(),
        )
        if not stats:
            return "(昨日无终态工单)"
        lines = []
        for name, st in sorted(stats.items()):
            active = (st.get("pending", 0) + st.get("running", 0)
                      + st.get("waiting_human", 0))
            lines.append(
                f"- {name}: 昨日完成 {st.get('done', 0)} / 失败 {st.get('failed', 0)}"
                f" / 取消 {st.get('cancelled', 0)};当前在途 {active}"
            )
        return "\n".join(lines)

    poll_sources = []
    for src in source_repo.list_all():
        if not src["enabled"]:
            continue
        if src["kind"] == "github":
            poll_sources.append(GitHubSource(src["name"], src["config"], inbound_engine.handle))
        elif src["kind"] == "feishu":
            poll_sources.append(FeishuSource(src["name"], src["config"], inbound_engine.handle))
        elif src["kind"] == "cron":
            poll_sources.append(CronSource(
                src["name"], src["config"], inbound_engine.handle,
                stats_fn=_daily_stats if (src["config"] or {}).get("stats") else None,
            ))
    source_daemon = SourceDaemon(poll_sources, inbound_engine.handle,
                                 poll_interval=source_poll_interval)

    return V2Components(
        conn=conn, lock=lock, judge=judge, aux_judge=aux_judge, runtimes=runtimes,
        skill_loader=skill_loader, worker_repo=worker_repo,
        ticket_repo=ticket_repo, session_repo=session_repo,
        message_repo=message_repo, event_repo=event_repo,
        attention_repo=attention_repo, thread_repo=thread_repo,
        subscription_repo=subscription_repo, outbox_repo=outbox_repo,
        outbox_worker=outbox_worker, source_repo=source_repo,
        evaluation_repo=evaluation_repo, inbound_engine=inbound_engine,
        source_daemon=source_daemon, bus=bus,
        scheduler=scheduler, default_model=default_model,
        aux_model=aux_model, memory_store=memory_store, postmortem=postmortem,
        distiller=distiller, org_repo=org_repo,
    )
