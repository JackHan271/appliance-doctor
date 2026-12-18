# -*- coding: utf-8 -*-
"""离线运行模式（live / mock / replay）与固定 fixture 管理。

设计目标（P0-B06）：
- live：默认模式，完全保持现有真实模型调用行为；
- mock：零网络、零 API key 的确定性假响应，供单测/离线演示使用；
- replay：按请求的稳定哈希读取 `backend/fixtures/` 下的固定响应，重复运行结果一致；
  找不到 fixture 时明确报错，绝不静默回退到 live/联网。

fixture 约定：
- 路径：`<fixtures_dir>/<kind>/<key>.json`，kind 为 `llm` / `embeddings` / `rerank`；
- key：请求内容的规范化 JSON 的 sha256 前 24 位（见各 *_fixture_key 函数）；
- 元数据：`fixture_version`、`kind`、`created_at`、`source`、`request`、`response`、
  `prompt_tokens` / `completion_tokens`（仅 llm）。版本与来源必须保留，便于审计与重录。
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any, Mapping

from .config import settings

VALID_MODES = ("live", "mock", "replay")
FIXTURE_VERSION = 1


class FixtureNotFoundError(RuntimeError):
    """replay 模式找不到对应 fixture 时抛出，禁止静默联网。"""


def normalize_mode(raw: str | None, *, setting_name: str) -> str:
    mode = (raw or "live").strip().lower()
    if mode not in VALID_MODES:
        raise ValueError(f"{setting_name}={raw!r} 无效；可选值：{', '.join(VALID_MODES)}")
    return mode


def llm_mode() -> str:
    return normalize_mode(settings.llm_mode, setting_name="LLM_MODE")


def embedding_mode() -> str:
    return normalize_mode(settings.embedding_mode, setting_name="EMBEDDING_MODE")


def rerank_mode() -> str:
    return normalize_mode(settings.rerank_mode, setting_name="RERANK_MODE")


# ---------------------------------------------------------------- fixture keys


def fixture_key(kind: str, payload: Mapping[str, Any]) -> str:
    raw = json.dumps(
        {"kind": kind, **payload},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def llm_fixture_key(
    *, model: str, system: str | None, prompt: str, temperature: float
) -> str:
    return fixture_key(
        "llm",
        {
            "type": "chat",
            "model": model,
            "system": system or "",
            "prompt": prompt,
            "temperature": round(float(temperature), 3),
        },
    )


def vision_fixture_key(
    *,
    model: str,
    system: str | None,
    prompt: str,
    media_type: str,
    image_base64: str,
) -> str:
    return fixture_key(
        "llm",
        {
            "type": "image",
            "model": model,
            "system": system or "",
            "prompt": prompt,
            "media_type": media_type,
            "image_sha256": hashlib.sha256(image_base64.encode("utf-8")).hexdigest(),
        },
    )


def embedding_fixture_key(texts: list[str]) -> str:
    return fixture_key(
        "embeddings",
        {
            "type": "embedding",
            "provider": settings.embedding_provider,
            "texts": list(texts),
        },
    )


def rerank_fixture_key(query: str, docs: list[str]) -> str:
    return fixture_key(
        "rerank",
        {
            "type": "rerank",
            "model": settings.rerank_model,
            "query": query,
            "docs": list(docs),
        },
    )


# ---------------------------------------------------------------- fixture IO


def fixtures_root() -> Path:
    return Path(settings.fixtures_dir)


def fixture_path(kind: str, key: str) -> Path:
    return fixtures_root() / kind / f"{key}.json"


def load_fixture(kind: str, key: str) -> dict[str, Any]:
    path = fixture_path(kind, key)
    if not path.exists():
        raise FixtureNotFoundError(
            f"离线 fixture 不存在：{path}（key={key}）。"
            "请补充 fixture 后重试，或改用 mock 模式；replay 不会回退到 live/联网。"
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"离线 fixture 无法解析：{path}（{exc}）") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"离线 fixture 格式错误（顶层应为对象）：{path}")
    if data.get("fixture_version") != FIXTURE_VERSION:
        raise RuntimeError(
            f"离线 fixture 版本不匹配：{path} "
            f"期望 {FIXTURE_VERSION}，实际 {data.get('fixture_version')!r}"
        )
    if data.get("kind") != kind:
        raise RuntimeError(
            f"离线 fixture kind 不匹配：{path} 期望 {kind}，实际 {data.get('kind')!r}"
        )
    if "response" not in data:
        raise RuntimeError(f"离线 fixture 缺少 response 字段：{path}")
    return data


def write_fixture(kind: str, key: str, data: Mapping[str, Any]) -> Path:
    """写入（或更新）fixture；供离线 fixture 制作/测试使用。"""
    path = fixture_path(kind, key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return path


# ---------------------------------------------------------------- mock 实现


def estimate_usage(prompt: str, response: str) -> tuple[int, int]:
    """离线场景的粗略 token 估算（仅用于 trace/费用不出现 0 异常的占位）。"""
    return max(1, len(prompt) // 4), max(1, len(response) // 4)


def _mock_diagnosis_response(prompt: str = "") -> str:
    """按 prompt 中的症状给出确定性诊断（默认保持原 E1/red 口径，兼容既有测试/fixture）。"""
    symptom_match = re.search(r"【症状描述】([^\n]*)", prompt or "")
    symptom = symptom_match.group(1) if symptom_match else ""
    has_history = "【最近的问答】" in (prompt or "")

    # 多轮反问：首轮信息不足，收到补充回答后收敛（SSE/离线演示用）
    if "有点不对劲" in symptom or "说不上来" in symptom:
        if not has_history:
            return json.dumps(
                {
                    "hypotheses": ["信息不足，需要进一步确认"],
                    "need_more_info": True,
                    "question": "屏幕上有显示故障码吗？",
                    "questions": [
                        {
                            "text": "屏幕上有显示故障码吗？",
                            "options": ["没有显示故障码", "显示 E1", "显示 E3", "显示 E6", "其他/看不清"],
                        },
                        {
                            "text": "冰箱上层（冷藏室）和下层（冷冻室）目前制冷是否正常？",
                            "options": ["上下层都正常", "冷藏室不制冷", "冷冻室不制冷", "上下层都不制冷"],
                        },
                        {
                            "text": "冰箱门封条是否严密、无老化松动？",
                            "options": ["严密正常", "老化或松动", "不确定"],
                        },
                    ],
                    "diagnosis": "",
                    "safety_level": "green",
                },
                ensure_ascii=False,
            )
        return json.dumps(
            {
                "hypotheses": ["信息不足，暂未发现紧急故障"],
                "need_more_info": False,
                "question": "",
                "diagnosis": "根据补充信息暂未发现紧急故障，建议检查门封条和温度设置，必要时联系官方售后。",
                "safety_level": "green",
            },
            ensure_ascii=False,
        )

    # 红档：E1 / 传感器 / 压缩机 / 制冷剂等危险根因优先
    if any(k in symptom or k in (prompt or "") for k in ("E1", "传感器", "压缩机", "制冷剂", "主控板", "加热管")):
        return json.dumps(
            {
                "hypotheses": ["冷藏室温度传感器故障", "传感器线路接触不良"],
                "need_more_info": False,
                "question": "",
                "diagnosis": "冷藏室温度传感器异常，可能涉及传感器或电路，建议联系官方售后检修。",
                "safety_level": "red",
            },
            ensure_ascii=False,
        )

    # 黄档：E6 超温报警 / 需打开盖板或接触内部部件的操作
    if any(k in symptom or k in (prompt or "") for k in ("E6", "超温", "排水孔", "排水管")):
        return json.dumps(
            {
                "hypotheses": ["门封条密封不严或温度设置异常"],
                "need_more_info": False,
                "question": "",
                "diagnosis": "E6 超温报警可先检查门封条和温度设置，并断电重启观察；如仍未恢复请联系官方售后。",
                "safety_level": "yellow",
            },
            ensure_ascii=False,
        )

    # 绿档：完全不打开盖板的表面操作
    if any(k in symptom for k in ("门封条", "异味", "结霜", "温度设置")):
        return json.dumps(
            {
                "hypotheses": ["门封条轻微不严或脏污"],
                "need_more_info": False,
                "question": "",
                "diagnosis": "门封条轻微不严，可擦拭门封条并检查是否关严，属于表面可自修。",
                "safety_level": "green",
            },
            ensure_ascii=False,
        )

    # 默认保持原 red 口径
    return json.dumps(
        {
            "hypotheses": ["冷藏室温度传感器故障", "传感器线路接触不良"],
            "need_more_info": False,
            "question": "",
            "diagnosis": "冷藏室温度传感器异常，可能涉及传感器或电路，建议联系官方售后检修。",
            "safety_level": "red",
        },
        ensure_ascii=False,
    )


def _mock_safety_response(prompt: str) -> str:
    match = re.search(r"初步安全等级：(green|yellow|red)", prompt)
    level = match.group(1) if match else "red"
    return json.dumps(
        {
            "safety_level": level,
            "safety_check": "离线安全审查：维持初步安全等级，危险部件只解释原因并建议联系售后。",
        },
        ensure_ascii=False,
    )


def mock_llm_text(*, prompt: str, system: str | None = None, task: str = "diagnose") -> str:
    """按 system/task 返回符合现有解析约定的确定性响应。"""
    sys = system or ""
    if task == "query_expand" or "检索查询扩展" in sys:
        original = ""
        count = 3
        for line in prompt.splitlines():
            if line.startswith("【原始问题】"):
                original = line[len("【原始问题】") :].strip()
            elif line.startswith("【需要变体数】"):
                try:
                    count = int(line[len("【需要变体数】") :].strip())
                except ValueError:
                    count = 3
        original = original or "冰箱故障"
        candidates = [
            f"{original} 可能原因",
            f"{original} 排查方法",
            f"{original} 解决步骤",
            f"{original} 注意事项",
        ]
        return json.dumps({"queries": candidates[: max(1, min(4, count))]}, ensure_ascii=False)
    if "评估裁判" in sys or task == "judge":
        return json.dumps(
            {
                "faithfulness_score": 0.9,
                "answer_relevance": 0.9,
                "citation_accuracy": None,
                "supported_claims": ["离线 mock：诊断结论与证据片段方向一致"],
                "unsupported_claims": [],
                "rationale": "离线 mock 评审结果（非真实模型评分）",
            },
            ensure_ascii=False,
        )
    if "证据核验员" in sys or task == "grounding_check":
        return json.dumps(
            {"grounded": True, "notes": "离线核验：检索证据可支撑主要诊断结论。"},
            ensure_ascii=False,
        )
    if "安全审查员" in sys or task == "safety_review":
        return _mock_safety_response(prompt)
    if "对话摘要助手" in sys:
        return "离线摘要：用户描述冰箱故障，已记录品牌、关键症状与待确认信息。"
    if "值得长期记住" in sys:
        # 注意：现有 parse_json 只解析 JSON 对象，extract_memories 兼容 {"items": [...]} 包法；
        # 这里用包裹格式保证离线链路可被现有代码正确解析（schema 校验在 P0-B07 统一收紧）。
        return json.dumps(
            {
                "items": [
                    {"key": "品牌", "value": "海尔冰箱", "category": "fact"},
                    {
                        "key": "结论",
                        "value": "初步判断为冷藏室传感器故障，待联系售后检测。",
                        "category": "conclusion",
                    },
                ]
            },
            ensure_ascii=False,
        )
    if "铭牌识别助手" in sys:
        return json.dumps(
            {"brand": "海尔", "model": "BCD-470WDPG", "category": "refrigerator"},
            ensure_ascii=False,
        )
    if "故障现象识别助手" in sys:
        return json.dumps(
            {
                "symptom": "冷藏室不制冷",
                "parts": ["制冷系统"],
                "possible_causes": ["制冷剂不足或传感器故障"],
            },
            ensure_ascii=False,
        )
    return _mock_diagnosis_response(prompt)


def mock_embedding_vector(text: str, dim: int | None = None) -> list[float]:
    """确定性伪随机单位向量（默认为 BGE 的 512 维，与 vectordb.DIM 对齐）。"""
    size = int(dim or settings.embedding_dim)
    if size <= 0:
        raise ValueError("EMBEDDING_DIM 必须为正整数")
    seed = hashlib.sha256(text.encode("utf-8")).digest()
    raw = bytearray()
    counter = 0
    while len(raw) < size * 2:
        raw.extend(hashlib.sha256(seed + counter.to_bytes(4, "big")).digest())
        counter += 1
    values = [
        int.from_bytes(raw[i * 2 : i * 2 + 2], "big") / 32767.5 - 1.0
        for i in range(size)
    ]
    norm = math.sqrt(sum(v * v for v in values)) or 1.0
    return [v / norm for v in values]


def mock_rerank(query: str, docs: list[str], top_k: int) -> list[str]:
    """确定性词面重叠排序：字符重叠越多越靠前，同分保持原顺序。"""
    q_chars = {ch for ch in query if not ch.isspace()}

    def sort_key(item: tuple[int, str]) -> tuple[int, int]:
        idx, doc = item
        overlap = sum(1 for ch in q_chars if ch in doc)
        return (-overlap, idx)

    ordered = sorted(enumerate(docs), key=sort_key)
    return [doc for _, doc in ordered[:top_k]]


# ---------------------------------------------------------------- replay 实现


def replay_llm(key: str) -> tuple[str, int, int]:
    data = load_fixture("llm", key)
    response = data.get("response")
    if not isinstance(response, str):
        raise RuntimeError(f"llm fixture 的 response 必须是字符串：{fixture_path('llm', key)}")
    prompt_tokens = int(data.get("prompt_tokens") or 0)
    completion_tokens = int(data.get("completion_tokens") or 0)
    return response, prompt_tokens, completion_tokens


def replay_embeddings(key: str, expected_count: int) -> list[list[float]]:
    data = load_fixture("embeddings", key)
    vectors = data.get("response")
    if not isinstance(vectors, list) or len(vectors) != expected_count:
        raise RuntimeError(
            f"embeddings fixture 的 response 应为长度 {expected_count} 的向量数组："
            f"{fixture_path('embeddings', key)}"
        )
    out: list[list[float]] = []
    for vec in vectors:
        if not isinstance(vec, list) or not vec or not all(
            isinstance(x, (int, float)) for x in vec
        ):
            raise RuntimeError(
                f"embeddings fixture 含非法向量：{fixture_path('embeddings', key)}"
            )
        out.append([float(x) for x in vec])
    return out


def replay_rerank_order(key: str, doc_count: int) -> list[int]:
    data = load_fixture("rerank", key)
    order = data.get("response")
    if (
        not isinstance(order, list)
        or sorted(x for x in order if isinstance(x, int)) != list(range(doc_count))
        or len(order) != doc_count
    ):
        raise RuntimeError(
            f"rerank fixture 的 response 应为 0..{doc_count - 1} 的排列："
            f"{fixture_path('rerank', key)}"
        )
    return [int(x) for x in order]
