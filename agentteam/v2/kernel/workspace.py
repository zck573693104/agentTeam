"""每 Ticket 独立工作目录(dsh: 每 Ticket 一个 Session + 独立目录)。

A2: 关联 git 仓库的工单,工作区升级为 **git worktree**(分支 agentteam/<ticket>)——
文件/分支级隔离,done 后可 diff 可合并;非 git 工单退化为普通目录。

工作区同时是 dsh runtime 进程的 cwd:dsh 的沙箱以它为写入边界,所以工作区
内的改动免审批,越界操作才会来问人。文件读写由 dsh 自带的工具完成。

P5 housekeeping: 终态工单工作区超期归档(只增不减会无限膨胀)——
整体改名移入 _archive/,worker 产出零丢失;worktree 的父仓库元数据变陈旧,
git worktree prune 可清理,分支 agentteam/<ticket> 仍在。
"""
from __future__ import annotations

import difflib
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

from agentteam.logging_config import get_logger

logger = get_logger("v2.kernel.workspace")


def _git(args: list[str], cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess:
    """执行 git 命令(文本输出)。"""
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=check, timeout=60,
    )


class WorkspaceManager:
    """管理 workspaces 根目录;每个 ticket 一个子目录或 git worktree。"""

    def __init__(self, root: Path) -> None:
        self._root = Path(root).resolve()
        self._root.mkdir(parents=True, exist_ok=True)

    def for_ticket(self, ticket_id: str, repo_path: str | None = None) -> Path:
        """返回工单工作区。repo_path 为有效 git 仓库时创建 git worktree(A2)。"""
        d = self._root / ticket_id
        if d.exists():
            return d  # 幂等(重试/恢复复用同一工作区)
        repo = Path(repo_path).resolve() if repo_path else None
        if repo and (repo / ".git").exists():
            try:
                _git(["worktree", "add", "-b", f"agentteam/{ticket_id[:12]}", str(d)],
                     cwd=repo)
                return d
            except subprocess.CalledProcessError as exc:
                # 分支已存在等场景:尝试复用;彻底失败退化为普通目录
                try:
                    _git(["worktree", "add", str(d), f"agentteam/{ticket_id[:12]}"], cwd=repo)
                    return d
                except subprocess.CalledProcessError:
                    pass  # fall through
        d.mkdir(parents=True, exist_ok=True)
        return d

    # —— P5 housekeeping: 超期终态工作区归档 ——
    def archive_stale(self, ended_rows: list[tuple[str, str | None]],
                      max_age_days: int = 7) -> list[str]:
        """归档终态超过 max_age_days 天的工单工作区(移入 _archive/)。

        ended_rows: [(ticket_id, ended_at_iso)]。max_age_days <= 0 → 不做任何事。
        返回被归档的 ticket_id 列表。
        """
        if max_age_days <= 0 or not ended_rows:
            return []
        now = datetime.now(timezone.utc)
        archived: list[str] = []
        for ticket_id, ended_at in ended_rows:
            src = self._root / ticket_id
            if not src.is_dir() or ticket_id in archived:
                continue
            try:
                ended = datetime.fromisoformat(ended_at) if ended_at else None
            except (TypeError, ValueError):
                ended = None
            if ended is None or ended.tzinfo is None:
                continue  # 无终态时间/非法时间戳 → 保守不归档
            if now - ended < timedelta(days=max_age_days):
                continue
            archive_dir = self._root / "_archive"
            archive_dir.mkdir(exist_ok=True)
            dst = archive_dir / ticket_id
            if dst.exists():
                logger.info("workspace archive target exists, skip: %s", ticket_id)
                continue
            try:
                src.rename(dst)
                archived.append(ticket_id)
            except OSError as exc:
                logger.warning("archive workspace %s failed: %s", ticket_id, exc)
        return archived


def unified_diff_for_write(workspace: Path, path: str, new_content: str) -> str:
    """write_file 审批用的 unified diff(旧→新;新文件标为全量新增)。"""
    root = Path(workspace).resolve()
    target = (root / path) if not Path(path).is_absolute() else Path(path)
    try:
        resolved = target.resolve()
        inside = resolved == root or root in resolved.parents
    except OSError:
        inside = False
    if not inside:
        return "(路径在 workspace 外,无法预览)"
    old = ""
    if resolved.exists() and resolved.is_file():
        try:
            old = resolved.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return "(旧文件不可读,无法生成 diff)"
    diff = difflib.unified_diff(
        old.splitlines(keepends=True),
        new_content.splitlines(keepends=True),
        fromfile=f"a/{path}", tofile=f"b/{path}",
    )
    return "".join(diff) or "(无变更)"


def ticket_change_set(workspace: Path, base_ref: str | None = None) -> dict:
    """A2/B7: 工单工作区的整体变更集(git worktree 才有;普通目录返回提示)。

    返回 {is_git, base, stat, patch}。
    """
    ws = Path(workspace)
    if not (ws / ".git").exists():
        return {"is_git": False, "base": None, "stat": "", "patch": "",
                "note": "非 git 工作区,无变更集"}
    base = base_ref
    if not base:
        for cand in ("main", "master"):
            r = _git(["rev-parse", "--verify", cand], cwd=ws, check=False)
            if r.returncode == 0:
                base = cand
                break
    if not base:
        return {"is_git": True, "base": None, "stat": "", "patch": "",
                "note": "找不到基线分支(main/master)"}
    # worker 写文件不自动提交;与基线比工作树(含未提交变更)。
    # intent-to-add: 让新增文件也出现在 git diff 中(不写入内容,可撤销)
    _git(["add", "-N", "."], cwd=ws, check=False)
    stat = _git(["diff", "--stat", base], cwd=ws, check=False).stdout
    patch = _git(["diff", base], cwd=ws, check=False).stdout
    return {"is_git": True, "base": base, "stat": stat, "patch": patch[:200_000]}
