# -*- coding: utf-8 -*-
"""LLM 接入（可配置 provider：deepseek / anthropic）+ 可观测 + 模型路由 + 响应缓存。

DeepSeek 走 OpenAI 兼容接口，国内直连，无需代理。

设计要点：
本模块是**所有 LLM 调用的唯一出口**，因此把三个横切关注点都收在这里，
业务代码（诊断图 / 工具）完全不用感知：
  1. 可观测 —— 每次调用打一个 span，记录耗时、token、输入输出摘要；
  2. 成本控制 —— 按 task 路由模型（强/轻），并从 API 返回的 usage 读**真实 token 数**；
  3. 响应缓存 —— temperature≈0 时按 (model+system+prompt) 命中缓存直接复用。
"""
from __future__ import annotations

from . import cache, offline
from .config import settings
from .cost import pick_model
from .observability import record_usage, span
from .runtime import context as runtime_context
from .runtime.resilience import call_with_fallback

_SUPPORTED_PROVIDERS = ("deepseek", "anthropic")


def _resolve_model(task: str, explicit: str | None) -> str:
    """显式指定优先；否则按 provider 与任务类型路由。"""
    if explicit:
        return explicit
    if settings.llm_provider == "anthropic":
        return settings.claude_model
    return pick_model(task)


def _model_for_provider(
    provider: str,
    task: str,
    explicit: str | None = None,
    *,
    vision: bool = False,
) -> str:
    """为指定 provider 选择模型（fallback 时不复用另一 provider 的模型名）。"""
    if provider == settings.llm_provider:
        return _resolve_model(task, explicit)
    if settings.llm_fallback_model:
        return settings.llm_fallback_model
    if provider == "anthropic":
        return settings.claude_model
    if provider == "deepseek":
        if vision:
            return settings.deepseek_vision_model
        return pick_model(task)
    return explicit or _resolve_model(task, explicit)


def _runtime_check() -> runtime_context.RunContext | None:
    """检查运行上下文（无上下文时返回 None，行为与 P1-B01 前一致）。"""
    ctx = runtime_context.current_run_context()
    if ctx is not None:
        ctx.check_ready()
    return ctx


def _record_runtime_usage(ctx: runtime_context.RunContext | None, pt: int, ct: int) -> None:
    if ctx is not None:
        ctx.record_llm_usage(pt, ct)


def _live_text_call(
    prompt: str,
    system: str | None,
    temperature: float,
    task: str,
    model: str,
    *,
    json_mode: bool = False,
) -> tuple[str, int, int]:
    primary = settings.llm_provider.strip().lower()
    if primary not in _SUPPORTED_PROVIDERS:
        raise ValueError(f"未知 LLM provider: {settings.llm_provider}")

    def call_for(provider: str, model_name: str) -> tuple[str, int, int]:
        if provider == "deepseek":
            if json_mode:
                return _chat_deepseek(prompt, system, temperature, model_name, json_mode=True)
            return _chat_deepseek(prompt, system, temperature, model_name)
        if provider == "anthropic":
            # Anthropic 当前走 prompt + Pydantic 校验；json_mode 由系统提示中的 JSON 约定保证
            return _chat_anthropic(prompt, system, temperature, model_name)
        raise ValueError(f"未知 LLM provider: {provider}")

    fallback = settings.llm_fallback_provider.strip().lower()
    fallback_call = None
    if fallback and fallback != primary:
        if fallback not in _SUPPORTED_PROVIDERS:
            raise ValueError(f"未知 fallback LLM provider: {fallback}")
        fallback_model = _model_for_provider(fallback, task)
        fallback_call = lambda: call_for(fallback, fallback_model)  # noqa: E731

    return call_with_fallback(
        primary,
        lambda: call_for(primary, model),
        fallback_provider=fallback or None,
        fallback_call=fallback_call,
    )


