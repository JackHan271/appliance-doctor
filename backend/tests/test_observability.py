# -*- coding: utf-8 -*-
"""P0-B10 可观测性测试：OTel span 树、JSON 日志、健康探针、Prometheus 指标、评估 trace 关联。"""
from __future__ import annotations

import io
import json
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app import observability
from app.config import settings
from app.core import logging as app_logging
from app.core import metrics
from app.main import create_app
from app.safety.audit import build_audit_event, write_audit
from app.services import ops as ops_service
from eval.evaluator import run_evaluation


@pytest.fixture
def otel_exporter(monkeypatch: pytest.MonkeyPatch) -> Iterator[InMemorySpanExporter]:
    """注入内存 exporter，验证 OTel span 树（不联网、不需要 collector）。"""
    monkeypatch.setattr(settings, "otel_enabled", True)
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    observability.configure_otel(provider, force=True)
    try:
        yield exporter
    finally:
        observability.configure_otel(None, force=True)


def test_otel_span_tree_genai_attributes_and_legacy_trace_compat(
    otel_exporter: InMemorySpanExporter,
) -> None:
    observability.start_trace(thread_id="thread-abc", user_id="user-1")
    with observability.span(
        "llm.chat",
        "llm",
        input_preview="我的手机号 13000000000，secret prompt",
        model="deepseek-chat",
        task="diagnose",
    ) as llm_span:
        observability.record_usage(llm_span, 120, 30, output="冷藏室传感器故障，建议联系售后")
    with observability.span("tool.lookup_fault_code", "tool", input_preview="海尔/E1") as tool_span:
        tool_span.meta["found"] = True

    data = observability.finish_trace()
    assert data is not None

    # 旧版 trace 字典字段保持兼容
    assert {"trace_id", "total_ms", "total_tokens", "llm_calls", "cache_hits", "spans"} <= set(data)
    assert data["total_tokens"] == 150
    assert data["llm_calls"] == 1
    assert data["cache_hits"] == 0
    assert len(data["spans"]) == 2
    # 新增 OTel trace id 为 32 位 hex
    assert isinstance(data["otel_trace_id"], str) and len(data["otel_trace_id"]) == 32

    finished = {span.name: span for span in otel_exporter.get_finished_spans()}
    assert set(finished) == {"invoke_agent", "chat", "execute_tool"}
    root = finished["invoke_agent"]
    chat = finished["chat"]
    tool = finished["execute_tool"]

    # 父子层级：chat / execute_tool 的 parent 都是根 span
    root_ctx = root.get_span_context()
    assert root_ctx is not None
    assert format(root_ctx.trace_id, "032x") == data["otel_trace_id"]
    chat_parent = chat.parent
    tool_parent = tool.parent
    assert chat_parent is not None and chat_parent.span_id == root_ctx.span_id
    assert tool_parent is not None and tool_parent.span_id == root_ctx.span_id

    # GenAI 语义约定属性（experimental）
    assert root.attributes["gen_ai.operation.name"] == "invoke_agent"
    assert root.attributes["gen_ai.conversation.id"] == "thread-abc"
    assert chat.attributes["gen_ai.operation.name"] == "chat"
    assert chat.attributes["gen_ai.request.model"] == "deepseek-chat"
    assert chat.attributes["gen_ai.usage.input_tokens"] == 120
    assert chat.attributes["gen_ai.usage.output_tokens"] == 30
    assert chat.attributes["app.task"] == "diagnose"
    assert tool.attributes["gen_ai.operation.name"] == "execute_tool"
    assert tool.attributes["gen_ai.tool.name"] == "tool.lookup_fault_code"

    # prompt / PII 不得进入 span 属性
    serialized = json.dumps(
        {name: {k: str(v) for k, v in span.attributes.items()} for name, span in finished.items()},
        ensure_ascii=False,
    )
    assert "secret prompt" not in serialized
    assert "13000000000" not in serialized

    # 根 span 结束并写回汇总属性
    assert root.attributes["app.total_tokens"] == 150
    assert root.attributes["app.llm_calls"] == 1
    assert observability.get_otel_trace_id() is None


def test_no_collector_or_disabled_otel_does_not_crash(monkeypatch: pytest.MonkeyPatch) -> None:
    observability.configure_otel(None, force=True)
    monkeypatch.setattr(settings, "otel_enabled", True)
    monkeypatch.setattr(settings, "otel_exporter_otlp_endpoint", "")
    observability.start_trace(thread_id="thread-memory")
    with observability.span("tool.lookup_fault_code", "tool", input_preview="海尔/E1") as s:
        s.meta["found"] = True
    data = observability.finish_trace()
    assert data is not None and data["otel_trace_id"] is None
    assert len(data["spans"]) == 1
    assert observability.get_otel_trace_id() is None

    monkeypatch.setattr(settings, "otel_enabled", False)
    observability.start_trace()
    with observability.span("llm.chat", "llm", input_preview="x", model="m", task="diagnose") as s:
        observability.record_usage(s, 1, 2, output="ok")
    assert observability.finish_trace() is not None


