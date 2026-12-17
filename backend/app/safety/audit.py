"""只追加 JSONL 安全审计（P0-B07）。

每条记录不包含原始用户输入、完整 prompt、密钥或原始 PII；只记录
request_id / trace_id / user_id / 命中规则 / 等级变化等结构化字段。
写入失败不影响主流程（审计是增强项）。
"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..config import settings
from ..core import metrics

_LOCK = threading.Lock()
_FORBIDDEN_KEYS = {
    "symptom",
    "answer",
    "diagnosis",
    "prompt",
    "raw",
    "raw_prompt",
    "system_prompt",
    "image_base64",
    "api_key",
    "secret",
    "token",
}


def build_audit_event(stage: str, **fields: Any) -> dict[str, Any]:
    """补充时间戳、request_id、trace_id 后返回可写入的事件字典。"""
    from ..core.request_context import get_request_id

    trace_id = None
    try:
        from ..observability import get_trace

        trace = get_trace()
        trace_id = trace.trace_id if trace is not None else None
    except Exception:
        trace_id = None

    event: dict[str, Any] = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "event": "safety_guardrail",
        "stage": stage,
        "request_id": get_request_id(),
        "trace_id": trace_id,
    }
    for key, value in fields.items():
        if key in _FORBIDDEN_KEYS:
            continue
        event[key] = value
    return event


def _block_reason(event: dict[str, Any]) -> str | None:
    """从审计事件提取“拦截/升级/兜底”原因；普通审查放行不计入拦截指标。"""
    if event.get("blocked"):
        triggers = event.get("input_triggers") or event.get("rule_triggers") or []
        return str(triggers[0]) if triggers else "blocked"
    if event.get("downgrade_blocked"):
        return "downgrade_blocked"
    if event.get("schema_failed"):
        return "schema_failed"
    if event.get("dangerous_steps_sanitized"):
        return "dangerous_steps_sanitized"
    return None


def write_audit(event: dict[str, Any]) -> None:
    """追加写入 JSONL（并更新 Prometheus 拦截计数）；失败静默（不拖垮诊断主流程）。"""
    if not settings.audit_log_enabled:
        return
    path = Path(settings.audit_log_path)
    safe_event = {k: v for k, v in event.items() if k not in _FORBIDDEN_KEYS}
    reason = _block_reason(safe_event)
    if reason:
        metrics.record_safety_event(str(safe_event.get("stage") or "unknown"), reason)
    try:
        with _LOCK:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(safe_event, ensure_ascii=False, default=str) + "\n")
    except OSError:
        return
