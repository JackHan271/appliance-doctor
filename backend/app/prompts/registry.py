"""Prompt 注册表与版本解析（P1-B04）。

- 版本化：v1 为冻结基线（与 P1-B04 前硬编码文本逐字一致），v2 用于演示切换/回滚；
- 默认版本由 `settings.prompt_version`（环境变量 `PROMPT_VERSION`，默认 v1）决定；
- 任何代码都通过 `get_prompt(name)` 取当前版本，不能直接硬编码某个版本的文本；
- 记录版本与哈希到 trace / 评估报告，便于评估门禁检测提示词漂移。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from ..config import settings
from . import v1, v2

DEFAULT_PROMPT_VERSION = "v1"
VERSIONS: dict[str, dict[str, str]] = {
    "v1": v1.PROMPTS,
    "v2": v2.PROMPTS,
}
PROMPT_NAMES: tuple[str, ...] = ("diagnosis", "safety", "grounding", "memory_extract")


class PromptVersionError(ValueError):
    """未知 Prompt 版本或名称。"""


@dataclass(frozen=True)
class PromptTemplate:
    name: str
    version: str
    text: str
    sha256: str


def available_versions() -> list[str]:
    return sorted(VERSIONS)


def active_prompt_version(version: str | None = None) -> str:
    raw = (version if version is not None else getattr(settings, "prompt_version", DEFAULT_PROMPT_VERSION)) or ""
    normalized = str(raw).strip().lower()
    return normalized or DEFAULT_PROMPT_VERSION


def get_prompt(name: str, version: str | None = None) -> PromptTemplate:
    """按名称与版本取 Prompt 模板；未知版本/名称明确报错（便于回滚时暴露拼写错误）。"""
    resolved = active_prompt_version(version)
    if resolved not in VERSIONS:
        raise PromptVersionError(
            f"未知 PROMPT_VERSION={resolved!r}，可用版本：{', '.join(available_versions())}"
        )
    prompts = VERSIONS[resolved]
    if name not in prompts:
        raise PromptVersionError(
            f"未知 Prompt 名称={name!r}，可用名称：{', '.join(sorted(prompts))}"
        )
    text = prompts[name]
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return PromptTemplate(name=name, version=resolved, text=text, sha256=digest)


def get_prompt_text(name: str, version: str | None = None) -> str:
    return get_prompt(name, version).text


def prompt_set_hash(version: str | None = None) -> str:
    """当前版本全部 Prompt 的集合哈希（版本内任一提示词变化都会改变）。"""
    resolved = active_prompt_version(version)
    try:
        prompts = VERSIONS[resolved]
    except KeyError as exc:
        raise PromptVersionError(
            f"未知 PROMPT_VERSION={resolved!r}，可用版本：{', '.join(available_versions())}"
        ) from exc
    payload = json.dumps(
        {name: prompts[name] for name in sorted(prompts)},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def active_prompt_info(version: str | None = None) -> dict[str, object]:
    """返回当前生效版本的版本号、集合哈希与逐 Prompt 哈希。"""
    resolved = active_prompt_version(version)
    try:
        prompts = VERSIONS[resolved]
    except KeyError as exc:
        raise PromptVersionError(
            f"未知 PROMPT_VERSION={resolved!r}，可用版本：{', '.join(available_versions())}"
        ) from exc
    return {
        "version": resolved,
        "hash": prompt_set_hash(resolved),
        "prompts": {
            name: hashlib.sha256(prompts[name].encode("utf-8")).hexdigest()
            for name in sorted(prompts)
        },
    }