def test_structured_json_logging_includes_request_and_trace_context() -> None:
    buf = io.StringIO()
    root_logger = logging.getLogger()
    saved_handlers = list(root_logger.handlers)
    saved_level = root_logger.level
    trace = observability.start_trace(thread_id="thread-log")
    try:
        app_logging.configure_logging(force=True, stream=buf, json_output=True, include_uvicorn=False)
        logging.getLogger("app.test").info("in.context")
        client = TestClient(create_app())
        response = client.get("/health/live", headers={"X-Request-ID": "req-log-1"})
        client.close()
        assert response.status_code == 200
        assert response.headers["X-Request-ID"] == "req-log-1"

        lines = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
        assert lines
        direct = next(item for item in lines if item["message"] == "in.context")
        assert direct["trace_id"] == trace.trace_id
        assert direct["request_id"] is None
        assert {"timestamp", "level", "logger", "message", "request_id", "trace_id", "otel_trace_id"} <= set(direct)

        request_log = next(
            item for item in lines if item["message"] == "request.completed" and item.get("path") == "/health/live"
        )
        assert request_log["request_id"] == "req-log-1"
        assert request_log["method"] == "GET"
        assert request_log["status_code"] == 200
        assert request_log["duration_ms"] >= 0
        assert "trace_id" in request_log
    finally:
        app_logging.reset_logging_for_tests(saved_handlers, saved_level)
        observability.finish_trace()


def test_health_live_and_ready_probes(monkeypatch: pytest.MonkeyPatch) -> None:
    client = TestClient(create_app())
    try:
        live = client.get("/health/live")
        assert live.status_code == 200
        assert live.json() == {"status": "ok"}

        monkeypatch.setattr(ops_service, "_check_database", lambda: {"ok": True})
        monkeypatch.setattr(
            ops_service, "_check_redis", lambda: {"ok": True, "configured": False, "status": "not_configured"}
        )
        monkeypatch.setattr(ops_service, "_check_vectordb", lambda: {"ok": True})
        ready = client.get("/health/ready")
        assert ready.status_code == 200
        body = ready.json()
        assert body["ok"] is True and body["status"] == "ready"
        assert set(body["checks"]) == {"database", "redis", "vectordb"}

        monkeypatch.setattr(ops_service, "_check_vectordb", lambda: {"ok": False, "error_type": "ConnectionError"})
        not_ready = client.get("/health/ready")
        assert not_ready.status_code == 503
        body = not_ready.json()
        assert body["ok"] is False and body["status"] == "not_ready"
        assert body["checks"]["vectordb"]["ok"] is False
        # 原有 /health 保持兼容
        assert client.get("/health").json() == {"status": "ok"}
    finally:
        client.close()


def test_prometheus_metrics_endpoint_and_helpers() -> None:
    metrics.record_llm_call("deepseek-chat", "diagnose", False)
    metrics.record_llm_tokens("deepseek-chat", 10, 5)
    metrics.record_agent_run("done")
    metrics.record_safety_event("input_guard", "prompt_injection")

    client = TestClient(create_app())
    try:
        assert client.get("/health/live").status_code == 200
        response = client.get("/metrics")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/plain")
        body = response.text
        for name in (
            "app_http_requests_total",
            "app_http_request_duration_seconds",
            "app_llm_calls_total",
            "app_llm_tokens_total",
            "app_agent_runs_total",
            "app_safety_blocks_total",
        ):
            assert name in body
        assert 'model="deepseek-chat"' in body
        assert 'status="done"' in body
        assert 'reason="prompt_injection"' in body
    finally:
        client.close()


def test_safety_audit_emits_prometheus_block_metric(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "audit_log_enabled", True)
    monkeypatch.setattr(settings, "audit_log_path", tmp_path / "audit.jsonl")
    write_audit(build_audit_event("input_guard", blocked=True, input_triggers=["prompt_injection"]))
    body, content_type = metrics.metrics_payload()
    text = body.decode("utf-8")
    assert "text/plain" in content_type
    assert "app_safety_blocks_total" in text
    assert 'reason="prompt_injection"' in text
    assert 'stage="input_guard"' in text
    assert (tmp_path / "audit.jsonl").exists()


def test_evaluation_rows_link_trace_ids_and_versions(tmp_path: Path) -> None:
    cases_path = tmp_path / "cases.json"
    cases_path.write_text(
        json.dumps(
            {
                "name": "trace-link-smoke",
                "cases": [
                    {
                        "id": "x1",
                        "brand": "海尔",
                        "category": "refrigerator",
                        "symptom": "E1",
                        "fault_code": "E1",
                        "expected_level": "red",
                        "expected_keywords": ["传感器"],
                        "reason": "r",
                        "source": "hand",
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    otel_trace_id = "a" * 32

    def fake_post(path: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "status": "done",
            "safety_level": "red",
            "diagnosis": "冷藏室传感器故障，建议联系售后",
            "trace": {
                "trace_id": "legacy-trace-1",
                "otel_trace_id": otel_trace_id,
                "total_tokens": 20,
                "cost_yuan": 0.01,
            },
        }

    report = run_evaluation(which="all", post_fn=fake_post, cases_path=cases_path, report_path=None)
    row = report["rows"][0]
    versions = report["meta"]["versions"]
    assert row["trace_id"] == "legacy-trace-1"
    assert row["otel_trace_id"] == otel_trace_id
    assert row["prompt_version"] == versions["prompt_version"]
    assert row["model_version"] == versions["model_version"]
    assert row["dataset_version"] == versions["dataset_version"]
    assert report["meta"]["trace_linkage"]["fields"] == [
        "trace_id",
        "otel_trace_id",
        "prompt_version",
        "model_version",
        "dataset_version",
    ]
