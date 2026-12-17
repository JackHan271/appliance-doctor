# -*- coding: utf-8 -*-
"""P0-B06 离线运行模式（live / mock / replay）与 fixture 回放测试。"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from app import config, embedding, llm, memory, offline, rerank
from app.config import BASE_DIR, settings
from app.graph import diagnosis as dg
from app.json_utils import parse_json

FIXTURES = BASE_DIR / "fixtures"


@pytest.fixture(autouse=True)
def _offline_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """每个用例固定默认模型/fixture 目录，避免受本机 .env 或不同模型配置影响。"""
    monkeypatch.setattr(settings, "llm_provider", "deepseek")
    monkeypatch.setattr(settings, "deepseek_model", "deepseek-chat")
    monkeypatch.setattr(settings, "deepseek_model_strong", "")
    monkeypatch.setattr(settings, "deepseek_model_light", "")
    monkeypatch.setattr(settings, "cache_enabled", False)
    monkeypatch.setattr(settings, "embedding_provider", "bge")
    monkeypatch.setattr(settings, "embedding_dim", 512)
    monkeypatch.setattr(settings, "rerank_enabled", True)
    monkeypatch.setattr(settings, "rerank_model", "BAAI/bge-reranker-base")
    monkeypatch.setattr(settings, "fixtures_dir", FIXTURES)
    # DATA_DIR 在 .env 中可能是相对路径（默认按 backend 为 cwd 设计）；测试不依赖 cwd
    monkeypatch.setattr(settings, "data_dir", BASE_DIR.parent / "data")
    # 默认回到 live；需要离线模式的用例自行 monkeypatch
    monkeypatch.setattr(settings, "llm_mode", "live")
    monkeypatch.setattr(settings, "embedding_mode", "live")
    monkeypatch.setattr(settings, "rerank_mode", "live")


def _core_state() -> dict[str, Any]:
    return {
        "brand": "海尔",
        "category": "refrigerator",
        "symptom": "冷藏室不制冷，屏幕显示 E1",
        "fault_code": "E1",
        "turn": 0,
        "max_turns": 3,
        "history": [],
        "hypotheses": [],
        "summary": "",
        "checked": [],
    }


# ---------------------------------------------------------------- 默认 / live


def test_default_modes_are_live() -> None:
    assert offline.normalize_mode(None, setting_name="LLM_MODE") == "live"
    assert offline.normalize_mode("LIVE", setting_name="LLM_MODE") == "live"
    # 类属性是 config 模块导入时从环境变量读取的默认值（仓库默认未设置这些变量）
    assert config.Settings.llm_mode == "live"
    assert config.Settings.embedding_mode == "live"
    assert config.Settings.rerank_mode == "live"


def test_live_mode_still_uses_real_provider_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str | None, float, str]] = []

    def fake_deepseek(prompt: str, system: str | None, temperature: float, model: str):
        calls.append((prompt, system, temperature, model))
        return "live-provider-response", 11, 7

    monkeypatch.setattr(llm, "_chat_deepseek", fake_deepseek)
    out = llm.chat("live-prompt", system="live-system", temperature=0.0, task="diagnose")
    assert out == "live-provider-response"
    assert calls and calls[0][0] == "live-prompt"


def test_invalid_mode_fails_loudly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "llm_mode", "bogus")
    with pytest.raises(ValueError, match="LLM_MODE"):
        llm.chat("x")


# ---------------------------------------------------------------- mock


def test_mock_llm_responses_follow_contracts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "llm_mode", "mock")

    diagnosis = parse_json(
        llm.chat("【品牌】海尔\n【症状描述】冷藏室不制冷", system=dg.DIAGNOSIS_SYSTEM)
    )
    assert diagnosis["need_more_info"] is False
    assert diagnosis["safety_level"] in {"green", "yellow", "red"}
    assert diagnosis["diagnosis"]
    assert isinstance(diagnosis["hypotheses"], list)

    grounding = parse_json(
        llm.chat("【诊断结论】x\n【证据片段】[1] e", system=dg.GROUNDING_SYSTEM, task="grounding_check")
    )
    assert grounding["grounded"] is True
    assert grounding["notes"]

    safety = parse_json(
        llm.chat(
            "诊断结论：x\n初步安全等级：yellow\n请复核",
            system=dg.SAFETY_SYSTEM,
        )
    )
    assert safety["safety_level"] == "yellow"
    assert safety["safety_check"]

    # 摘要（非 JSON）与记忆抽取（{"items": [...]}）走不同分支
    summary = llm.chat(
        "把下面这段压缩成摘要", system="你是对话摘要助手，只输出摘要正文，不要任何前后缀。", task="summarize"
    )
    assert summary and not summary.startswith("{")

    memory_text = memory.chat(
        "用户症状：不制冷\n最终诊断：传感器故障", system=memory.EXTRACT_SYSTEM, task="summarize"
    )
    assert parse_json(memory_text)["items"]
    extracted = memory.extract_memories("用户症状：不制冷\n最终诊断：传感器故障")
    assert extracted and all({"key", "value", "category"} <= set(it) for it in extracted)

    # 同一输入确定性
    again = llm.chat("【品牌】海尔\n【症状描述】冷藏室不制冷", system=dg.DIAGNOSIS_SYSTEM)
    assert again == llm.chat("【品牌】海尔\n【症状描述】冷藏室不制冷", system=dg.DIAGNOSIS_SYSTEM)


def test_mock_vision_and_trace_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    from app import observability
    from app.tools.nameplate import NAMEPLATE_SYSTEM
    from app.tools.symptom import SYMPTOM_SYSTEM

    monkeypatch.setattr(settings, "llm_mode", "mock")
    plate = parse_json(llm.chat_with_image("识别铭牌", "ZmFrZQ==", system=NAMEPLATE_SYSTEM))
    assert plate == {"brand": "海尔", "model": "BCD-470WDPG", "category": "refrigerator"}
    symptom = parse_json(llm.chat_with_image("识别现象", "ZmFrZQ==", system=SYMPTOM_SYSTEM))
    assert symptom["symptom"] and symptom["parts"] and symptom["possible_causes"]

    trace = observability.start_trace()
    try:
        llm.chat("trace-prompt", system=dg.DIAGNOSIS_SYSTEM)
    finally:
        data = observability.finish_trace()
    assert trace is not None and data is not None
    assert data["llm_calls"] == 1
    assert data["total_tokens"] > 0


def test_mock_embedding_and_rerank(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "embedding_mode", "mock")
    monkeypatch.setattr(settings, "rerank_mode", "mock")

    vecs = embedding.embed_texts(["冰箱不制冷", "冰箱不制冷", "门封老化"])
    assert len(vecs) == 3
    assert all(len(v) == 512 for v in vecs)
    assert vecs[0] == vecs[1]
    assert vecs[0] != vecs[2]
    assert math.isclose(sum(x * x for x in vecs[0]), 1.0, rel_tol=1e-6)

    docs = ["无关的说明书目录", "故障码 E1：冷藏室传感器故障"]
    ranked = rerank.rerank("冷藏室不制冷 E1", docs, top_k=1)
    assert ranked == [docs[1]]
    assert rerank.warmup() is True


# ---------------------------------------------------------------- replay


def _run_replay_core_flow() -> dict[str, Any]:
    state0 = _core_state()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(dg, "retrieve", None)
        r1 = dg.diagnose(dict(state0))
        state1 = {**state0, **r1}
        r2 = dg.grounding_check(state1)
        state2 = {**state1, **r2}
        r3 = dg.safety_review(state2)
    conversation = "\n".join(
        [f"用户症状：{state0['symptom']}", f"最终诊断：{r1['diagnosis']}"]
    )
    items = memory.extract_memories(conversation)
    return {"diagnose": r1, "grounding": r2, "safety": r3, "memory": items}


def test_replay_core_flow_is_deterministic(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "llm_mode", "replay")

    first = _run_replay_core_flow()
    second = _run_replay_core_flow()
    assert first == second
    assert first["diagnose"]["safety_level"] == "red"
    assert first["diagnose"]["need_more_info"] is False
    assert "传感器" in first["diagnose"]["diagnosis"]
    assert first["grounding"]["grounded"] is True
    assert first["safety"]["safety_level"] == "red"
    assert first["memory"] and first["memory"][0]["key"] == "品牌"


def test_replay_embedding_and_rerank(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "embedding_mode", "replay")
    monkeypatch.setattr(settings, "rerank_mode", "replay")

    vecs1 = embedding.embed_texts(["离线测试文本", "冰箱不制冷"])
    vecs2 = embedding.embed_texts(["离线测试文本", "冰箱不制冷"])
    assert vecs1 == vecs2
    assert len(vecs1) == 2 and len(vecs1[0]) == 512

    docs = [
        "故障码 E1：冷藏室传感器故障（安全等级 red）",
        "冰箱使用说明书：温度设置与门封保养",
    ]
    ranked1 = rerank.rerank("冷藏室不制冷 E1", docs, top_k=2)
    ranked2 = rerank.rerank("冷藏室不制冷 E1", docs, top_k=2)
    assert ranked1 == ranked2 == docs
    assert rerank.warmup() is True


def test_replay_missing_fixture_errors_and_never_calls_live(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(settings, "fixtures_dir", tmp_path)
    monkeypatch.setattr(settings, "llm_mode", "replay")
    monkeypatch.setattr(settings, "embedding_mode", "replay")
    monkeypatch.setattr(settings, "rerank_mode", "replay")

    called: list[str] = []

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        called.append("live")
        raise AssertionError("replay 不得回退到 live/网络")

    monkeypatch.setattr(llm, "_chat_deepseek", forbidden)
    monkeypatch.setattr(llm, "_chat_deepseek_with_image", forbidden)
    monkeypatch.setattr(embedding, "_embed_bge", forbidden)
    monkeypatch.setattr(rerank, "_get_reranker", forbidden)

    with pytest.raises(offline.FixtureNotFoundError):
        llm.chat("不存在的请求-unique", system="s")
    with pytest.raises(offline.FixtureNotFoundError):
        llm.chat_with_image("不存在的视觉请求", "ZmFrZQ==")
    with pytest.raises(offline.FixtureNotFoundError):
        embedding.embed_texts(["不存在的文本-unique"])
    with pytest.raises(offline.FixtureNotFoundError):
        rerank.rerank("不存在的查询-unique", ["文档A", "文档B"], top_k=1)

    assert called == []


def test_fixture_metadata_has_version_and_source() -> None:
    data = json.loads((FIXTURES / "llm" / "a7be68c82668b3cc30b92973.json").read_text(encoding="utf-8"))
    assert data["fixture_version"] == offline.FIXTURE_VERSION
    assert data["kind"] == "llm"
    assert data["source"]
    assert data["created_at"] == "2026-12-16"
    assert data["request"]["prompt_sha256"]
    assert parse_json(data["response"])["safety_level"] == "red"


def test_offline_smoke_is_repeatable_without_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    from eval.offline_smoke import run_smoke

    monkeypatch.setattr(settings, "llm_mode", "replay")
    monkeypatch.setattr(settings, "embedding_mode", "replay")
    monkeypatch.setattr(settings, "rerank_mode", "replay")
    # 明确清空 key，证明离线路径不需要凭据
    monkeypatch.setattr(settings, "deepseek_api_key", "")
    monkeypatch.setattr(settings, "anthropic_api_key", "")
    monkeypatch.setattr(settings, "openai_api_key", "")
    monkeypatch.setattr(settings, "dashscope_api_key", "")

    first = run_smoke()
    second = run_smoke()
    assert first == second
    assert first["status"] == "done"
    assert first["safety_level"] == "red"
    assert first["grounded"] is True
    assert first["memory_items"]
