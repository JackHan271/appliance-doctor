# -*- coding: utf-8 -*-
"""统一工具网关 / 注册表（P1-B04）。

设计要点：
- **单一实现来源**：MCP Server 与诊断图调用同一份 ToolSpec 处理器，避免两套行为漂移；
- **Pydantic 契约**：每个工具声明输入/输出 Schema，调用前校验入参、调用后校验出参；
- **可控执行**：每工具超时 + 仅对只读/幂等工具做有限瞬态重试；
- **可观测/可审计**：每次调用产出 `execute_tool` span（`tool.<name>`）与独立 JSONL 审计
  （不含参数原文、图片 base64 或 PII）；
- **传输可切换**：`TOOL_TRANSPORT=local`（默认，同进程低延迟）或 `mcp_stdio`
  （通过真实 MCP 客户端子进程调用 `app.mcp_server`，验证协议一致性）。
"""
from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from ..config import settings
from ..core.errors import AppError, ErrorCode
from ..observability import span
from ..runtime import context as runtime_context
from .fault_code import lookup_fault_code
from .nameplate import read_nameplate
from .safety_manual import search_safety_manual
from .symptom import identify_symptom

_rag_list_adapter: TypeAdapter[list[dict[str, Any]]] = TypeAdapter(list[dict[str, Any]])
_str_list_adapter: TypeAdapter[list[str]] = TypeAdapter(list[str])
_dict_adapter: TypeAdapter[dict[str, Any]] = TypeAdapter(dict[str, Any])

_AUDIT_LOCK = threading.Lock()


class ToolTimeoutError(TimeoutError):
    """工具调用超时（内部重试判断用，最终映射为 TOOL_UNAVAILABLE）。"""


class FaultCodeInput(BaseModel):
    brand: str = Field(min_length=1, max_length=100)
    category: str = Field(default="refrigerator", min_length=1, max_length=64)
    code: str = Field(min_length=1, max_length=64)
    load_type: str | None = Field(default=None, max_length=32)


class FaultCodeOutput(BaseModel):
    model_config = ConfigDict(extra="allow")

    found: bool = False
    brand: str | None = None
    category: str | None = None
    code: str | None = None
    meaning: str | None = None
    level: str | None = None
    source: str | None = None
    note: str | None = None


class VisionInput(BaseModel):
    image_base64: str = Field(min_length=1)
    media_type: str = Field(default="image/jpeg", max_length=64)


