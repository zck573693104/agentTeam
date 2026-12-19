"""技能库:dsh 的用户技能根目录(<DSH_HOME>/skills)。

发现、热加载、按需加载都在 dsh 里(它的 skill-filesystem 提供方监视这个目录,
新增/改名/删除在下一个模型步生效)。这里不再往提示词里塞技能正文,只做三件事:
- 读 frontmatter 列目录(控制台 / 工人的优先技能提示)
- 启动时把随包技能补进库(只补缺,不覆盖 —— 库里的是用户数据)
- 技能提案晋升时写出 dsh 格式的技能文件

dsh 的本地技能格式:被扫描根目录顶层的 `<name>.md` 或 `<name>/SKILL.md`;
文件以 YAML frontmatter 开头,必填 `name`(kebab-case)与 `description`,
其后是正文,模型经 skill 工具按需加载。
"""
from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

from agentteam.logging_config import get_logger

logger = get_logger("v2.kernel.skills")

_NAME = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_KEY_LINE = re.compile(r"^([A-Za-z0-9_-]+):\s*(.*)$")
_BLOCK_STYLES = (">", "|", ">-", "|-", ">+", "|+")


def safe_skill_name(name: str) -> str:
    """技能名收敛到 dsh 的 kebab-case(文件名 = frontmatter name = 模型看到的名字)。"""
    cleaned = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    if not cleaned:
        raise ValueError(f"技能名不合法: {name!r}")
    return cleaned[:64].rstrip("-")


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """拆出 YAML frontmatter 与正文,返回 (键值表, 正文)。

    只认 `key: value`、引号标量和 | / > 块标量 —— 技能头用到的就这些,
    不为一个目录列举引入 YAML 依赖。没有闭合的 frontmatter 视为普通正文。
    """
    if not text.startswith("---"):
        return {}, text
    lines = text.replace("\r\n", "\n").split("\n")
    end = next((i for i in range(1, len(lines)) if lines[i].strip() in ("---", "...")), None)
    if end is None:
        return {}, text
    meta: dict[str, str] = {}
    key: str | None = None
    block = False
    for ln in lines[1:end]:
        matched = _KEY_LINE.match(ln)
        if matched:
            key, raw = matched.group(1), matched.group(2).strip()
            block = raw in _BLOCK_STYLES
            meta[key] = "" if block else _unquote(raw)
        elif key is not None and block and ln[:1] in (" ", "\t"):
            meta[key] = (meta[key] + " " if meta[key] else "") + " ".join(ln.split())
        else:
            key, block = None, False
    # 头后的空行只是排版,不算正文
    return meta, "\n".join(lines[end + 1:]).lstrip("\n")


def _unquote(raw: str) -> str:
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        return raw[1:-1].replace(f"\\{raw[0]}", raw[0]) if raw[0] == '"' else raw[1:-1]
    return raw


def skill_entry(path: Path) -> tuple[str, str] | None:
    """(name, description);不合 dsh 格式(缺 name/description、名字不是 kebab-case)返回 None。"""
    try:
        meta, _ = parse_frontmatter(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return None
    name = meta.get("name", "").strip()
    description = " ".join(meta.get("description", "").split())
    if not _NAME.match(name) or not description:
        return None
    return name, description


def render_skill(name: str, content: str, summary: str = "") -> str:
    """dsh 技能文件:frontmatter(name / description)+ 正文。"""
    first = next((ln.strip().lstrip("#").strip() for ln in content.splitlines() if ln.strip()), "")
    description = " ".join((summary or first or name).split())
    return (f"---\nname: {name}\n"
            f"description: {json.dumps(description, ensure_ascii=False)}\n---\n\n"
            f"{content.strip()}\n")


def seed_skills(source: Path | None, library: Path) -> list[str]:
    """把随包技能补进技能库:只补库里没有的,绝不覆盖。返回补进去的技能名。

    源文件自身不合 dsh 格式时不补,记一条 warning(补进去 dsh 也会丢弃它)。
    """
    if source is None or not Path(source).is_dir():
        return []
    seeded: list[str] = []
    for path in sorted(Path(source).glob("*.md")):
        if (library / path.name).exists():
            continue
        entry = skill_entry(path)
        if entry is None:
            logger.warning("skip %s: not a valid dsh skill (needs name/description frontmatter)", path)
            continue
        library.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, library / path.name)
        seeded.append(entry[0])
    if seeded:
        logger.info("seeded skills into %s: %s", library, ", ".join(seeded))
    return seeded


class SkillLoader:
    """技能库的只读视图 + 晋升写入口;每次现扫目录(几个文件),与 dsh 的热加载对齐。"""

    def __init__(self, skills_dir: Path) -> None:
        self._skills_dir = Path(skills_dir)

    @property
    def skills_dir(self) -> Path:
        return self._skills_dir

    def _entries(self) -> dict[str, str]:
        """name → description:库里合 dsh 格式的技能(平铺文件与目录 bundle 都算)。"""
        out: dict[str, str] = {}
        if not self._skills_dir.is_dir():
            return out
        candidates = sorted(self._skills_dir.glob("*.md")) + sorted(self._skills_dir.glob("*/SKILL.md"))
        for path in candidates:
            entry = skill_entry(path)
            if entry is not None:
                out[entry[0]] = entry[1]
        return out

    def list_available(self) -> list[str]:
        return sorted(self._entries())

    def existing(self, names: list[str]) -> list[str]:
        """names 里库里真有的那些(保序)。"""
        have = self._entries()
        return [n for n in names if n in have]

    def has(self, name: str) -> bool:
        return safe_skill_name(name) in self._entries()

    def promote(self, name: str, content: str, summary: str = "") -> Path:
        """技能提案晋升:写出 dsh 格式的技能文件。同名技能已存在时拒绝覆盖。"""
        safe = safe_skill_name(name)
        target = self._skills_dir / f"{safe}.md"
        if target.exists() or (self._skills_dir / safe / "SKILL.md").exists():
            raise ValueError(f"技能 '{safe}' 已存在,拒绝覆盖;请先改名提案")
        self._skills_dir.mkdir(parents=True, exist_ok=True)
        target.write_text(render_skill(safe, content, summary), encoding="utf-8")
        return target
