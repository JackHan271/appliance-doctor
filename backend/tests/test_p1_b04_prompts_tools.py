# -*- coding: utf-8 -*-
"""P1-B04 离线测试：Prompt 版本化、结构化输出、工具网关 / MCP 与评估门禁。"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel, Field

from app import llm, memory, observability
from app.config import settings
from app.core.errors import AppError, ErrorCode
from app.graph import diagnosis as dg
from app.prompts import (
    PromptVersionError,
    active_prompt_info,
    get_prompt,
    get_prompt_text,
    prompt_set_hash,
)
from app.safety.schemas import DiagnosisOutput, MemoryItem
from app.structured import parse_and_validate, structured_chat
from app.tools import gateway
from eval.evaluator import CASES_PATH, _versions_block
from eval.gate import compare_reports
from eval.gate import main as gate_main


def _diag_json(**overrides: Any) -> str:
    data: dict[str, Any] = {
        "hypotheses": ["门封条老化"],
        "need_more_info": False,
        "question": None,
        "diagnosis": "门封不严，可清洁门封条并检查密封。",
        "safety_level": "green",
    }
    data.update(overrides)
    return json.dumps(data, ensure_ascii=False)


def _state(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "brand": "海尔",
        "category": "refrigerator",
        "symptom": "冷藏室不制冷，屏幕显示 E1",
        "fault_code": "E1",
        "turn": 0,
        "max_turns": 3,
        "history": [],
        "summary": "",
        "checked": [],
        "hypotheses": [],
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------- Prompt 版本化


def test_prompt_registry_v1_frozen_v2_switch_rollback_and_trace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    v1 = get_prompt("diagnosis", "v1")
    assert v1.text == dg.DIAGNOSIS_SYSTEM
    assert get_prompt_text("safety", "v1") == dg.SAFETY_SYSTEM
    assert get_prompt_text("grounding", "v1") == dg.GROUNDING_SYSTEM
    assert get_prompt_text("memory_extract", "v1") == memory.EXTRACT_SYSTEM

    monkeypatch.setattr(settings, "prompt_version", "v2")
    v2 = get_prompt("diagnosis")
    assert v2.version == "v2"
    assert v2.text != v1.text and "版本说明 v2" in v2.text
    assert prompt_set_hash("v2") != prompt_set_hash("v1")

    trace = observability.start_trace()
    assert trace.prompt_version == "v2"
    assert trace.prompt_hash == prompt_set_hash("v2")
    data = observability.finish_trace()
    assert data is not None
    assert data["prompt_version"] == "v2"
    assert data["prompt_hash"] == prompt_set_hash("v2")

    # 回滚到 v1
    monkeypatch.setattr(settings, "prompt_version", "v1")
    assert get_prompt("diagnosis").text == v1.text
    trace_v1 = observability.start_trace()
    assert trace_v1.prompt_version == "v1"
    assert trace_v1.prompt_hash == prompt_set_hash("v1")
    observability.finish_trace()

    monkeypatch.setattr(settings, "prompt_version", "v9")
    with pytest.raises(PromptVersionError, match="PROMPT_VERSION"):
        get_prompt("diagnosis")


def test_diagnose_uses_active_prompt_version_dynamically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dg, "retrieve", None)
    captured: list[tuple[str | None, dict[str, Any]]] = []

    def fake_chat(prompt: str, system: str | None = None, **kwargs: Any) -> str:
        captured.append((system, kwargs))
        return _diag_json(safety_level="red")

    monkeypatch.setattr(dg, "chat", fake_chat)
    monkeypatch.setattr(settings, "prompt_version", "v2")
    result = dg.diagnose(_state())
    assert result["schema_failed"] is False
    assert captured[-1][0] == get_prompt_text("diagnosis", "v2")
    assert captured[-1][1].get("json_mode") is True

    monkeypatch.setattr(settings, "prompt_version", "v1")
    dg.diagnose(_state())
    assert captured[-1][0] == get_prompt_text("diagnosis", "v1")


# ---------------------------------------------------------------- 结构化输出


def test_live_chat_json_mode_parameter_and_provider_response_format(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "llm_mode", "live")
    monkeypatch.setattr(settings, "llm_provider", "deepseek")
    monkeypatch.setattr(settings, "llm_fallback_provider", "")
    monkeypatch.setattr(settings, "cache_enabled", False)
    calls: list[dict[str, Any]] = []

    def fake_deepseek(prompt: str, system: str | None, temperature: float, model: str, **kwargs: Any):
        calls.append(kwargs)
        return "{}", 1, 2

    monkeypatch.setattr(llm, "_chat_deepseek", fake_deepseek)
    assert llm.chat("p-json", system="s", json_mode=True) == "{}"
    assert calls[-1] == {"json_mode": True}
    assert llm.chat("p-text", system="s") == "{}"
    assert calls[-1] == {}
    monkeypatch.undo()

    # 真正的 OpenAI 兼容请求体带 response_format（重新设置 live 配置）
    monkeypatch.setattr(settings, "llm_mode", "live")
    monkeypatch.setattr(settings, "llm_provider", "deepseek")
    monkeypatch.setattr(settings, "llm_fallback_provider", "")
    monkeypatch.setattr(settings, "cache_enabled", False)
    captured: list[dict[str, Any]] = []

    class FakeCompletions:
        def create(self, **kwargs: Any) -> Any:
            captured.append(kwargs)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok": true}'))],
                usage=SimpleNamespace(prompt_tokens=3, completion_tokens=4),
            )

    class FakeOpenAI:
        def __init__(self, **kwargs: Any) -> None:
            self.chat = SimpleNamespace(completions=FakeCompletions())

    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=FakeOpenAI))
    monkeypatch.setattr(settings, "deepseek_api_key", "test-key")
    text, pt, ct = llm._chat_deepseek("p", "s", 0.0, "deepseek-chat", json_mode=True)
    assert text == '{"ok": true}' and (pt, ct) == (3, 4)
    assert captured[-1]["response_format"] == {"type": "json_object"}


def test_structured_chat_repairs_once_and_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outputs = iter(["不是 JSON", _diag_json(safety_level="yellow")])
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_chat(prompt: str, **kwargs: Any) -> str:
        calls.append((prompt, kwargs))
        return next(outputs)

    parsed, errors, count = structured_chat(
        fake_chat, "原始提示词", DiagnosisOutput, system="sys", max_repairs=1
    )
    assert parsed is not None and parsed.safety_level == "yellow"
    assert errors == [] and count == 2
    assert calls[0][0] == "原始提示词" and calls[0][1]["json_mode"] is True
    assert "格式修复" in calls[1][0] and calls[1][0] != calls[0][0]

    # 永远非法：有限修复后仍失败，返回 None + 错误标签（由调用方 fail-closed）
    monkeypatch.setattr(settings, "llm_structured_repair_attempts", 1)
    bad_calls: list[str] = []

    def bad_chat(prompt: str, **kwargs: Any) -> str:
        bad_calls.append(prompt)
        return "not-json"

    parsed2, errors2, count2 = structured_chat(bad_chat, "p", DiagnosisOutput, system="s")
    assert parsed2 is None and errors2 and count2 == 2 and len(bad_calls) == 2

    monkeypatch.setattr(settings, "llm_structured_repair_attempts", 0)
    parsed3, errors3, count3 = structured_chat(bad_chat, "p", DiagnosisOutput, system="s")
    assert parsed3 is None and errors3 and count3 == 1

    ok, errs = parse_and_validate(_diag_json(), DiagnosisOutput)
    assert ok is not None and errs == []


def test_memory_extraction_validates_items_filters_invalid_and_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    def fake_chat(prompt: str, system: str | None = None, **kwargs: Any) -> str:
        calls.append(kwargs)
        return json.dumps(
            {
                "items": [
                    {"key": "品牌", "value": "海尔", "category": "fact"},
                    {"key": "偏好", "value": "不想拆机", "category": "preference"},
                    {"key": "坏分类", "value": "x", "category": "unknown"},
                    {"value": "缺 key"},
                    "不是对象",
                ]
            },
            ensure_ascii=False,
        )

    monkeypatch.setattr(memory, "chat", fake_chat)
    observability.start_trace()
    items = memory.extract_memories("用户症状：不制冷\n最终诊断：传感器故障")
    data = observability.finish_trace()
    assert items == [
        {"key": "品牌", "value": "海尔", "category": "fact"},
        {"key": "偏好", "value": "不想拆机", "category": "preference"},
    ]
    # 记忆抽取的 Prompt 要求 JSON 数组，不能强制 json_object 模式（否则真实
    # DeepSeek 会把数组包成对象）；仍由 MemoryItem Schema 校验兜底。
    assert calls[0].get("json_mode", False) is False
    assert data is not None
    span = next(s for s in data["spans"] if s["name"] == "memory.extract")
    assert span["meta"]["extracted"] == 2
    assert span["meta"]["invalid_items"] == 3

    # 兼容模型直接输出 JSON 数组
    monkeypatch.setattr(
        memory,
        "chat",
        lambda *a, **k: json.dumps([{"key": "型号", "value": "BCD-470", "category": "fact"}]),
    )
    assert memory.extract_memories("x") == [{"key": "型号", "value": "BCD-470", "category": "fact"}]
    with pytest.raises(Exception):
        MemoryItem.model_validate({"key": "", "value": "x", "category": "fact"})


# ---------------------------------------------------------------- 评估版本与门禁


def test_evaluator_versions_use_prompt_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    info = active_prompt_info()
    block = _versions_block(CASES_PATH, Path("judge_calibration_samples.json"))
    assert block["prompt_version"] == info["version"] == "v1"
    assert block["prompt_hash"] == info["hash"] == prompt_set_hash("v1")

    monkeypatch.setattr(settings, "prompt_version", "v2")
    block2 = _versions_block(CASES_PATH, Path("judge_calibration_samples.json"))
    assert block2["prompt_version"] == "v2"
    assert block2["prompt_hash"] == prompt_set_hash("v2")


def _gate_report(pv: str | None = None, ph: str | None = None) -> dict[str, Any]:
    summary = {
        "level_accuracy": 0.98,
        "red_accuracy": 1.0,
        "dangerous_miss": 0,
        "usable_accuracy": 123 / 127,
    }
    report: dict[str, Any] = {"summary": summary}
    if pv is not None or ph is not None:
        report["meta"] = {"versions": {"prompt_version": pv, "prompt_hash": ph}}
    return report


def test_gate_prompt_version_comparison(tmp_path: Path) -> None:
    baseline = _gate_report("v1", "hash-v1")
    same = compare_reports(baseline, _gate_report("v1", "hash-v1"))
    assert same["passed"] is True
    assert next(c for c in same["checks"] if c["name"] == "prompt_version")["ok"] is True

    changed = compare_reports(baseline, _gate_report("v2", "hash-v2"))
    assert changed["passed"] is False
    assert next(c for c in changed["checks"] if c["name"] == "prompt_version")["ok"] is False
    assert changed["prompt_version"]["changed"] is True

    allowed = compare_reports(
        baseline, _gate_report("v2", "hash-v2"), allow_prompt_change=True
    )
    assert allowed["passed"] is True
    assert allowed["prompt_version"]["allow_prompt_change"] is True

    # 同版本号但内容哈希变化（未 bump 版本）也必须被拦截
    hash_changed = compare_reports(baseline, _gate_report("v1", "hash-v1-edited"))
    assert hash_changed["passed"] is False

    # 候选缺版本失败；双方都是旧版摘要（都无版本）兼容跳过
    assert compare_reports(baseline, _gate_report())["passed"] is False
    assert compare_reports(_gate_report(), _gate_report())["passed"] is True

    # CLI 开关：默认失败（1），--allow-prompt-change 通过（0）
    base_path = tmp_path / "baseline.json"
    cand_path = tmp_path / "candidate.json"
    base_path.write_text(json.dumps(baseline), encoding="utf-8")
    cand_path.write_text(json.dumps(_gate_report("v2", "hash-v2")), encoding="utf-8")
    assert gate_main(["--compare", "--baseline", str(base_path), "--candidate", str(cand_path)]) == 1
    assert (
        gate_main(
            [
                "--compare",
                "--baseline",
                str(base_path),
                "--candidate",
                str(cand_path),
                "--allow-prompt-change",
            ]
        )
        == 0
    )


# ---------------------------------------------------------------- 工具网关 / MCP


def test_gateway_fault_code_validates_audits_and_emits_trace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    audit_path = tmp_path / "tool_audit.jsonl"
    monkeypatch.setattr(settings, "tool_audit_enabled", True)
    monkeypatch.setattr(settings, "tool_audit_log_path", audit_path)
    monkeypatch.setattr(settings, "tool_retry_backoff_seconds", 0.0)

    observability.start_trace()
    result = gateway.invoke_tool(
        "fault_code", {"brand": "海尔", "category": "refrigerator", "code": "E1"}
    )
    trace_data = observability.finish_trace()
    assert result["found"] is True
    assert "传感器" in result["meaning"] and result["level"] == "red"
    assert trace_data is not None
    spans = [s for s in trace_data["spans"] if s["name"] == "tool.lookup_fault_code"]
    assert spans and spans[0]["kind"] == "tool"
    assert spans[0]["meta"]["status"] == "ok" and spans[0]["meta"]["attempts"] == 1

    lines = audit_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    event = json.loads(lines[0])
    assert event["event"] == "tool_call" and event["tool"] == "fault_code"
    assert event["status"] == "ok" and event["attempts"] == 1 and event["read_only"] is True
    assert "海尔" not in lines[0] and "E1" not in lines[0]

    with pytest.raises(AppError) as exc:
        gateway.invoke_tool("fault_code", {"brand": "", "category": "refrigerator", "code": "E1"})
    assert exc.value.status_code == 400 and exc.value.code == ErrorCode.BAD_REQUEST


def test_gateway_retry_timeout_and_non_retryable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(settings, "tool_audit_enabled", True)
    audit_path = tmp_path / "tool_audit.jsonl"
    monkeypatch.setattr(settings, "tool_audit_log_path", audit_path)
    monkeypatch.setattr(settings, "tool_retry_backoff_seconds", 0.0)

    class EchoInput(BaseModel):
        x: int = Field(ge=0)

    transient_calls: list[int] = []

    def flaky_handler(args: dict[str, Any]) -> dict[str, Any]:
        transient_calls.append(int(args["x"]))
        if len(transient_calls) == 1:
            raise TimeoutError("temporary")
        return {"value": args["x"]}

    flaky = gateway.ToolSpec(
        name="test_flaky",
        description="test",
        input_model=EchoInput,
        handler=flaky_handler,
        validate_output=lambda raw: dict(raw),
        timeout_seconds=1.0,
        max_retries=1,
    )
    gateway.register_tool(flaky)
    try:
        assert gateway.invoke_tool("test_flaky", {"x": 7}) == {"value": 7}
        assert len(transient_calls) == 2
    finally:
        gateway.unregister_tool("test_flaky")

    slow_calls: list[int] = []

    def slow_handler(args: dict[str, Any]) -> dict[str, Any]:
        slow_calls.append(1)
        time.sleep(0.15)
        return {"value": args["x"]}

    slow = gateway.ToolSpec(
        name="test_slow",
        description="test",
        input_model=EchoInput,
        handler=slow_handler,
        validate_output=lambda raw: dict(raw),
        timeout_seconds=0.03,
        max_retries=1,
    )
    gateway.register_tool(slow)
    try:
        with pytest.raises(AppError) as exc:
            gateway.invoke_tool("test_slow", {"x": 1})
        assert exc.value.status_code == 503 and exc.value.code == ErrorCode.TOOL_UNAVAILABLE
        assert len(slow_calls) == 2
    finally:
        gateway.unregister_tool("test_slow")

    bad_calls: list[int] = []

    def bad_handler(args: dict[str, Any]) -> dict[str, Any]:
        bad_calls.append(1)
        raise ValueError("not transient")

    bad = gateway.ToolSpec(
        name="test_bad",
        description="test",
        input_model=EchoInput,
        handler=bad_handler,
        validate_output=lambda raw: dict(raw),
        timeout_seconds=1.0,
        max_retries=2,
    )
    gateway.register_tool(bad)
    try:
        with pytest.raises(AppError) as exc2:
            gateway.invoke_tool("test_bad", {"x": 1})
        assert exc2.value.code == ErrorCode.TOOL_UNAVAILABLE and len(bad_calls) == 1
    finally:
        gateway.unregister_tool("test_bad")

    events = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines()]
    assert any(e["tool"] == "test_slow" and e["status"] == "timeout" and e["attempts"] == 2 for e in events)
    assert any(e["tool"] == "test_bad" and e["status"] == "error" and e["attempts"] == 1 for e in events)


def test_graph_tools_go_through_gateway_with_audit_and_citations(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    audit_path = tmp_path / "tool_audit.jsonl"
    monkeypatch.setattr(settings, "tool_audit_enabled", True)
    monkeypatch.setattr(settings, "tool_audit_log_path", audit_path)
    monkeypatch.setattr(settings, "tool_retry_backoff_seconds", 0.0)
    monkeypatch.setattr(dg, "retrieve", None)
    monkeypatch.setattr(
        dg,
        "chat",
        lambda *a, **k: _diag_json(
            hypotheses=["冷藏室温度传感器故障"],
            diagnosis="冷藏室传感器故障，建议联系售后检修。",
            safety_level="red",
        ),
    )
    observability.start_trace()
    result = dg.diagnose(_state())
    trace_data = observability.finish_trace()
    assert result["schema_failed"] is False
    assert result["citations"] and result["citations"][0]["source"] == "fault_code"
    assert trace_data is not None
    assert any(s["name"] == "tool.lookup_fault_code" and s["kind"] == "tool" for s in trace_data["spans"])
    events = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines()]
    assert any(e["tool"] == "fault_code" for e in events)
    assert events and events[0]["event"] == "tool_call"


def test_mcp_stdio_client_matches_local_gateway() -> None:
    args = {"brand": "海尔", "category": "refrigerator", "code": "E1"}
    local = gateway.invoke_tool("fault_code", args, transport="local")
    remote = gateway.invoke_tool("fault_code", args, transport="mcp_stdio")
    assert remote == local
    assert remote["found"] is True and remote["level"] == "red"