def _live_vision_call(
    prompt: str,
    image_base64: str,
    media_type: str,
    system: str | None,
    task: str,
    model: str,
) -> tuple[str, int, int]:
    primary = settings.llm_provider.strip().lower()
    if primary not in _SUPPORTED_PROVIDERS:
        raise NotImplementedError(
            f"当前 LLM provider（{settings.llm_provider}）不支持图片输入"
        )

    def call_for(provider: str, model_name: str) -> tuple[str, int, int]:
        if provider == "deepseek":
            return _chat_deepseek_with_image(
                prompt, image_base64, media_type, system, model_name
            )
        if provider == "anthropic":
            return _chat_anthropic_with_image(
                prompt, image_base64, media_type, system, model_name
            )
        raise ValueError(f"未知 LLM provider: {provider}")

    fallback = settings.llm_fallback_provider.strip().lower()
    fallback_call = None
    if fallback and fallback != primary:
        if fallback not in _SUPPORTED_PROVIDERS:
            raise ValueError(f"未知 fallback LLM provider: {fallback}")
        fallback_model = _model_for_provider(fallback, task, vision=True)
        fallback_call = lambda: call_for(fallback, fallback_model)  # noqa: E731

    return call_with_fallback(
        primary,
        lambda: call_for(primary, model),
        fallback_provider=fallback or None,
        fallback_call=fallback_call,
    )


def _maybe_cached(model: str, system: str | None, prompt: str, temperature: float):
    """返回 (cache_key, cached_text)。未启用缓存、温度>0 或离线模式时返回 (None, None)。

    live 模式保持原缓存键（model+system+prompt+temperature）不变；
    mock/replay 不复用缓存，避免不同运行模式之间互相污染结果，也保证回放稳定。
    """
    if offline.llm_mode() != "live":
        return None, None
    if not settings.cache_enabled or temperature > 0.0:
        return None, None
    key = cache.make_key(model, system, prompt, temperature)
    return key, cache.get(key)


def chat(
    prompt: str,
    system: str | None = None,
    temperature: float = 0.0,
    task: str = "diagnose",
    model: str | None = None,
    json_mode: bool = False,
) -> str:
    """纯文本对话。temperature 默认 0，保证诊断/审查输出的确定性。

    task 决定模型路由：diagnose / safety_review / grounding_check 走强模型，
    summarize / classify 走轻模型。
    json_mode=True 时 live DeepSeek/OpenAI 兼容接口请求 JSON 对象输出；
    mock/replay 与缓存键保持不变（离线 fixture 不受影响）。
    """
    mode = offline.llm_mode()
    model = _resolve_model(task, model)
    ctx = _runtime_check()
    key, cached = _maybe_cached(model, system, prompt, temperature)

    with span("llm.chat", "llm", input_preview=prompt, model=model, task=task) as s:
        if cached is not None:
            record_usage(s, output=cached, cached=True)
            return cached

        if mode == "mock":
            text = offline.mock_llm_text(prompt=prompt, system=system, task=task)
            pt, ct = offline.estimate_usage(prompt, text)
        elif mode == "replay":
            fkey = offline.llm_fixture_key(
                model=model, system=system, prompt=prompt, temperature=temperature
            )
            text, pt, ct = offline.replay_llm(fkey)
        elif mode == "live":
            text, pt, ct = _live_text_call(
                prompt, system, temperature, task, model, json_mode=json_mode
            )
        else:
            raise ValueError(f"未知 LLM 调用模式: {mode}")

        record_usage(s, pt, ct, output=text)
        _record_runtime_usage(ctx, pt, ct)
        if mode == "live" and key is not None and text:
            cache.set(key, text)
        return text


def chat_with_image(
    prompt: str,
    image_base64: str,
    media_type: str = "image/jpeg",
    system: str | None = None,
    task: str = "vision",
) -> str:
    """带图片的对话（铭牌识别 / 故障现象识别）。deepseek 与 anthropic 均支持。

    注意：视觉请求**不走缓存**（图片体积大、且复用率低）。
    """
    mode = offline.llm_mode()
    model = _resolve_model(task, None)
    ctx = _runtime_check()
    with span("llm.chat_with_image", "llm", input_preview=prompt, model=model, task=task) as s:
        if mode == "mock":
            text = offline.mock_llm_text(prompt=prompt, system=system, task=task)
            pt, ct = offline.estimate_usage(prompt, text)
        elif mode == "replay":
            fkey = offline.vision_fixture_key(
                model=model,
                system=system,
                prompt=prompt,
                media_type=media_type,
                image_base64=image_base64,
            )
            text, pt, ct = offline.replay_llm(fkey)
        elif mode == "live":
            text, pt, ct = _live_vision_call(
                prompt, image_base64, media_type, system, task, model
            )
        else:
            raise ValueError(f"未知 LLM 调用模式: {mode}")
        record_usage(s, pt, ct, output=text)
        _record_runtime_usage(ctx, pt, ct)
        return text


