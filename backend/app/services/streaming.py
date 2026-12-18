# -*- coding: utf-8 -*-
"""SSE 流式诊断（P1-B03）。

设计要点：
- 基于 LangGraph `astream_events(version="v2")` 消费节点事件，不改变诊断图/安全/引用语义；
- 对外事件：`node_start` / `node_end` / `tool` / `retrieval` / `safety` / `token` / `done` / `error`；
- 同步与流式共用 `services.diagnosis` 的初始 state 与最终响应组装，保证字段语义一致；
- 沿用 P1-B01 RunContext（预算/超时/取消/幂等）与 observability trace；
- 客户端断开 / 生成器关闭时取消 RunContext、关闭图事件流、清理运行注册表；
- 流开始后的异常统一以结构化 `error` 终止事件收尾，不泄露堆栈；
- token 事件：live 非流式 provider 与 mock/replay 下按确定性分块输出节点文本；
  如需真实逐 token 流，可在后续版本为 llm 增加 stream 模式，本模块协议保持兼容。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Callable, Iterable
from typing import Any
from uuid import uuid4

from langgraph.types import Command

from .. import observability
from ..config import settings
from ..core import metrics
from ..core.errors import AppError, ErrorCode
from ..core.request_context import get_request_id, new_request_id
from ..graph import diagnosis as dg
from ..media.images import sanitize_image_payload
from ..runtime import RunContext, activate_run
from .diagnosis import (
    build_clarification_response,
    build_diagnose_response,
    build_initial_state,
    enrich_fault_code,
)

logger = logging.getLogger("app.streaming")

NODE_NAMES = frozenset({"diagnose", "ask_user", "grounding_check", "safety_review", "memory_write"})
SSE_EVENT_TYPES = (
    "node_start",
    "node_end",
    "tool",
    "retrieval",
    "safety",
    "token",
    "done",
    "error",
)
_APP_ERROR_STATUS = {
    ErrorCode.RUN_TIMEOUT: "timeout",
    ErrorCode.RUN_CANCELLED: "cancelled",
    ErrorCode.RUN_BUDGET_EXCEEDED: "budget_exceeded",
    ErrorCode.LLM_UNAVAILABLE: "llm_unavailable",
}


def now_ms() -> int:
    return int(time.time() * 1000)


def chunk_text(text: str, size: int | None = None) -> list[str]:
    """把文本按固定字符数切成确定性分块（不改变内容/顺序，过滤空块）。"""
    if not text:
        return []
    step = max(1, int(size if size is not None else settings.sse_token_chunk_chars))
    return [text[i : i + step] for i in range(0, len(text), step)]


def encode_sse(event: str, data: dict, event_id: int | str | None = None) -> str:
    """编码为标准 SSE 帧：`id: ...\\nevent: ...\\ndata: ...\\n\\n`。"""
    lines: list[str] = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event}")
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str)
    for line in payload.splitlines() or [""]:
        lines.append(f"data: {line}")
    return "\n".join(lines) + "\n\n"


def heartbeat_frame() -> str:
    return ": heartbeat\n\n"


def _chunks_for_output(output: dict) -> tuple[str, str]:
    """返回 (channel, text)：x 追问优先 question，否则 diagnosis。"""
    if output.get("need_more_info") and (output.get("question") or "").strip():
        return "question", str(output.get("question") or "")
    text = str(output.get("diagnosis") or "")
    return "diagnosis", text


def _safe_source_list(hits: Iterable[dict]) -> list[dict]:
    """只暴露轻量来源摘要（doc_id/source/title），不把完整 snippet/用户输入放进事件。"""
    out: list[dict] = []
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        out.append(
            {
                "doc_id": hit.get("doc_id"),
                "source": hit.get("source"),
                "title": hit.get("title"),
                "page": hit.get("page"),
            }
        )
        if len(out) >= 5:
            break
    return out


def _request_id() -> str:
    return get_request_id() or new_request_id()


async def _close_stream(stream: object | None) -> None:
    if stream is None:
        return
    aclose = getattr(stream, "aclose", None)
    if aclose is None:
        return
    try:
        await aclose()
    except Exception:  # noqa: BLE001 - 清理失败不影响流收尾
        pass


async def _core_stream_events(
    payload: dict,
    *,
    cancel_check: Callable[[], bool] | None = None,
) -> AsyncIterator[tuple[str, dict]]:
    """核心事件流：yield (event_type, data)，不含 SSE 编码/心跳。"""
    payload = enrich_fault_code(sanitize_image_payload(payload))
    thread_id = payload.get("thread_id") or str(uuid4())
    answer = payload.get("answer")
    config = {"configurable": {"thread_id": thread_id}}
    ctx = RunContext(
        user_id=payload.get("user_id"),
        thread_id=thread_id,
        timeout_seconds=settings.run_timeout_seconds,
        token_budget=settings.run_token_budget,
        step_budget=settings.run_step_budget,
        over_budget_policy=settings.run_over_budget_policy,
        idempotency_key=payload.get("idempotency_key"),
        cancel_check=cancel_check,
    )
    request_id = _request_id()
    observability.start_trace(thread_id=thread_id, user_id=payload.get("user_id"))
    finished = False
    trace: dict | None = None
    node_counter = 0
    open_nodes: list[str] = []
    final_state: dict | None = None
    stream: Any = None

    def _finish(status: str) -> dict | None:
        nonlocal finished, trace
        if not finished:
            trace = observability.finish_trace()
            finished = True
            try:
                metrics.record_agent_run(status)
            except Exception:  # noqa: BLE001 - 指标失败不影响收尾
                pass
        return trace

    try:
        with activate_run(ctx):
            if answer is not None:
                graph_input: dict | Command = Command(resume=answer)
            else:
                graph_input = build_initial_state(payload)
            stream = dg.graph.astream_events(graph_input, config=config, version="v2")
            async for ev in stream:
                ev_kind = ev.get("event")
                name = ev.get("name")
                if name not in NODE_NAMES:
                    if ev_kind == "on_chain_end" and name == "LangGraph":
                        out = (ev.get("data") or {}).get("output")
                        if isinstance(out, dict):
                            final_state = out
                    continue

                data = ev.get("data") or {}
                if ev_kind == "on_chain_start":
                    node_counter += 1
                    open_nodes.append(name)
                    yield (
                        "node_start",
                        {
                            "node": name,
                            "step": node_counter,
                            "run_id": ctx.run_id,
                            "thread_id": thread_id,
                            "timestamp": now_ms(),
                        },
                    )
                    continue

                if ev_kind != "on_chain_end":
                    continue

                output = data.get("output")
                if not isinstance(output, dict):
                    output = {}

                if name == "diagnose":
                    evidence_hits = [h for h in (output.get("evidence_hits") or []) if isinstance(h, dict)]
                    faulthits = [h for h in evidence_hits if h.get("source") == "fault_code"]
                    raghits = [h for h in evidence_hits if h.get("source") != "fault_code"]
                    base = {"run_id": ctx.run_id, "thread_id": thread_id, "node": name}
                    if payload.get("fault_code") or faulthits:
                        yield (
                            "tool",
                            {
                                **base,
                                "tool": "lookup_fault_code",
                                "fault_code": payload.get("fault_code"),
                                "found": bool(faulthits),
                                "status": "completed",
                            },
                        )
                    yield (
                        "tool",
                        {
                            **base,
                            "tool": "rag_retrieve",
                            "hits": len(raghits),
                            "status": "completed",
                        },
                    )
                    citations = [c for c in (output.get("citations") or []) if isinstance(c, dict)]
                    evidence_status = str(output.get("evidence_status") or "insufficient")
                    yield (
                        "retrieval",
                        {
                            **base,
                            "hits": len(evidence_hits),
                            "rag_hits": len(raghits),
                            "documents": _safe_source_list(evidence_hits),
                            "sufficient": evidence_status == "supported",
                            "evidence_status": evidence_status,
                            "citations_count": len(citations),
                        },
                    )
                    channel, text = _chunks_for_output(output)
                    for idx, chunk in enumerate(chunk_text(text)):
                        yield (
                            "token",
                            {
                                **base,
                                "channel": channel,
                                "text": chunk,
                                "index": idx,
                            },
                        )

                if name == "safety_review":
                    yield (
                        "safety",
                        {
                            "run_id": ctx.run_id,
                            "thread_id": thread_id,
                            "node": name,
                            "safety_level": output.get("safety_level"),
                            "safety_check": output.get("safety_check"),
                            "rule_level": output.get("rule_level"),
                            "rule_triggers": list(output.get("rule_triggers") or []),
                            "downgrade_blocked": bool(output.get("downgrade_blocked")),
                            "schema_errors": list(output.get("schema_errors") or []),
                        },
                    )

                if name in open_nodes:
                    open_nodes.remove(name)
                yield (
                    "node_end",
                    {
                        "node": name,
                        "step": node_counter if node_counter else None,
                        "run_id": ctx.run_id,
                        "thread_id": thread_id,
                        "timestamp": now_ms(),
                    },
                )

            # 多轮反问：astream_events 的最终 output 不带 __interrupt__，
            # 通过 ask_user 节点已 start 未 end 判定中断，并补一条 node_end(interrupted)。
            if final_state is None:
                raise AppError(
                    "诊断流未返回最终状态",
                    status_code=500,
                    code=ErrorCode.INTERNAL_ERROR,
                )
            interrupted = "ask_user" in open_nodes
            if interrupted:
                open_nodes.remove("ask_user")
                yield (
                    "node_end",
                    {
                        "node": "ask_user",
                        "step": node_counter if node_counter else None,
                        "run_id": ctx.run_id,
                        "thread_id": thread_id,
                        "timestamp": now_ms(),
                        "interrupted": True,
                    },
                )

            if final_state.get("guardrail_blocked"):
                status = "blocked"
            elif final_state.get("__interrupt__") or interrupted:
                status = "need_info"
            else:
                status = "done"
            trace = _finish(status)
            if interrupted and not final_state.get("__interrupt__"):
                done_payload = build_clarification_response(
                    thread_id=thread_id,
                    run_id=ctx.run_id,
                    question=final_state.get("question") or "请补充更多信息",
                    questions=list(final_state.get("questions") or []),
                    trace=trace,
                )
            else:
                done_payload = build_diagnose_response(
                    final_state,
                    thread_id=thread_id,
                    run_id=ctx.run_id,
                    trace=trace,
                    debug=bool(payload.get("debug")),
                )
            yield ("done", done_payload)

    except AppError as exc:
        _finish(_APP_ERROR_STATUS.get(exc.code, "error"))
        yield (
            "error",
            {
                "code": exc.code,
                "message": exc.message,
                "request_id": request_id,
                "run_id": ctx.run_id,
                "details": exc.details,
            },
        )
    except (asyncio.CancelledError, GeneratorExit):
        ctx.cancel()
        _finish("cancelled")
        raise
    except Exception:  # noqa: BLE001 - 流内异常必须结构化收尾
        logger.exception("stream diagnosis failed run_id=%s", ctx.run_id)
        _finish("error")
        yield (
            "error",
            {
                "code": ErrorCode.INTERNAL_ERROR,
                "message": "服务器内部错误",
                "request_id": request_id,
                "run_id": ctx.run_id,
            },
        )
    finally:
        await _close_stream(stream)
        if not finished:
            ctx.cancel()
            _finish("cancelled")


async def _with_heartbeats(
    source: AsyncIterator[tuple[str, dict]],
    interval: float,
) -> AsyncIterator[tuple[str, dict]]:
    """在事件间隔超过 interval 秒时插入 heartbeat 事件；interval<=0 直通。"""
    if interval <= 0:
        try:
            async for item in source:
                yield item
        finally:
            await _close_stream(source)
        return

    iterator = source.__aiter__()
    pending: asyncio.Future[tuple[str, dict]] | None = asyncio.ensure_future(iterator.__anext__())
    try:
        while pending is not None:
            done, _ = await asyncio.wait({pending}, timeout=interval)
            if not done:
                yield ("heartbeat", {})
                continue
            try:
                item = pending.result()
            except StopAsyncIteration:
                pending = None
                break
            yield item
            pending = asyncio.ensure_future(iterator.__anext__())
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
            try:
                await pending
            except (asyncio.CancelledError, StopAsyncIteration):
                pass
        await _close_stream(iterator)


def stream_diagnosis_events(
    payload: dict,
    *,
    cancel_check: Callable[[], bool] | None = None,
    heartbeat_seconds: float | None = None,
) -> AsyncIterator[tuple[str, dict]]:
    """对外事件流（含可选 heartbeat）；路由层负责 SSE 编码。"""
    interval = settings.sse_heartbeat_seconds if heartbeat_seconds is None else heartbeat_seconds
    source = _core_stream_events(payload, cancel_check=cancel_check)
    return _with_heartbeats(source, interval)