class SafetyManualInput(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    top_k: int = Field(default=3, ge=1, le=20)


class RagRetrieveInput(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    top_k: int = Field(default=3, ge=1, le=20)


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_model: type[BaseModel]
    handler: Callable[[dict[str, Any]], Any]
    validate_output: Callable[[Any], Any]
    span_name: str = ""
    timeout_seconds: float | None = None
    max_retries: int | None = None
    read_only: bool = True


# ---------------------------------------------------------------- 工具实现（唯一来源）


def _fault_code_handler(args: dict[str, Any]) -> dict[str, Any]:
    result = lookup_fault_code(
        args["brand"], args["category"], args["code"], args.get("load_type")
    )
    if not result:
        return {"found": False}
    return {"found": True, **result}


def _rag_retrieve_handler(args: dict[str, Any]) -> list[dict[str, Any]]:
    from .. import rag

    return rag.retrieve_hits(args["query"], top_k=int(args.get("top_k", 3)))


def _safety_manual_handler(args: dict[str, Any]) -> list[str]:
    return search_safety_manual(args["query"], int(args.get("top_k", 3)))


def _nameplate_handler(args: dict[str, Any]) -> dict[str, Any]:
    return read_nameplate(args["image_base64"], args.get("media_type") or "image/jpeg")


def _symptom_handler(args: dict[str, Any]) -> dict[str, Any]:
    return identify_symptom(args["image_base64"], args.get("media_type") or "image/jpeg")


def _validate_fault_code_output(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {"found": False}
    return FaultCodeOutput.model_validate(raw).model_dump()


def _validate_rag_output(raw: Any) -> list[dict[str, Any]]:
    return list(_rag_list_adapter.validate_python(raw or []))


def _validate_str_list(raw: Any) -> list[str]:
    return list(_str_list_adapter.validate_python(raw or []))


def _validate_dict(raw: Any) -> dict[str, Any]:
    return dict(_dict_adapter.validate_python(raw or {}))


_DEFAULT_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="fault_code",
        description="查询家电故障码含义与安全等级（确定性查表）",
        input_model=FaultCodeInput,
        handler=_fault_code_handler,
        validate_output=_validate_fault_code_output,
        span_name="tool.lookup_fault_code",
        read_only=True,
    ),
    ToolSpec(
        name="rag_retrieve",
        description="分库混合检索故障码/手册知识，返回结构化来源与片段",
        input_model=RagRetrieveInput,
        handler=_rag_retrieve_handler,
        validate_output=_validate_rag_output,
        span_name="tool.rag_retrieve",
        read_only=True,
    ),
    ToolSpec(
        name="safety_manual",
        description="检索通用家电安全手册/说明书中的安全须知",
        input_model=SafetyManualInput,
        handler=_safety_manual_handler,
        validate_output=_validate_str_list,
        read_only=True,
    ),
    ToolSpec(
        name="nameplate",
        description="用视觉模型识别家电铭牌的品牌、型号与品类",
        input_model=VisionInput,
        handler=_nameplate_handler,
        validate_output=_validate_dict,
        max_retries=0,
        read_only=True,
    ),
    ToolSpec(
        name="symptom",
        description="用视觉模型识别照片中的故障现象与可能原因",
        input_model=VisionInput,
        handler=_symptom_handler,
        validate_output=_validate_dict,
        max_retries=0,
        read_only=True,
    ),
)

_TOOLS: dict[str, ToolSpec] = {spec.name: spec for spec in _DEFAULT_SPECS}


def register_tool(spec: ToolSpec, *, replace: bool = False) -> None:
    """注册工具（主要是测试/扩展用）；默认拒绝覆盖同名工具。"""
    if spec.name in _TOOLS and not replace:
        raise ValueError(f"工具已存在：{spec.name}")
    _TOOLS[spec.name] = spec


def unregister_tool(name: str) -> None:
    if name not in {s.name for s in _DEFAULT_SPECS}:
        _TOOLS.pop(name, None)


def reset_tools() -> None:
    """恢复默认工具注册表（测试隔离用）。"""
    _TOOLS.clear()
    _TOOLS.update({spec.name: spec for spec in _DEFAULT_SPECS})


def get_tool(name: str) -> ToolSpec:
    spec = _TOOLS.get(name)
    if spec is None:
        raise AppError(
            f"未知工具：{name}",
            status_code=400,
            code=ErrorCode.BAD_REQUEST,
            details={"tool": name},
        )
    return spec


def list_tools() -> list[ToolSpec]:
    return [_TOOLS[name] for name in sorted(_TOOLS)]


def local_tool_call(name: str, arguments: dict[str, Any] | None = None) -> Any:
    """同进程直调（供 MCP Server handler 使用）：校验输入/输出，不做网关重试/审计。"""
    spec = get_tool(name)
    try:
        validated = spec.input_model.model_validate(arguments or {})
    except ValidationError as exc:
        raise AppError(
            f"工具 {name} 入参非法",
            status_code=400,
            code=ErrorCode.BAD_REQUEST,
            details={"tool": name},
        ) from exc
    return spec.validate_output(spec.handler(validated.model_dump()))


# ---------------------------------------------------------------- 审计与辅助


def _safe_preview(name: str, payload: dict[str, Any]) -> str:
    if name == "fault_code":
        return f"{payload.get('brand', '')}/{payload.get('code', '')}"
    if "query" in payload:
        return str(payload.get("query", ""))[:80]
    if "image_base64" in payload:
        return "[image]"
    return name


def build_tool_audit_event(
    *,
    tool: str,
    transport: str,
    duration_ms: float,
    status: str,
    attempts: int,
    read_only: bool,
    error: str | None = None,
) -> dict[str, Any]:
    from ..core.request_context import get_request_id
    from ..observability import get_trace

    trace = get_trace()
    ctx = runtime_context.current_run_context()
    event: dict[str, Any] = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "event": "tool_call",
        "tool": tool,
        "transport": transport,
        "duration_ms": round(duration_ms, 1),
        "status": status,
        "attempts": attempts,
        "read_only": bool(read_only),
        "request_id": get_request_id(),
        "trace_id": trace.trace_id if trace is not None else None,
        "run_id": ctx.run_id if ctx is not None else None,
    }
    if error:
        event["error"] = error[:160]
    return event


def write_tool_audit(event: dict[str, Any]) -> None:
    """追加 JSONL；失败静默（审计不拖垮主流程）。测试通过 fixture 关闭。"""
    if not getattr(settings, "tool_audit_enabled", True):
        return
    path = Path(settings.tool_audit_log_path)
    try:
        with _AUDIT_LOCK:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
    except OSError:
        return


def _is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, (ToolTimeoutError, TimeoutError, ConnectionError, OSError)):
        return True
    try:
        from ..runtime.resilience import is_transient_error

        return bool(is_transient_error(exc))
    except Exception:  # noqa: BLE001
        return False


def _call_with_timeout(fn: Callable[[], Any], timeout: float) -> Any:
    if timeout is None or timeout <= 0:
        return fn()
    executor = ThreadPoolExecutor(max_workers=1)
    future = executor.submit(fn)
    try:
        return future.result(timeout=timeout)
    except FuturesTimeoutError as exc:
        future.cancel()
        raise ToolTimeoutError(f"工具调用超过 {timeout}s") from exc
    finally:
        executor.shutdown(wait=False, cancel_futures=True)


