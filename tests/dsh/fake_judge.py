"""FakeJudge —— 研判接口(Judge)的测试替身,取代 langchain 时代的 FakeLLM。"""
from __future__ import annotations

from typing import Any


class FakeJudge:
    """按顺序吐出预置应答的假研判。

    structured() 返回 responses 里的下一项,并记下 (schema, prompt);
    队列耗尽抛 IndexError —— 调用点把它当「研判失败」走各自的兜底。
    """

    def __init__(self, *responses: Any) -> None:
        self.responses: list[Any] = list(responses)
        self.calls: list[tuple[type, str]] = []
        self.closed = False

    def set_structured_responses(self, responses: list) -> None:
        self.responses = list(responses)

    def add(self, *responses: Any) -> None:
        self.responses.extend(responses)

    def structured(self, schema: type, prompt: str) -> Any:
        self.calls.append((schema, prompt))
        return self.responses.pop(0)

    def prompts(self, schema: type | None = None) -> list[str]:
        """收到过的提示词(可按 schema 过滤)。"""
        return [p for s, p in self.calls if schema is None or s is schema]

    def close(self) -> None:
        self.closed = True
