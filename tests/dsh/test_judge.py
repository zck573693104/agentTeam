"""研判(Judge):dsh 辅助调用 —— JSON 提取、脚本化应答、失败兜底、session 清理。"""
from __future__ import annotations

import os
import time

from pydantic import BaseModel

from agentteam.v2.kernel.dsh.judge import (
    SYSTEM_PROMPT, DshJudge, close_judges, extract_json, sweep_judge_sessions, with_schema,
)
from tests.dsh import fake_sdk as fk
from tests.dsh.fake_judge import FakeJudge
from tests.dsh.fake_sdk import FakeHarness, FakeSDK


class Decision(BaseModel):
    accept: bool
    reason: str = ""


def test_extract_json_variants():
    assert extract_json('{"accept": true}') == {"accept": True}
    assert extract_json('```json\n{"accept": false}\n```') == {"accept": False}
    assert extract_json('好的,结论如下:{"accept": true, "reason": "含 } 花括号"} 完') == {
        "accept": True, "reason": "含 } 花括号"}
    assert extract_json('{"a": {"b": 1}} 尾巴') == {"a": {"b": 1}}
    assert extract_json("") is None
    assert extract_json("没有 JSON") is None
    assert extract_json('{"accept": tru}') is None   # 截断的 JSON


def _judge(tmp_path, fake: FakeSDK) -> DshJudge:
    return DshJudge(home=tmp_path / "judge", cwd=tmp_path / "judge_ws", sdk=fake)


def test_judge_parses_reply_and_reuses_one_runtime(tmp_path):
    fake = FakeSDK()
    fake.set_script(fk.say('{"accept": true, "reason": "ok"}'))
    fake.add_script(fk.say('{"accept": false}'))
    judge = _judge(tmp_path, fake)
    assert judge.structured(Decision, "判断 A") == Decision(accept=True, reason="ok")
    assert judge.structured(Decision, "判断 B") == Decision(accept=False)
    assert len(fake.harnesses) == 1                      # 常驻一个进程
    assert len(fake.scripts) == 2                       # 每次研判各开一个 session
    assert all(sid.startswith("judge-") for sid in fake.scripts)
    cfg = fake.harnesses[0].config
    assert cfg.profile == "sdk-minimal"
    assert cfg.env["DSH_SYSTEM_PROMPT"] == SYSTEM_PROMPT
    assert cfg.reasoning_effort == "low"                 # 小型 JSON 判断,不用适配器默认的 high
    assert Path_patch(tmp_path).count("disabled: true") == 4   # 四个工具行全关


def test_judge_prompt_carries_the_schema(tmp_path):
    """dsh 没有结构化输出:字段说明必须写进提示,模型才知道往哪个形状里答。"""
    fake = FakeSDK()
    fake.set_script(fk.say('{"accept": true}'))
    judge = _judge(tmp_path, fake)
    judge.structured(Decision, "判断 A\n尾行")
    sent = fake.harnesses[0].inputs[0]
    assert sent.startswith("判断 A\n尾行")
    assert '"accept"' in sent and '"reason"' in sent     # JSON Schema 在提示尾部
    assert with_schema("判断 A\n尾行", Decision) == sent


def test_close_judges_dedupes_and_tolerates_missing_close():
    class _NoClose:
        def structured(self, schema, prompt): ...
    a, b = FakeJudge(), FakeJudge()
    close_judges(a, a, b, None, _NoClose())
    assert a.closed and b.closed


def Path_patch(tmp_path):
    return (tmp_path / "judge" / "judge.cordis.yml").read_text(encoding="utf-8")


def test_judge_returns_none_on_bad_output(tmp_path):
    fake = FakeSDK()
    fake.set_script(fk.say("我不知道该怎么说"))
    fake.add_script(fk.say('{"foo": 1}'))               # 不符合 schema
    fake.add_script(fk.fail("rate limited"))
    judge = _judge(tmp_path, fake)
    assert judge.structured(Decision, "x") is None
    assert judge.structured(Decision, "x") is None
    assert judge.structured(Decision, "x") is None


def test_judge_survives_runtime_failure(tmp_path):
    fake = FakeSDK()
    fake.set_script(fk.say('{"accept": true}'))
    judge = _judge(tmp_path, fake)

    def _explode(config, *, sdk):
        raise OSError("boot failed")

    original = fake.DeepSeekHarness
    fake.DeepSeekHarness = _explode
    assert judge.structured(Decision, "x") is None
    fake.DeepSeekHarness = original                 # 进程起不来不留下坏状态,下次重建
    assert judge.structured(Decision, "x") == Decision(accept=True)
    assert isinstance(fake.harnesses[-1], FakeHarness)


def test_judge_close_is_idempotent(tmp_path):
    fake = FakeSDK()
    fake.set_script(fk.say('{"accept": true}'))
    judge = _judge(tmp_path, fake)
    judge.structured(Decision, "x")
    judge.close()
    judge.close()
    assert fake.harnesses[0].client.closed


def test_sweep_only_old_judge_sessions(tmp_path):
    sessions = tmp_path / "sessions" / "ws--"
    old = sessions / "judge-old" / "session.v4.jsonl"
    fresh = sessions / "judge-fresh" / "session.v4.jsonl"
    ticket = sessions / "abc123" / "session.v4.jsonl"
    for p in (old, fresh, ticket):
        p.parent.mkdir(parents=True)
        p.write_text("{}", encoding="utf-8")
    stamp = time.time() - 10 * 86400
    os.utime(old.parent, (stamp, stamp))
    os.utime(ticket.parent, (stamp, stamp))
    assert sweep_judge_sessions(tmp_path, max_age_days=7) == 1
    assert not old.parent.exists()
    assert fresh.parent.exists() and ticket.parent.exists()
    assert sweep_judge_sessions(tmp_path, max_age_days=0) == 0
    assert sweep_judge_sessions(tmp_path / "nowhere", max_age_days=7) == 0
