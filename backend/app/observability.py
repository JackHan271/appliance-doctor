# -*- coding: utf-8 -*-
"""可观测性：给每次 LLM / 工具 / 图节点调用打点（自研 trace + OTel GenAI 桥接）。

设计要点：
- 用 contextvars 保存「当前 trace」，天然适配多线程与 async，业务代码不用透传参数；
- 每次调用产出一个 Span（名称 / 类型 / 耗时 / token / 输入输出摘要）；
- 一次请求的所有 span 汇总成一条 trace，可落盘、可查询、可告警；
- 默认只记摘要（截断），不把完整 prompt 写进日志，避免泄露与日志膨胀；
- P0-B10：叠加 OpenTelemetry GenAI 语义约定（experimental）span 树：
  `invoke_agent`（一次诊断）→ `chat`（LLM 调用）/ `execute_tool`（工具/RAG）→ 内部节点；
  旧版 `Trace.to_dict()` / 响应 trace 字段保持兼容，同时保留 `otel_trace_id`。
- OTLP 导出通过环境变量配置（OTEL_EXPORTER_OTLP_ENDPOINT / HEADERS），未配置时不联网；
  导出初始化/结束失败都被吞掉，不能拖垮诊断主流程。

用法：
    with span("diagnose", "node", input_preview=symptom) as s:
        ...
        record_usage(s, prompt_tokens=120, completion_tokens=80)
"""
from __future__ import annotations

import contextvars
import json
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

try:  # OTel 为可选运行时依赖：缺失/初始化失败时自动退回纯自研 trace
    from opentelemetry import context as otel_context
    from opentelemetry import trace as otel_trace
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    from opentelemetry.trace import SpanKind, Status, StatusCode

    _OTEL_AVAILABLE = True
except Exception:  # noqa: BLE001 - 依赖缺失不能影响服务启动
    _OTEL_AVAILABLE = False

from .config import settings
from .core import metrics

PREVIEW = 200  # 输入/输出摘要的最大字符数

# 落盘目录（trace 日志）；不存在会自动创建
TRACE_DIR = Path(__file__).resolve().parent.parent / "logs"

# OTel GenAI 语义约定仍处于 experimental 阶段（2026 年），属性名按 gen_ai.* 记录，
# 后续规范变化时只需调整本模块的属性映射。
GENAI_OPERATION = "gen_ai.operation.name"
GENAI_REQUEST_MODEL = "gen_ai.request.model"
GENAI_INPUT_TOKENS = "gen_ai.usage.input_tokens"
GENAI_OUTPUT_TOKENS = "gen_ai.usage.output_tokens"
GENAI_TOOL_NAME = "gen_ai.tool.name"
GENAI_AGENT_NAME = "gen_ai.agent.name"
GENAI_CONVERSATION_ID = "gen_ai.conversation.id"

_tracer_provider: Any = None
_tracer: Any = None
_provider_configured = False
_otel_lock = threading.Lock()


def _parse_headers(raw: str) -> dict[str, str]:
    """解析 OTLP_HEADERS（key1=value1,key2=value2）；value 内可含 `=`。"""
    headers: dict[str, str] = {}
    for item in (raw or "").split(","):
        if "=" not in item:
            continue
        key, value = item.split("=", 1)
        key = key.strip()
        if key:
            headers[key] = value.strip()
    return headers


def configure_otel(tracer_provider: Any = None, *, force: bool = False) -> Any:
    """显式设置（或重置）OTel TracerProvider；测试用 InMemorySpanExporter 时调用。

    未配置 OTLP endpoint 且未显式传入 provider 时，`_get_tracer()` 返回 None，
    不创建 SDK/provider、不联网、不产生额外开销。
    """
    global _tracer_provider, _tracer, _provider_configured
    with _otel_lock:
        if _provider_configured and not force:
            return _tracer
        _provider_configured = True
        _tracer_provider = tracer_provider if _OTEL_AVAILABLE else None
        _tracer = (
            _tracer_provider.get_tracer("appliance_doctor")
            if _tracer_provider is not None and _OTEL_AVAILABLE
            else None
        )
        return _tracer


