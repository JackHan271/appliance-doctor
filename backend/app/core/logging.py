# -*- coding: utf-8 -*-
"""JSON 结构化日志（P0-B10）。

- 输出 timestamp / level / logger / message / request_id / trace_id / otel_trace_id；
- 只附带调用方显式传入的安全字段（method/path/status_code/duration_ms 等），
  不主动记录请求体、prompt、图片或密钥；
- 默认写 stderr；pytest 可通过显式 stream 或 LOG_JSON=0 关闭/隔离。
"""
from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone
from typing import Any

from ..config import settings
from .request_context import get_request_id

_SAFE_EXTRA_KEYS = ("method", "path", "status_code", "duration_ms", "stage", "reason")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _legacy_trace_id() -> str | None:
    try:
        from ..observability import get_trace

        trace = get_trace()
        return trace.trace_id if trace is not None else None
    except Exception:  # noqa: BLE001
        return None


def _otel_trace_id() -> str | None:
    try:
        from ..observability import get_otel_trace_id

        return get_otel_trace_id()
    except Exception:  # noqa: BLE001
        return None


class JsonFormatter(logging.Formatter):
    """把日志记录序列化为单行 JSON，自动带入请求/trace 上下文。"""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": _utc_now(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": get_request_id(),
            "trace_id": _legacy_trace_id(),
            "otel_trace_id": _otel_trace_id(),
        }
        for key in _SAFE_EXTRA_KEYS:
            if hasattr(record, key):
                payload[key] = getattr(record, key)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging(
    *,
    force: bool = False,
    stream: Any | None = None,
    json_output: bool | None = None,
    include_uvicorn: bool = True,
) -> logging.Handler | None:
    """配置根日志（及可选 uvicorn logger）。

    幂等：已安装带 `_app_json_handler` 标记的 handler 时，除非 force=True 否则不重复添加。
    返回新增的 handler（用于测试恢复），若未变更返回 None。
    """
    root = logging.getLogger()
    if not force and any(getattr(h, "_app_json_handler", False) for h in root.handlers):
        return None

    use_json = settings.log_json if json_output is None else json_output
    level = getattr(logging, str(settings.log_level).upper(), logging.INFO)
    handler = logging.StreamHandler(stream or sys.stderr)
    handler.setFormatter(
        JsonFormatter()
        if use_json
        else logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    )
    handler._app_json_handler = True  # type: ignore[attr-defined]
    handler.setLevel(level)

    root.handlers = [handler]
    root.setLevel(level)
    # 某些库（如旧版 Alembic fileConfig）会把已有 logger 标成 disabled；统一恢复 app.* logger
    for name, obj in list(logging.Logger.manager.loggerDict.items()):
        if isinstance(obj, logging.Logger) and (name == "app" or name.startswith("app.")):
            obj.disabled = False
    if include_uvicorn:
        for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
            logger = logging.getLogger(name)
            logger.handlers = [handler]
            logger.setLevel(level)
            logger.propagate = False
    return handler


def reset_logging_for_tests(
    root_handlers: list[logging.Handler],
    root_level: int,
    uvicorn_state: dict[str, tuple[list[logging.Handler], int, bool]] | None = None,
) -> None:
    """测试辅助：恢复 configure_logging 改动过的 logger 状态。"""
    root = logging.getLogger()
    root.handlers = root_handlers
    root.setLevel(root_level)
    for name, (handlers, level, propagate) in (uvicorn_state or {}).items():
        logger = logging.getLogger(name)
        logger.handlers = handlers
        logger.setLevel(level)
        logger.propagate = propagate