# ---------------------------------------------------------------- provider 实现
# 统一返回 (文本, prompt_tokens, completion_tokens)，token 取 API 返回的真实用量。


def _chat_deepseek(
    prompt: str,
    system: str | None,
    temperature: float,
    model: str,
    *,
    json_mode: bool = False,
):
    from openai import OpenAI

    if not settings.deepseek_api_key:
        raise RuntimeError("缺少 DEEPSEEK_API_KEY，请在 .env 中配置")
    client = OpenAI(
        api_key=settings.deepseek_api_key,
        base_url=settings.deepseek_base_url,
        timeout=settings.llm_timeout_seconds,
        max_retries=0,
    )
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    kwargs: dict = {
        "model": model,
        "messages": messages,
        "max_tokens": 1024,
        "temperature": temperature,
    }
    if json_mode:
        # DeepSeek/OpenAI 兼容接口的 JSON Object 模式；mock/replay 不经过这里
        kwargs["response_format"] = {"type": "json_object"}
    resp = client.chat.completions.create(**kwargs)
    usage = getattr(resp, "usage", None)
    return (
        resp.choices[0].message.content or "",
        getattr(usage, "prompt_tokens", 0) or 0,
        getattr(usage, "completion_tokens", 0) or 0,
    )


def _chat_anthropic(prompt: str, system: str | None, temperature: float, model: str):
    from anthropic import Anthropic

    if not settings.anthropic_api_key:
        raise RuntimeError("缺少 ANTHROPIC_API_KEY，请在 .env 中配置")
    client = Anthropic(
        api_key=settings.anthropic_api_key,
        timeout=settings.llm_timeout_seconds,
        max_retries=0,
    )
    kwargs = {
        "model": model,
        "max_tokens": 1024,
        "temperature": temperature,
        "messages": [{"role": "user", "content": prompt}],
    }
    if system:
        kwargs["system"] = system
    resp = client.messages.create(**kwargs)
    usage = getattr(resp, "usage", None)
    return (
        "".join(b.text for b in resp.content if b.type == "text"),
        getattr(usage, "input_tokens", 0) or 0,
        getattr(usage, "output_tokens", 0) or 0,
    )


def _chat_deepseek_with_image(
    prompt: str, image_base64: str, media_type: str, system: str | None, model: str
):
    from openai import OpenAI

    if not settings.deepseek_api_key:
        raise RuntimeError("缺少 DEEPSEEK_API_KEY，请在 .env 中配置")
    client = OpenAI(
        api_key=settings.deepseek_api_key,
        base_url=settings.deepseek_base_url,
        timeout=settings.llm_timeout_seconds,
        max_retries=0,
    )
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    data_url = f"data:{media_type};base64,{image_base64}"
    messages.append(
        {
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": data_url}},
            ],
        }
    )
    resp = client.chat.completions.create(
        model=model,
        messages=messages,
        max_tokens=1024,
        temperature=0.0,
    )
    usage = getattr(resp, "usage", None)
    return (
        resp.choices[0].message.content or "",
        getattr(usage, "prompt_tokens", 0) or 0,
        getattr(usage, "completion_tokens", 0) or 0,
    )


def _chat_anthropic_with_image(
    prompt: str, image_base64: str, media_type: str, system: str | None, model: str
):
    from anthropic import Anthropic

    if not settings.anthropic_api_key:
        raise RuntimeError("缺少 ANTHROPIC_API_KEY，请在 .env 中配置")
    client = Anthropic(
        api_key=settings.anthropic_api_key,
        timeout=settings.llm_timeout_seconds,
        max_retries=0,
    )
    kwargs = {
        "model": model,
        "max_tokens": 1024,
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": media_type,
                            "data": image_base64,
                        },
                    },
                    {"type": "text", "text": prompt},
                ],
            }
        ],
    }
    if system:
        kwargs["system"] = system
    resp = client.messages.create(**kwargs)
    usage = getattr(resp, "usage", None)
    return (
        "".join(b.text for b in resp.content if b.type == "text"),
        getattr(usage, "input_tokens", 0) or 0,
        getattr(usage, "output_tokens", 0) or 0,
    )
