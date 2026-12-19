"""FastAPI app 工厂(v2 内核:Ticket/Router + dsh 执行层)。"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.staticfiles import StaticFiles

from agentteam.config import get_settings
from agentteam.logging_config import get_logger, init_logging
from agentteam.v2.api.deps import create_v2_components
from agentteam.v2.api.router import build_v2_router
from agentteam.v2.kernel.dsh import Judge, RuntimeFactory

logger = get_logger("api.server")

# 哨兵:web_dist 参数未显式传入时使用默认路径,区分"默认"与"显式禁用挂载"。
_DEFAULT: object = object()
_DEFAULT_WEB_DIST = Path(__file__).resolve().parent.parent.parent / "web" / "dist"


def create_app(
    db_path: str | None = None,
    judge: Judge | None = None,
    aux_judge: Judge | None = None,
    runtime_factory: RuntimeFactory | None = None,
    skills_dir: Path | None = None,
    web_dist: Path | None | object = _DEFAULT,
    log_level: str | None = None,
) -> FastAPI:
    """构建 v2 应用:Ticket/Attention/Thread/Source 全套 API + SSE + SPA 静态托管。

    runtime_factory / judge / aux_judge:执行层与研判的注入点(测试传假 SDK 驱动的
    RuntimeFactory 和假 Judge)。
    """
    settings = get_settings()
    init_logging(level=log_level or settings.log_level)
    if db_path is None:
        db_path = settings.db_path
    logger.info("starting AgentTeam v2, db_path=%s", db_path)

    # 随包技能目录:启动时补进技能库(只补缺)。未配置 = 当前目录下的 skills/
    if skills_dir is None:
        _skills_env = os.environ.get("AGENTTEAM_SKILLS_DIR", "")
        skills_dir = (Path(_skills_env) if _skills_env
                      else (Path("skills") if Path("skills").is_dir() else None))

    # P4 记忆库目录:显式 off 关闭;空 = db 同目录 memory/
    _memory_env = os.environ.get("AGENTTEAM_V2_MEMORY_DIR", settings.v2_memory_dir)
    memory_dir: Path | None = (
        Path(db_path).parent / "memory" if not _memory_env
        else (None if _memory_env.lower() == "off" else Path(_memory_env))
    )

    # dsh 运行时主目录:显式配置,否则 db 同目录 dsh_home/
    _dsh_env = settings.dsh_home
    dsh_home = Path(_dsh_env) if _dsh_env else Path(db_path).parent / "dsh_home"

    v2 = create_v2_components(
        db_path=db_path,
        workspace_root=(
            Path(settings.v2_workspace_root) if settings.v2_workspace_root
            else Path(db_path).parent / "workspaces"
        ),
        judge=judge,
        aux_judge=aux_judge,
        runtime_factory=runtime_factory,
        dsh_home=dsh_home,
        dsh_profile=settings.dsh_profile,
        dsh_permission_mode=settings.dsh_permission_mode,
        dsh_shell=settings.dsh_shell,
        dsh_git_bash_dir=settings.dsh_git_bash_dir,
        dsh_request_timeout_seconds=settings.dsh_request_timeout_seconds,
        dsh_initialize_timeout_seconds=settings.dsh_initialize_timeout_seconds,
        dsh_judge_profile=settings.dsh_judge_profile,
        dsh_judge_reasoning_effort=settings.dsh_judge_reasoning_effort,
        dsh_judge_max_tokens=settings.dsh_judge_max_tokens,
        dsh_judge_session_retention_days=settings.dsh_judge_session_retention_days,
        skills_dir=skills_dir,
        default_provider=settings.v2_default_provider,
        default_model_name=settings.v2_default_model,
        max_session_workers=settings.v2_max_session_workers,
        notify_webhook_url=settings.notify_webhook_url,
        console_url=settings.console_url,
        notify_retry_max=settings.notify_retry_max,
        notify_backoff_base=settings.notify_backoff_base,
        notify_timeout_seconds=settings.notify_timeout_seconds,
        source_poll_interval=settings.v2_source_poll_interval,
        memory_dir=memory_dir,
        aux_provider=settings.v2_aux_provider,
        aux_model_name=settings.v2_aux_model,
        postmortem_enabled=settings.v2_postmortem_enabled,
        memory_evict_days=settings.v2_memory_evict_days,
        workspace_archive_days=settings.v2_workspace_archive_days,
        eval_distill_threshold=settings.v2_eval_distill_threshold,
    )

    @asynccontextmanager
    async def lifespan(app):
        # 后台组件随服务起停:调度器 → 出站 Outbox → 入站 SourceDaemon
        v2.scheduler.start()
        v2.outbox_worker.start()
        await v2.source_daemon.start()
        yield
        await v2.source_daemon.stop()
        v2.outbox_worker.stop()
        v2.scheduler.shutdown(wait=True)
        v2.conn.close()

    app = FastAPI(title="AgentTeam", lifespan=lifespan)
    app.include_router(build_v2_router(v2), prefix="/api")

    # 前端静态托管(SPA 回退:/v2/* 等前端路由刷新直达时回退 index.html)
    if web_dist is _DEFAULT:
        web_dist_path: Path | None = _DEFAULT_WEB_DIST
    elif web_dist is None:
        web_dist_path = None
    else:
        web_dist_path = web_dist  # type: ignore[assignment]

    class _SPAStaticFiles(StaticFiles):
        async def get_response(self, path: str, scope):
            try:
                return await super().get_response(path, scope)
            except StarletteHTTPException as exc:
                looks_like_asset = "." in path.rsplit("/", 1)[-1]
                is_reserved = path.startswith(
                    ("api", "docs", "openapi.json", "redoc")
                )
                if (
                    exc.status_code == 404
                    and not looks_like_asset
                    and not is_reserved
                ):
                    return await super().get_response("index.html", scope)
                raise

    if web_dist_path is not None and web_dist_path.is_dir():
        app.mount(
            "/", _SPAStaticFiles(directory=str(web_dist_path), html=True),
            name="web",
        )

    return app
