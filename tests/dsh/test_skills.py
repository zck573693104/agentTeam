"""技能库:dsh 格式解析、随包技能补缺、提案晋升。"""
from __future__ import annotations

from pathlib import Path

import pytest

from agentteam.v2.kernel.skills import (
    SkillLoader,
    parse_frontmatter,
    safe_skill_name,
    seed_skills,
    skill_entry,
)

REPO_SKILLS = Path(__file__).resolve().parents[2] / "skills"


def _skill(name: str = "deploy-check", description: str = "部署前自检",
           body: str = "# 步骤\n1. 跑测试") -> str:
    return f"---\nname: {name}\ndescription: {description}\n---\n\n{body}\n"


def test_parse_frontmatter_variants():
    meta, body = parse_frontmatter('---\nname: a-b\ndescription: "带 \\"引号\\" 的描述"\n---\n正文\n')
    assert meta == {"name": "a-b", "description": '带 "引号" 的描述'}
    assert body == "正文\n"
    # 块标量:多行描述折成一行
    meta, body = parse_frontmatter("---\nname: x\ndescription: >\n  第一行\n  第二行\n---\n正文")
    assert meta["description"] == "第一行 第二行" and body == "正文"
    # 没有 frontmatter / 没闭合 → 整篇都是正文
    assert parse_frontmatter("# 标题\n正文") == ({}, "# 标题\n正文")
    assert parse_frontmatter("---\nname: x\n正文没闭合") == ({}, "---\nname: x\n正文没闭合")


def test_safe_skill_name_is_kebab_case():
    assert safe_skill_name("Deploy Check!") == "deploy-check"
    assert safe_skill_name("code_review_checklist") == "code-review-checklist"
    assert safe_skill_name("  A--B__c  ") == "a-b-c"
    assert safe_skill_name("x" * 80) == "x" * 64
    with pytest.raises(ValueError):
        safe_skill_name("***")


def test_list_only_counts_valid_dsh_skills(tmp_path):
    (tmp_path / "good.md").write_text(_skill(), encoding="utf-8")
    (tmp_path / "no-front.md").write_text("# 没有头\n正文", encoding="utf-8")       # dsh 也会丢弃
    (tmp_path / "bad-name.md").write_text(_skill(name="Code_Review"), encoding="utf-8")
    (tmp_path / "no-desc.md").write_text("---\nname: x\n---\n正文", encoding="utf-8")
    (tmp_path / "bundle").mkdir()
    (tmp_path / "bundle" / "SKILL.md").write_text(_skill(name="bundled"), encoding="utf-8")
    loader = SkillLoader(tmp_path)
    assert loader.list_available() == ["bundled", "deploy-check"]
    assert loader.existing(["deploy-check", "no-front", "ghost"]) == ["deploy-check"]
    assert loader.has("Deploy Check!") and not loader.has("ghost")
    assert SkillLoader(tmp_path / "missing").list_available() == []   # 目录还没有 = 空库


def test_seed_only_fills_gaps(tmp_path):
    source, library = tmp_path / "shipped", tmp_path / "dsh_home" / "skills"
    source.mkdir()
    (source / "a-skill.md").write_text(_skill(name="a-skill", body="v1"), encoding="utf-8")
    (source / "bad.md").write_text("没有 frontmatter", encoding="utf-8")
    assert seed_skills(source, library) == ["a-skill"]
    assert (library / "a-skill.md").read_text(encoding="utf-8").endswith("v1\n")
    assert not (library / "bad.md").exists()
    # 库里改过的技能不被覆盖;新随包技能补进来
    (library / "a-skill.md").write_text(_skill(name="a-skill", body="用户改过"), encoding="utf-8")
    (source / "b-skill.md").write_text(_skill(name="b-skill"), encoding="utf-8")
    assert seed_skills(source, library) == ["b-skill"]
    assert "用户改过" in (library / "a-skill.md").read_text(encoding="utf-8")
    # 源目录不存在 / 没配 = 无事可做
    assert seed_skills(tmp_path / "nowhere", library) == []
    assert seed_skills(None, library) == []


def test_promote_writes_dsh_format_and_refuses_overwrite(tmp_path):
    library = tmp_path / "skills"
    loader = SkillLoader(library)
    target = loader.promote("Deploy Check!", "# 自检\n1. 跑测试", summary="部署前自检")
    assert target == library / "deploy-check.md"
    meta, body = parse_frontmatter(target.read_text(encoding="utf-8"))
    assert meta == {"name": "deploy-check", "description": "部署前自检"}
    assert body == "# 自检\n1. 跑测试\n"
    assert loader.list_available() == ["deploy-check"]   # 写完即可见,不需要 reload
    with pytest.raises(ValueError, match="已存在"):
        loader.promote("deploy-check", "# 另一份")
    with pytest.raises(ValueError, match="不合法"):
        loader.promote("***", "# x")
    # 没给摘要:描述取正文第一行
    plain = loader.promote("no-summary", "# 首行即描述\n正文")
    assert parse_frontmatter(plain.read_text(encoding="utf-8"))[0]["description"] == "首行即描述"


def test_shipped_skills_are_valid_dsh_skills():
    """随包技能必须合 dsh 的发现规则:必填 name/description,文件名 = 技能名(kebab-case)。"""
    paths = sorted(REPO_SKILLS.glob("*.md"))
    assert [p.stem for p in paths] == [
        "code-review", "dev-delivery", "error-handling", "task-breakdown", "testing-strategy"]
    for path in paths:
        entry = skill_entry(path)
        assert entry is not None, f"{path.name} 缺 name/description frontmatter"
        assert entry[0] == path.stem and entry[1]