def _get_tracer() -> Any:
    """懒加载 tracer：仅在启用且配置了 OTLP endpoint（或测试注入 provider）时创建。"""
    global _tracer_provider, _tracer, _provider_configured
    if not _OTEL_AVAILABLE or not settings.otel_enabled:
        return None
    if _provider_configured:
        return _tracer
    with _otel_lock:
        if _provider_configured:
            return _tracer
        _provider_configured = True
        endpoint = (settings.otel_exporter_otlp_endpoint or "").strip()
        if not endpoint:
            return None
        try:
            provider = TracerProvider(
                resource=Resource.create({"service.name": settings.otel_service_name})
            )
            headers = _parse_headers(settings.otel_exporter_otlp_headers)
            exporter = OTLPSpanExporter(
                endpoint=endpoint,
                headers=headers or None,
                timeout=5,
            )
            provider.add_span_processor(
                BatchSpanProcessor(
                    exporter,
                    schedule_delay_millis=2000,
                    export_timeout_millis=5000,
                )
            )
            _tracer_provider = provider
            _tracer = provider.get_tracer("appliance_doctor")
        except Exception:  # noqa: BLE001 - 导出器初始化失败不影响业务
            _tracer_provider = None
            _tracer = None
        return _tracer


def shutdown_otel() -> None:
    """应用关闭时尽量 flush/关闭 provider（失败静默）。"""
    global _tracer_provider, _tracer, _provider_configured
    with _otel_lock:
        provider, _tracer_provider, _tracer = _tracer_provider, None, None
        _provider_configured = False
    if provider is not None:
        try:
            provider.shutdown()
        except Exception:  # noqa: BLE001
            pass


def get_otel_trace_id() -> str | None:
    """返回当前 OTel 上下文中的 trace_id（32 位 hex）；无 OTel/无活动 span 返回 None。"""
    if not _OTEL_AVAILABLE:
        return None
    try:
        ctx = otel_trace.get_current_span().get_span_context()
        if ctx and ctx.is_valid:
            return format(ctx.trace_id, "032x")
    except Exception:  # noqa: BLE001
        return None
    return None


@dataclass
class Span:
    name: str
    kind: str  # llm | tool | node | agent
    start: float = field(default_factory=time.perf_counter)
    end: float = 0.0
    model: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    input_preview: str = ""
    output_preview: str = ""
    error: str = ""
    cached: bool = False
    meta: dict = field(default_factory=dict)
    otel_span: Any = field(default=None, repr=False, compare=False)

    @property
    def duration_ms(self) -> float:
        end = self.end or time.perf_counter()
        return round((end - self.start) * 1000, 1)

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    def to_dict(self) -> dict:
        d = {
            "name": self.name,
            "kind": self.kind,
            "duration_ms": self.duration_ms,
            "model": self.model,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "input_preview": self.input_preview,
            "output_preview": self.output_preview,
            "error": self.error,
            "cached": self.cached,
            "meta": self.meta,
            "total_tokens": self.total_tokens,
        }
        return d


@dataclass
class Trace:
    trace_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    spans: list = field(default_factory=list)
    otel_trace_id: str = ""
    otel_span: Any = field(default=None, repr=False, compare=False)
    otel_token: Any = field(default=None, repr=False, compare=False)
    prompt_version: str = ""
    prompt_hash: str = ""

    def to_dict(self) -> dict:
        d = {
            "trace_id": self.trace_id,
            "otel_trace_id": self.otel_trace_id or None,
            "total_ms": round(sum(s.duration_ms for s in self.spans), 1),
            "total_tokens": sum(s.total_tokens for s in self.spans),
            "llm_calls": sum(1 for s in self.spans if s.kind == "llm"),
            "cache_hits": sum(1 for s in self.spans if s.cached),
            "prompt_version": self.prompt_version or None,
            "prompt_hash": self.prompt_hash or None,
            "spans": [s.to_dict() for s in self.spans],
        }
        return d


_current: contextvars.ContextVar[Optional[Trace]] = contextvars.ContextVar(
    "current_trace", default=None
)


