"""LLM 结构化输出统一处理（P1-B04）。

流程：调用 LLM（live 模式请求 JSON 输出）→ 解析 JSON → Pydantic Schema 校验；
校验失败时在配置允许范围内做一次“格式修复”重试（仅失败分支追加修复提示，
不改变正常路径的 prompt，因此不影响 replay fixtures）；最终仍失败则返回
Schema 错误，由调用方按 B07 的 fail-closed 安全语义处理。
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from .config import settings
from .json_utils import parse_json

ModelT = TypeVar("ModelT", bound=BaseModel)


def validation_errors(exc: ValidationError, *, limit: int = 3) -> list[str]:
    """把 Pydantic ValidationError 压缩成少量可审计、无原始敏感值的错误标签。"""
    out: list[str] = []
    for err in exc.errors()[:limit]:
        loc = ".".join(str(p) for p in (err.get("loc") or ()))
        etype = str(err.get("type") or "invalid")
        out.append(f"{loc}:{etype}" if loc else etype)
    return out


def parse_and_validate(raw: str, model: type[ModelT]) -> tuple[ModelT | None, list[str]]:
    """解析 JSON 并做 Pydantic 校验；失败返回 (None, 错误标签列表)。"""
    parsed: Any = parse_json(raw)
    try:
        return model.model_validate(parsed), []
    except ValidationError as exc:
        return None, validation_errors(exc)


def build_repair_prompt(original_prompt: str, errors: Sequence[str], model: type[BaseModel]) -> str:
    """仅在首次输出非法时追加的修复提示；要求只输出符合 Schema 的 JSON。"""
    fields = ", ".join(sorted(model.model_fields))
    err_text = "; ".join(errors) or "invalid_json"
    return (
        f"{original_prompt}\n\n"
        f"【格式修复】上一次输出未通过结构校验（{err_text}）。"
        f"请只输出一个合法 JSON 对象，必须包含并可被解析的字段：{fields}；"
        "不要输出 Markdown 代码块、解释或其他文字，也不要改变已给出的安全约束。"
    )


def structured_chat(
    chat_fn: Callable[..., str],
    prompt: str,
    model: type[ModelT],
    *,
    system: str | None,
    task: str = "diagnose",
    max_repairs: int | None = None,
) -> tuple[ModelT | None, list[str], int]:
    """调用 chat_fn（JSON 模式）并校验；必要时有限修复一次。

    返回 (model_or_none, errors, calls_made)。只会在首次校验失败时才进行修复调用。
    """
    repairs = settings.llm_structured_repair_attempts if max_repairs is None else max_repairs
    repairs = max(0, int(repairs))
    calls = 0
    current_prompt = prompt

    raw = chat_fn(current_prompt, system=system, task=task, json_mode=True)
    calls += 1
    parsed, errors = parse_and_validate(raw, model)
    if parsed is not None:
        return parsed, [], calls

    for _ in range(repairs):
        current_prompt = build_repair_prompt(prompt, errors, model)
        raw = chat_fn(current_prompt, system=system, task=task, json_mode=True)
        calls += 1
        parsed, errors = parse_and_validate(raw, model)
        if parsed is not None:
            return parsed, [], calls

    return None, errors, calls