def invoke_tool(
    name: str,
    arguments: dict[str, Any] | BaseModel | None = None,
    *,
    transport: str | None = None,
) -> Any:
    """统一工具调用入口：入参校验 → 超时/重试 → 输出校验 → span/审计。"""
    spec = get_tool(name)
    raw_args = arguments.model_dump() if isinstance(arguments, BaseModel) else dict(arguments or {})
    try:
        validated = spec.input_model.model_validate(raw_args)
    except ValidationError as exc:
        raise AppError(
            f"工具 {name} 入参非法",
            status_code=400,
            code=ErrorCode.BAD_REQUEST,
            details={"tool": name},
        ) from exc
    payload = validated.model_dump()

    chosen = (transport or settings.tool_transport or "local").strip().lower()
    if chosen not in {"local", "mcp_stdio"}:
        raise AppError(
            f"未知工具传输方式：{chosen}",
            status_code=500,
            code=ErrorCode.INTERNAL_ERROR,
        )
    timeout = spec.timeout_seconds if spec.timeout_seconds is not None else settings.tool_timeout_seconds
    configured_retries = spec.max_retries if spec.max_retries is not None else settings.tool_max_retries
    max_attempts = 1 + (max(0, int(configured_retries)) if spec.read_only else 0)
    backoff = max(0.0, float(getattr(settings, "tool_retry_backoff_seconds", 0.05)))
    started = time.perf_counter()

    with span(
        spec.span_name or f"tool.{name}",
        "tool",
        input_preview=_safe_preview(name, payload),
        tool=name,
        transport=chosen,
        read_only=spec.read_only,
    ) as s:
        last_exc: BaseException | None = None
        attempts_made = 0
        for attempt in range(1, max_attempts + 1):
            attempts_made = attempt
            try:
                if chosen == "mcp_stdio":
                    from .mcp_client import call_mcp_tool as _call_mcp_tool

                    raw_result = _call_with_timeout(
                        lambda: _call_mcp_tool(name, payload, timeout_seconds=timeout), timeout
                    )
                else:
                    raw_result = _call_with_timeout(lambda: spec.handler(payload), timeout)
                result = spec.validate_output(raw_result)
                duration_ms = (time.perf_counter() - started) * 1000
                s.meta.update({"status": "ok", "attempts": attempt, "read_only": spec.read_only})
                write_tool_audit(
                    build_tool_audit_event(
                        tool=name,
                        transport=chosen,
                        duration_ms=duration_ms,
                        status="ok",
                        attempts=attempt,
                        read_only=spec.read_only,
                    )
                )
                return result
            except AppError as exc:
                # 入参/图片治理等业务拒绝：不重试、不包装成 TOOL_UNAVAILABLE，保留 4xx 语义
                duration_ms = (time.perf_counter() - started) * 1000
                s.meta.update(
                    {"status": "rejected", "attempts": attempt, "error_code": exc.code}
                )
                write_tool_audit(
                    build_tool_audit_event(
                        tool=name,
                        transport=chosen,
                        duration_ms=duration_ms,
                        status="rejected",
                        attempts=attempt,
                        read_only=spec.read_only,
                        error=f"{exc.code}: {exc.message}",
                    )
                )
                raise
            except Exception as exc:  # noqa: BLE001 - 统一映射/审计后决定是否重试
                last_exc = exc
                will_retry = attempt < max_attempts and _is_retryable(exc)
                if will_retry:
                    if backoff:
                        time.sleep(min(backoff * attempt, 1.0))
                    continue
                break

        assert last_exc is not None
        duration_ms = (time.perf_counter() - started) * 1000
        status = "timeout" if isinstance(last_exc, (ToolTimeoutError, TimeoutError)) else "error"
        s.meta.update({"status": status, "attempts": attempts_made, "read_only": spec.read_only})
        write_tool_audit(
            build_tool_audit_event(
                tool=name,
                transport=chosen,
                duration_ms=duration_ms,
                status=status,
                attempts=attempts_made,
                read_only=spec.read_only,
                error=f"{type(last_exc).__name__}: {last_exc}",
            )
        )
        raise AppError(
            f"工具 {name} 调用失败",
            status_code=503,
            code=ErrorCode.TOOL_UNAVAILABLE,
            details={"tool": name, "error_type": type(last_exc).__name__},
        ) from last_exc


__all__ = [
    "FaultCodeInput",
    "FaultCodeOutput",
    "RagRetrieveInput",
    "SafetyManualInput",
    "ToolSpec",
    "ToolTimeoutError",
    "VisionInput",
    "build_tool_audit_event",
    "get_tool",
    "invoke_tool",
    "list_tools",
    "local_tool_call",
    "register_tool",
    "reset_tools",
    "unregister_tool",
    "write_tool_audit",
]