def _cut(text: str, n: int = PREVIEW) -> str:
    text = text or ""
    return text if len(text) <= n else text[:n] + "…"


def start_trace(thread_id: str | None = None, user_id: str | None = None) -> Trace:
    """开始一条 trace，并设为当前上下文；同时开启 OTel 根 span `invoke_agent`。

    P1-B04：记录当前生效的 Prompt 版本/集合哈希，供 trace 与评估报告追溯。
    """
    t = Trace()
    try:
        from .prompts import active_prompt_info

        info = active_prompt_info()
        t.prompt_version = str(info.get("version") or "")
        t.prompt_hash = str(info.get("hash") or "")
    except Exception:  # noqa: BLE001 - 版本信息读取失败不影响主流程
        pass
    _current.set(t)
    tracer = _get_tracer()
    if tracer is not None:
        try:
            attrs: dict[str, Any] = {
                GENAI_OPERATION: "invoke_agent",
                GENAI_AGENT_NAME: settings.otel_service_name or "appliance-doctor",
                "app.trace_id": t.trace_id,
            }
            if t.prompt_version:
                attrs["app.prompt_version"] = t.prompt_version
            if t.prompt_hash:
                attrs["app.prompt_hash"] = t.prompt_hash
            if thread_id:
                attrs[GENAI_CONVERSATION_ID] = str(thread_id)
            root_span = tracer.start_span(
                "invoke_agent",
                kind=SpanKind.INTERNAL,
                attributes=attrs,
            )
            t.otel_span = root_span
            t.otel_token = otel_context.attach(otel_trace.set_span_in_context(root_span))
            ctx = root_span.get_span_context()
            if ctx and ctx.is_valid:
                t.otel_trace_id = format(ctx.trace_id, "032x")
        except Exception:  # noqa: BLE001
            t.otel_span = None
            t.otel_token = None
            t.otel_trace_id = ""
    return t


def get_trace() -> Optional[Trace]:
    return _current.get()


def finish_trace(persist: bool = False) -> Optional[dict]:
    """结束当前 trace，返回字典；persist=True 时落盘到 logs/。"""
    t = _current.get()
    if t is None:
        return None
    data = t.to_dict()
    root_span = t.otel_span
    token = t.otel_token
    if root_span is not None:
        try:
            root_span.set_attribute("app.total_ms", float(data["total_ms"]))
            root_span.set_attribute("app.total_tokens", int(data["total_tokens"]))
            root_span.set_attribute("app.llm_calls", int(data["llm_calls"]))
            root_span.set_attribute("app.cache_hits", int(data["cache_hits"]))
            has_error = any(bool(s.error) for s in t.spans)
            root_span.set_status(
                Status(StatusCode.ERROR if has_error else StatusCode.OK)
            )
            root_span.end()
        except Exception:  # noqa: BLE001
            pass
    if token is not None:
        try:
            otel_context.detach(token)
        except Exception:  # noqa: BLE001
            pass
    if persist:
        try:
            TRACE_DIR.mkdir(parents=True, exist_ok=True)
            path = TRACE_DIR / f"trace-{t.trace_id}.json"
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            data["path"] = str(path)
        except OSError:
            pass
    _current.set(None)
    return data


def _otel_span_attrs(name: str, kind: str, input_preview: str, model: str, meta: dict) -> tuple[str, Any, dict[str, Any]]:
    """把自研 span 映射为 OTel GenAI 语义约定：名称、SpanKind、安全属性。"""
    attrs: dict[str, Any] = {
        "app.span_name": name,
        "app.span_kind": kind or "internal",
        "app.input_length": len(input_preview or ""),
    }
    if not _OTEL_AVAILABLE:
        return name, None, attrs
    if kind == "agent" or name == "invoke_agent":
        attrs[GENAI_OPERATION] = "invoke_agent"
        attrs[GENAI_AGENT_NAME] = settings.otel_service_name or "appliance-doctor"
        return "invoke_agent", SpanKind.INTERNAL, attrs
    if kind == "llm":
        attrs[GENAI_OPERATION] = "chat"
        attrs[GENAI_REQUEST_MODEL] = model or "unknown"
        if meta.get("task"):
            attrs["app.task"] = str(meta["task"])
        return "chat", SpanKind.CLIENT, attrs
    if kind == "tool":
        attrs[GENAI_OPERATION] = "execute_tool"
        attrs[GENAI_TOOL_NAME] = name
        return "execute_tool", SpanKind.INTERNAL, attrs
    attrs["app.operation"] = kind or "internal"
    return name, SpanKind.INTERNAL, attrs


