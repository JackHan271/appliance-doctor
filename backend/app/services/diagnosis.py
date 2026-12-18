"""诊断业务编排：调用 LangGraph 诊断图、整理 trace 摘要与响应。"""
from __future__ import annotations

from collections.abc import Callable
from uuid import uuid4

from langgraph.types import Command

from .. import observability
from ..citations import finalize_diagnosis
from ..config import settings
from ..core import metrics
from ..core.errors import AppError, ErrorCode
from ..cost import cost_of_trace
from ..graph import diagnosis as dg
from ..media.images import sanitize_image_payload
from ..runtime import RunContext, activate_run
from ..tools.fault_code import extract_fault_code

INITIAL_FIELDS = (
    "brand",
    "category",
    "load_type",
    "model",
    "symptom",
    "fault_code",
    "image_base64",
    "media_type",
    "user_id",
)
# 兼容旧内部名称
_INITIAL_FIELDS = INITIAL_FIELDS


def enrich_fault_code(payload: dict) -> dict:
    """未显式提供 fault_code 时，从症状文本中确定性提取已知故障码。

    不修改调用方传入的 dict；已有 fault_code 时保持原值（不覆盖显式输入）。
    """
    data = dict(payload)
    existing = str(data.get("fault_code") or "").strip()
    if existing:
        data["fault_code"] = existing
        return data
    symptom = str(data.get("symptom") or "")
    if not symptom:
        return data
    code = extract_fault_code(
        str(data.get("brand") or ""),
        str(data.get("category") or "refrigerator"),
        symptom,
    )
    if code:
        data["fault_code"] = code
    return data


def build_initial_state(payload: dict) -> dict:
    """把首轮请求 payload 转成诊断图初始 state（同步与 SSE 共用）。"""
    payload = enrich_fault_code(payload)
    initial = {k: payload.get(k) for k in INITIAL_FIELDS if payload.get(k) is not None}
    initial.update(
        turn=0,
        max_turns=payload.get("max_turns", 3),
        history=[],
        checked=[],
        hypotheses=[],
        summary="",  # 上下文工程：滚动摘要初始为空
    )
    return initial


def build_clarification_response(
    *,
    thread_id: str,
    run_id: str,
    question: object,
    questions: list[dict] | None = None,
    trace: dict | None,
) -> dict:
    """多轮反问（need_info）响应；同步/interrupt 与 SSE ask_user 检测共用。"""
    payload: dict = {
        "status": "need_info",
        "thread_id": thread_id,
        "run_id": run_id,
        "question": question,
        "trace": trace_brief(trace),
    }
    if questions:
        payload["questions"] = questions
    return payload


def build_diagnose_response(
    result: dict,
    *,
    thread_id: str,
    run_id: str,
    trace: dict | None,
    debug: bool = False,
) -> dict:
    """根据图最终状态组装响应（同步、SSE、后台任务语义一致）。"""
    interrupts = result.get("__interrupt__", [])
    if interrupts:
        q = interrupts[0].value if hasattr(interrupts[0], "value") else interrupts[0]
        return build_clarification_response(
            thread_id=thread_id,
            run_id=run_id,
            question=q,
            questions=list(result.get("questions") or []),
            trace=trace,
        )

    evidence = [str(e) for e in (result.get("evidence") or [])]
    citations = list(result.get("citations") or [])
    diagnosis_text, evidence_status = finalize_diagnosis(
        result.get("diagnosis"),
        citations,
        len(evidence),
    )

    return {
        "status": "done",
        "thread_id": thread_id,
        "run_id": run_id,
        "diagnosis": diagnosis_text,
        "safety_level": result.get("safety_level"),
        "safety_check": result.get("safety_check"),
        "hypotheses": result.get("hypotheses"),
        "turns": result.get("turn"),
        # 证据核验结果：是否被检索证据支撑、核验意见、检回的证据条数
        "grounded": result.get("grounded"),
        "grounding_notes": result.get("grounding_notes"),
        "evidence_count": len(evidence),
        "evidence": evidence,
        "citations": citations,
        "evidence_status": evidence_status,
        # P1-B07：red 高风险 / 证据不足 / 护栏拦截时建议引导转人工售后（前端仍可自行判断）
        "handoff_recommended": bool(
            result.get("safety_level") == "red"
            or evidence_status == "insufficient"
            or result.get("guardrail_blocked")
        ),
        "trace": trace_brief(trace, detail=debug),
    }


def run_diagnosis(
    payload: dict,
    *,
    cancel_check: Callable[[], bool] | None = None,
) -> dict:
    """诊断主逻辑（同步）。被同步端点与后台任务共用。

    payload 由 API 层用 DiagnoseRequest 校验后传入（model_dump(exclude_none=True)）。
    注意必须通过 dg.graph 动态取图：lifespan 里 Redis checkpointer 初始化会替换该全局对象。
    P1-B01：每次运行创建 RunContext，预算/超时/取消在节点、工具与 LLM 调用处强制执行。
    P1-B09：若含图片则确保先经过统一校验/净化（已由路由净化的请求不会重复压缩）。
    """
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

    observability.start_trace(thread_id=thread_id, user_id=payload.get("user_id"))
    agent_status = "error"
    with activate_run(ctx):
        try:
            if answer is not None:
                result = dg.graph.invoke(Command(resume=answer), config=config)
            else:
                result = dg.graph.invoke(build_initial_state(payload), config=config)
            if result.get("guardrail_blocked"):
                agent_status = "blocked"
            elif result.get("__interrupt__"):
                agent_status = "need_info"
            else:
                agent_status = "done"
        except AppError as exc:
            if exc.code == ErrorCode.RUN_TIMEOUT:
                agent_status = "timeout"
            elif exc.code == ErrorCode.RUN_CANCELLED:
                agent_status = "cancelled"
            elif exc.code == ErrorCode.RUN_BUDGET_EXCEEDED:
                agent_status = "budget_exceeded"
            raise
        finally:
            trace = observability.finish_trace()
            try:
                metrics.record_agent_run(agent_status)
            except Exception:  # noqa: BLE001 - 指标失败不影响主流程
                pass

    return build_diagnose_response(
        result,
        thread_id=thread_id,
        run_id=ctx.run_id,
        trace=trace,
        debug=bool(payload.get("debug")),
    )


def trace_brief(trace: dict | None, detail: bool = False) -> dict | None:
    """给响应附上 trace 摘要（默认只给汇总，debug 时给完整 span）。"""
    if not trace:
        return None
    brief = {
        "trace_id": trace["trace_id"],
        "otel_trace_id": trace.get("otel_trace_id"),
        "total_ms": trace["total_ms"],
        "total_tokens": trace["total_tokens"],
        "llm_calls": trace["llm_calls"],
        "cache_hits": trace["cache_hits"],
        "cost_yuan": cost_of_trace(trace),
        "prompt_version": trace.get("prompt_version"),
        "prompt_hash": trace.get("prompt_hash"),
    }
    if detail:
        brief["spans"] = trace["spans"]
    return brief
