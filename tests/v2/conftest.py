"""v2 测试夹具:FakeJudge(辅助研判)+ FakeSDK(工人执行)。

两样都是 dsh 的替身,不需要真实 Key,也不起进程:工人执行由 tests/dsh/fake_sdk.py
里按真实 wire 形状脚本化的假 SDK 驱动;研判由 FakeJudge 按序吐预置应答。
"""
from pathlib import Path

import pytest

from agentteam.v2.api.deps import V2Components
from tests.dsh.fake_judge import FakeJudge  # noqa: F401 (re-export)
from tests.dsh.fake_sdk import FakeSDK  # noqa: F401 (re-export)


def wait_ticket_terminal(v2, ticket_id: str, timeout: float = 10.0):
    """轮询直到 ticket 终态,返回 Ticket;超时抛 TimeoutError。"""
    import time

    deadline = time.time() + timeout
    while time.time() < deadline:
        t = v2.ticket_repo.get(ticket_id)
        if t and t.status.is_terminal():
            return t
        time.sleep(0.05)
    t = v2.ticket_repo.get(ticket_id)
    raise TimeoutError(
        f"ticket {ticket_id} not terminal in {timeout}s, status={t.status if t else None}"
    )


@pytest.fixture
def fake_dsh() -> FakeSDK:
    """假的 deepseek_harness 模块。先 set_script 排脚本,再 make_v2(fake_dsh=fake)。"""
    return FakeSDK()


def _runtime_factory(fake: FakeSDK, home: Path):
    from agentteam.v2.kernel.dsh import RuntimeConfig, RuntimeFactory

    return RuntimeFactory(RuntimeConfig(dsh_home=home), sdk=fake)


@pytest.fixture
def make_v2(tmp_path: Path):
    """构建 v2 组件(临时 db + workspace;FakeJudge / FakeSDK 注入)。

    judge 给 Router 派工用;aux_judge 给 Eval / 蒸馏 / 复盘用(不传 = 与 judge 同一个)。
    都不传 = 空队列的 FakeJudge:Router 走兜底派第一个工人,Eval 一律不接受。
    """
    from agentteam.v2.api.deps import create_v2_components

    created = []

    def _create(
        judge: FakeJudge | None = None,
        *,
        aux_judge: FakeJudge | None = None,
        fake_dsh: FakeSDK | None = None,
        skills_dir: Path | None = None,        # 随包技能目录(启动时补进技能库)
        memory_dir: Path | None = None,       # P4 记忆库;None = 停用(默认不影响旧测试)
        postmortem_enabled: bool = True,
        memory_evict_days: int = 0,           # P5
        workspace_archive_days: int = 0,      # P5
        eval_distill_threshold: int = 0,      # P5
    ) -> V2Components:
        fake = fake_dsh or FakeSDK()
        home = tmp_path / "dsh_home"
        v2 = create_v2_components(
            db_path=str(tmp_path / f"v2_{len(created)}.db"),
            workspace_root=tmp_path / "workspaces",
            judge=judge or FakeJudge(),
            aux_judge=aux_judge,
            runtime_factory=_runtime_factory(fake, home),
            dsh_home=home,
            max_session_workers=4,
            skills_dir=skills_dir,
            memory_dir=memory_dir,
            postmortem_enabled=postmortem_enabled,
            memory_evict_days=memory_evict_days,
            workspace_archive_days=workspace_archive_days,
            eval_distill_threshold=eval_distill_threshold,
        )
        v2.fake_dsh = fake
        v2.scheduler.start()  # 服务内由 lifespan 调用;测试需显式启动
        created.append(v2)
        return v2

    yield _create

    for v2 in created:
        v2.scheduler.shutdown(wait=True)
        v2.conn.close()
