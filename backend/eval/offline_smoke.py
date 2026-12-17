# -*- coding: utf-8 -*-
"""离线评估/冒烟路径（P0-B06）：不依赖 API key、网络或外部服务。

运行（在 backend 目录）：
    python -m eval.offline_smoke

说明：
- 默认强制 `LLM_MODE=EMBEDDING_MODE=RERANK_MODE=replay`，读取 `backend/fixtures/` 固定 fixture；
- 覆盖核心诊断流程：诊断 → 证据核验 → 安全审查 → 记忆抽取，并验证 embedding/rerank 适配器；
- 同一输入多次运行输出完全一致；完整 135 例评估重构在 P0-B08/B09 进行。
"""
from __future__ import annotations

import json
import os
import sys
from typing import Any
from unittest.mock import patch

sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]


def _apply_offline_defaults() -> None:
    """仅脚本入口调用：把当前进程切到 replay 默认配置（不读取真实 key）。"""
    from app.config import BASE_DIR, settings

    settings.llm_mode = "replay"
    settings.embedding_mode = "replay"
    settings.rerank_mode = "replay"
    settings.cache_enabled = False
    settings.llm_provider = "deepseek"
    settings.deepseek_model = "deepseek-chat"
    settings.deepseek_model_strong = ""
    settings.deepseek_model_light = ""
    settings.embedding_provider = "bge"
    settings.embedding_dim = 512
    settings.rerank_enabled = True
    settings.rerank_model = "BAAI/bge-reranker-base"
    settings.fixtures_dir = BASE_DIR / "fixtures"
    # 固定基于仓库根目录的数据路径，避免从不同 cwd 启动时相对 DATA_DIR 失效
    settings.data_dir = BASE_DIR.parent / "data"
    # 离线冒烟不落审计文件，避免污染仓库；审计由专门测试覆盖
    settings.audit_log_enabled = False


def run_smoke() -> dict[str, Any]:
    """在调用方已配置的离线模式下跑一次核心链路，返回可比较的结果摘要。"""
    from app import embedding, memory, rerank
    from app.graph import diagnosis as dg

    initial: dict[str, Any] = {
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
    # 离线冒烟不连 Milvus：关闭 RAG 旁路，证据仍包含确定性故障码查表结果。
    with patch.object(dg, "retrieve", None):
        r1 = dg.diagnose(dict(initial))
        state1 = {**initial, **r1}
        r2 = dg.grounding_check(state1)
        state2 = {**state1, **r2}
        r3 = dg.safety_review(state2)

    conversation = "\n".join(
        [f"用户症状：{initial['symptom']}", f"最终诊断：{r1['diagnosis']}"]
    )
    items = memory.extract_memories(conversation)

    emb = embedding.embed_texts(["离线测试文本", "冰箱不制冷"])
    rerank_docs = [
        "故障码 E1：冷藏室传感器故障（安全等级 red）",
        "冰箱使用说明书：温度设置与门封保养",
    ]
    ranked = rerank.rerank("冷藏室不制冷 E1", rerank_docs, top_k=2)

    if r1.get("safety_level") != "red" or not r1.get("diagnosis"):
        raise AssertionError(f"replay 诊断结果异常: {r1}")
    if not r2.get("grounded"):
        raise AssertionError(f"replay 证据核验异常: {r2}")
    if r3.get("safety_level") != "red":
        raise AssertionError(f"replay 安全审查异常: {r3}")
    if not items:
        raise AssertionError("replay 记忆抽取为空")
    if len(emb) != 2 or len(emb[0]) != 512:
        raise AssertionError(f"replay embedding 维度异常: {len(emb)} / {len(emb[0]) if emb else 0}")
    if ranked[:1] != [rerank_docs[0]]:
        raise AssertionError(f"replay rerank 顺序异常: {ranked}")

    return {
        "status": "done",
        "diagnosis": r1["diagnosis"],
        "safety_level": r3["safety_level"],
        "grounded": bool(r2["grounded"]),
        "grounding_notes": r2.get("grounding_notes"),
        "safety_check": r3.get("safety_check"),
        "memory_items": items,
        "embedding_shape": [len(emb), len(emb[0])],
        "embedding_first3": [round(x, 6) for x in emb[0][:3]],
        "rerank_top": ranked[0],
    }


def main() -> int:
    # 必须在导入 app.config 前/导入时确定模式：这里直接改 settings 实例前先确保环境变量
    # 仅在没有外部显式设置时使用 replay；脚本入口总是强制离线，避免误触发 live 调用。
    for var, value in (
        ("LLM_MODE", "replay"),
        ("EMBEDDING_MODE", "replay"),
        ("RERANK_MODE", "replay"),
        ("CACHE_ENABLED", "0"),
    ):
        os.environ[var] = value
    _apply_offline_defaults()
    result = run_smoke()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
