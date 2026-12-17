"""陌生访客验证发现问题的回归测试（P1-B12 后修复）。"""
from __future__ import annotations

from typing import Any

import pytest

from app import memory as memory_module
from app.graph import diagnosis as dg
from app.services.diagnosis import build_initial_state, enrich_fault_code, run_diagnosis
from app.tools.fault_code import extract_fault_code


def test_extract_fault_code_from_symptom_text() -> None:
    assert extract_fault_code("海尔", "refrigerator", "冷藏室不制冷，屏幕显示 E1") == "E1"
    assert extract_fault_code("海尔", "refrigerator", "显示 e1 不制冷") == "E1"
    assert extract_fault_code("美的", "refrigerator", "E6 超温报警") == "E6"
    # 边界：E10 不能被 E1 误匹配
    assert extract_fault_code("海尔", "refrigerator", "显示 E10") is None
    # H/L 这类组合码拆成单码匹配；查表时 lookup_fault_code 仍能命中
    assert extract_fault_code("海尔", "refrigerator", "屏幕显示 H/L 提示") == "H"
    # 未知品牌 / 无故障码文本
    assert extract_fault_code("未知品牌", "refrigerator", "屏幕显示 E1") is None
    assert extract_fault_code("海尔", "refrigerator", "冰箱有异味") is None
    assert extract_fault_code("海尔", "refrigerator", "") is None


def test_enrich_and_build_initial_state_derives_fault_code() -> None:
    payload = {"brand": "海尔", "category": "refrigerator", "symptom": "冷藏室不制冷，屏幕显示 E1"}
    enriched = enrich_fault_code(payload)
    assert enriched["fault_code"] == "E1"
    assert "fault_code" not in payload  # 不修改调用方传入 dict

    state = build_initial_state(payload)
    assert state["fault_code"] == "E1"
    # 显式给出的 fault_code 优先，不被文本覆盖
    explicit = build_initial_state(
        {"brand": "海尔", "category": "refrigerator", "symptom": "显示 E6", "fault_code": "E1"}
    )
    assert explicit["fault_code"] == "E1"


def test_run_diagnosis_passes_derived_fault_code_to_graph(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    class _FakeGraph:
        def invoke(self, state: Any, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
            captured.update(state)
            return {
                "status": "done",
                "diagnosis": "冷藏室传感器故障",
                "safety_level": "red",
                "safety_check": "维持 red",
                "hypotheses": ["传感器故障"],
                "turn": 1,
                "grounded": True,
                "grounding_notes": "",
                "evidence": ["故障码 E1 查表结果"],
                "citations": [],
                "evidence_status": "supported",
            }

    monkeypatch.setattr(dg, "graph", _FakeGraph())

    resp = run_diagnosis(
        {"brand": "海尔", "category": "refrigerator", "symptom": "冷藏室不制冷，屏幕显示 E1"}
    )

    assert captured["fault_code"] == "E1"
    assert resp["status"] == "done"
    assert resp["safety_level"] == "red"


def test_memory_payload_accepts_single_flat_object() -> None:
    # 真实 DeepSeek 在 JSON Object 模式下可能返回单条扁平对象（带 type 字段）
    raw = '{"type": "json_object", "key": "品牌", "value": "海尔冰箱", "category": "fact"}'
    items, errors = memory_module._parse_memory_payload(raw)
    assert items and len(items) == 1 and errors == []

    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(memory_module, "chat", lambda *a, **k: raw)
        extracted = memory_module.extract_memories("用户症状：不制冷冷藏室")
    finally:
        monkeypatch.undo()
    assert extracted == [{"key": "品牌", "value": "海尔冰箱", "category": "fact"}]

    # 真实 DeepSeek JSON 模式可能把数组包在 {"type":"json_object","content":[...]}
    wrapped = '{"type":"json_object","content":[{"key":"型号","value":"BCD-470","category":"fact"}]}'
    items2, _ = memory_module._parse_memory_payload(wrapped)
    assert len(items2) == 1 and items2[0]["key"] == "型号"


def test_memory_write_includes_brand_and_model_in_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_remember(user_id: str, symptom: str, diagnosis: str, history: list[dict]) -> int:
        captured.update(user_id=user_id, symptom=symptom, diagnosis=diagnosis)
        return 1

    monkeypatch.setattr(dg, "remember_from_conversation", fake_remember)
    dg.memory_write(
        {
            "user_id": "u1",
            "brand": "海尔",
            "model": "BCD-470WDPG",
            "symptom": "冷藏室不制冷，屏幕显示 E1",
            "diagnosis": "冷藏室传感器异常",
            "history": [],
        }
    )
    assert "海尔" in captured["symptom"]
    assert "BCD-470WDPG" in captured["symptom"]
    assert "冷藏室不制冷" in captured["symptom"]