@contextmanager
def _otel_span_context(otel_name: str, kind: Any, attrs: dict[str, Any]):
    tracer = _get_tracer()
    if tracer is None:
        yield None
        return
    cm = None
    try:
        cm = tracer.start_as_current_span(
            otel_name,
            kind=kind,
            attributes=attrs,
            record_exception=False,
            set_status_on_exception=False,
        )
        span_obj = cm.__enter__()
    except Exception:  # noqa: BLE001
        yield None
        return
    try:
        yield span_obj
    finally:
        try:
            cm.__exit__(None, None, None)
        except Exception:  # noqa: BLE001
            pass


@contextmanager
def span(name: str, kind: str, input_preview: str = "", model: str = "", **meta):
    """上下文管理器：自动记录耗时与异常，并同步创建 OTel span（若已启用/配置）。

        with span("lookup_fault_code", "tool", input_preview=code) as s:
            ...
    """
    s = Span(name=name, kind=kind, input_preview=_cut(input_preview), model=model, meta=meta)
    t = _current.get()
    if t is not None:
        t.spans.append(s)

    otel_name, otel_kind, attrs = _otel_span_attrs(name, kind, input_preview, model, meta)
    with _otel_span_context(otel_name, otel_kind, attrs) as otel_span:
        s.otel_span = otel_span
        try:
            yield s
        except Exception as exc:  # 记录异常后原样抛出，不吞
            s.error = f"{type(exc).__name__}: {exc}"
            s.end = time.perf_counter()
            if otel_span is not None:
                try:
                    otel_span.record_exception(exc)
                    otel_span.set_status(Status(StatusCode.ERROR, type(exc).__name__))
                except Exception:  # noqa: BLE001
                    pass
            raise
        else:
            s.end = time.perf_counter()
            if otel_span is not None:
                try:
                    otel_span.set_attribute("app.duration_ms", float(s.duration_ms))
                    otel_span.set_status(Status(StatusCode.OK))
                except Exception:  # noqa: BLE001
                    pass


def record_usage(s: Span, prompt_tokens: int = 0, completion_tokens: int = 0,
                 output: str = "", cached: bool = False) -> None:
    """把 token 用量与输出摘要写回 span，并同步 OTel 属性与 Prometheus 指标。"""
    s.prompt_tokens = prompt_tokens or 0
    s.completion_tokens = completion_tokens or 0
    s.cached = cached
    if output:
        s.output_preview = _cut(output)

    if s.otel_span is not None:
        try:
            s.otel_span.set_attribute(GENAI_INPUT_TOKENS, int(s.prompt_tokens))
            s.otel_span.set_attribute(GENAI_OUTPUT_TOKENS, int(s.completion_tokens))
            if s.model:
                s.otel_span.set_attribute(GENAI_REQUEST_MODEL, s.model)
            s.otel_span.set_attribute("app.cached", bool(s.cached))
            s.otel_span.set_attribute("app.output_length", len(output or ""))
        except Exception:  # noqa: BLE001
            pass

    task = str(s.meta.get("task") or ("vision" if "image" in s.name else "unknown"))
    metrics.record_llm_call(s.model, task, s.cached)
    metrics.record_llm_tokens(s.model, s.prompt_tokens, s.completion_tokens)


def summarize(trace_dict: Optional[dict]) -> str:
    """给人看的一行摘要。"""
    if not trace_dict:
        return "(无 trace)"
    return (
        f"trace {trace_dict['trace_id']}｜{trace_dict['total_ms']}ms｜"
        f"{trace_dict['llm_calls']} 次 LLM｜{trace_dict['total_tokens']} tokens｜"
        f"缓存命中 {trace_dict['cache_hits']}"
    )
