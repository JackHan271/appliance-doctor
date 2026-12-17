"""Prompt v2（演示版本切换/回滚用）。

与 v1 保持相同 JSON 输出契约与安全规则，仅在结尾补充"结论可核查"要求。
默认仍使用 v1；通过 PROMPT_VERSION=v2 可切换，切回 v1 即回滚。
"""
from __future__ import annotations

from .v1 import PROMPTS as _V1

_V2_SUFFIX = "\n【版本说明 v2】保持以上全部安全规则与 JSON 输出格式不变；结论优先给出可核查的简明表述。\n"

PROMPTS: dict[str, str] = {name: text + _V2_SUFFIX for name, text in _V1.items()}
