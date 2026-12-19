"""共享测试夹具:FakeJudge(研判接口的替身,各测试模块从这里或 tests.dsh.fake_judge import)。"""
import pytest

from tests.dsh.fake_judge import FakeJudge  # noqa: F401 (re-export)


@pytest.fixture
def fake_judge() -> FakeJudge:
    return FakeJudge()
