"""SDK 接入点 —— 全项目唯一 import deepseek_harness 的地方。

测试用 RuntimeFactory(sdk=假模块) 替换,不经过这里。
"""
from __future__ import annotations

import importlib


def load_sdk():
    """延迟导入 SDK:只有真要起 runtime 时才需要它装好。"""
    return importlib.import_module("deepseek_harness")
