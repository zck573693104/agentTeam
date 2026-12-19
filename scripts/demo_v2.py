"""v2 GUI 演示启动器(无需真实模型 Key、不起 dsh 进程)。

注入测试用的假 SDK 与假研判,驱动完整的 dsh 流程:
- 请求 → Router 派工(指定 worker 则确定性派工)→ 工单 → dsh runtime
- 工人首轮越出工作区写文件 → 沙箱升级 → 审批注意件 → 人工批准后写入并完成
- Source webhook: Eval 判定 accept → observe 记录;confirm 转正立项

工人需开启人工审批(dev_pool 预设的 coder 即是),否则越界操作会被自动拒绝。

启动: python -m uvicorn scripts.demo_v2:app --port 8000
"""
from __future__ import annotations

from pathlib import Path

from agentteam.api.server import create_app
from agentteam.v2.kernel.dsh import RuntimeConfig, RuntimeFactory
from tests.dsh import fake_sdk as fk
from tests.dsh.fake_judge import FakeJudge
from tests.dsh.fake_sdk import FakeSDK, Script


class DemoJudge(FakeJudge):
    """研判替身:Router 一律派给 coder,Eval 一律接受。"""

    def structured(self, schema, prompt):
        name = getattr(schema, "__name__", "")
        if name == "RouterDecision":
            return schema(action="dispatch", worker="coder", goal="处理入站请求(demo)",
                          acceptance="demo", note="demo route")
        if name == "EvalDecision":
            return schema(accept=True, reason="demo: 三事实成立")
        return super().structured(schema, prompt)


def _write_hello(workspace: Path) -> str:
    (workspace / "hello.txt").write_text("v2 demo — 由人工批准后写入", encoding="utf-8")
    return "Wrote hello.txt"


class DemoSDK(FakeSDK):
    """dsh 替身:每个会话首轮都请求越界写文件(触发审批),其后直接完成。"""

    def script_for(self, session_id: str) -> Script:
        with self._lock:
            if session_id not in self.scripts:
                self.scripts[session_id] = Script([
                    fk.escalate("write", {"path": "hello.txt", "content": "v2 demo"},
                                result="Wrote hello.txt", effect=_write_hello),
                    fk.say("demo 工单已完成:文件已就位,验收通过。"),
                ])
            return self.scripts[session_id]


app = create_app(
    judge=DemoJudge(),
    runtime_factory=RuntimeFactory(RuntimeConfig(dsh_home=Path("data") / "dsh_home_demo"),
                                   sdk=DemoSDK()),
)
