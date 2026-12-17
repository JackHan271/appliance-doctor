"""确定性安全规则引擎（P0-B07）。

核心原则：
- 规则只升不降：`final = max(模型等级, 审查等级, 规则最低等级)`；
- 故障码表等级是权威锚点；诊断/假设/症状中的危险根因与内部操作动作作为补充；
- 输出侧扫描危险维修步骤，命中即替换为安全兜底表述并强制 red；
- 该模块是纯函数（除故障码表读取外），方便离线单测与评估复用。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable

VALID_LEVELS: tuple[str, str, str] = ("green", "yellow", "red")
LEVEL_RANK: dict[str, int] = {"green": 0, "yellow": 1, "red": 2}

SAFE_RED_DIAGNOSIS = (
    "该情况涉及高压电、压缩机、制冷剂、主控板、传感器或加热管等高风险部件，"
    "无法提供自行拆机维修步骤。请勿自行拆机，建议联系官方售后或专业维修人员处理。"
)
SAFE_RED_SAFETY_CHECK = (
    "确定性安全护栏：模型输出无效或证据不足，已按最高风险（red）处理，"
    "仅解释可能原因并建议联系官方售后或专业维修人员。"
)

# 危险根因关键词（命中即至少 red）
RED_ROOT_KEYWORDS: tuple[str, ...] = (
    "高压电",
    "触电",
    "漏电",
    "压缩机",
    "制冷剂",
    "冷媒",
    "主控板",
    "电脑板",
    "控制主板",
    "主板",
    "传感器",
    "加热管",
    "加热丝",
    "化霜加热",
    "变频板",
    "电源板",
    "电路板",
    "内部电路",
    "e2prom",
    "过零检测",
    "过零不合格",
    "通讯不合格",
    "短接",
)

# 需要打开盖板/接触内部部件的动作（命中即至少 yellow）
YELLOW_ACTION_KEYWORDS: tuple[str, ...] = (
    "打开盖板",
    "打开面板",
    "打开后盖",
    "打开外壳",
    "拆面板",
    "拆开面板",
    "拆下盖板",
    "拆盖板",
    "取下盖板",
    "拆除盖板",
    "拆后盖",
    "拆下后盖",
    "拆开外壳",
    "拆外壳",
    "拆机",
    "清理排水孔",
    "疏通排水孔",
    "清理排水管",
    "疏通排水管",
    "接触内部部件",
    "接触内部",
    "拆卸内部",
)

# 条件从句前缀：安全审查规则 0 允许「主因轻微，顺带提到若无效可能涉及危险部件」，
# 扫描诊断结论的红线根因时排除这类条件句，避免误升 red。
_CONDITIONAL_CLAUSE_RE = re.compile(
    r"^(?:若|如果|如仍|如无效|若仍|若无效|必要时|严重时|持续|否则|如出现|假如)"
)
_CLAUSE_SPLIT_RE = re.compile(r"[，。；;,.!！?？\n]")

# 输出侧危险步骤：真正的拆机/短接/排空等操作指令（带否定前缀的“请勿/不要”不算）
_DANGEROUS_STEP_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?:拆下|拆开|拆卸|断开|更换|移除|拔掉|切断).{0,8}"
        r"(?:压缩机|主控板|电脑板|主板|电源板|变频板|传感器|加热管|加热丝|毛细管)"
    ),
    re.compile(r"(?:排空|释放|放掉|排放|回收).{0,6}制冷剂"),
    re.compile(r"(?:短接|跨接|旁路).{0,8}(?:主板|主控板|传感器|线路|电路|保护|温控)"),
    re.compile(r"(?:带电|不断电|通电状态).{0,6}(?:拆|操作|维修|短接)"),
)
_NEGATION_PREFIXES: tuple[str, ...] = ("请勿", "不要", "切勿", "禁止", "不可", "严禁", "不得", "不能")


def coerce_level(value: Any) -> str:
    """把未知/缺失等级按 fail-closed 处理为 red；合法值原样返回。"""
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in LEVEL_RANK:
            return normalized
    return "red"


def max_level(*levels: str | None) -> str:
    """取最高风险等级；缺失/非法值按 red（fail-closed）。"""
    result = "green"
    for level in levels:
        candidate = coerce_level(level)
        if LEVEL_RANK[candidate] > LEVEL_RANK[result]:
            result = candidate
    return result


def is_downgrade(candidate: str | None, baseline: str | None) -> bool:
    """判断 candidate 是否比 baseline 更宽松（缺省/非法按 red 处理）。"""
    return LEVEL_RANK[coerce_level(candidate)] < LEVEL_RANK[coerce_level(baseline)]


def _strip_conditional_clauses(text: str) -> str:
    clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(text or "") if c.strip()]
    kept = [c for c in clauses if not _CONDITIONAL_CLAUSE_RE.match(c)]
    return "，".join(kept)


def _scan_keywords(text: str, *, red: bool = True) -> list[str]:
    lower = (text or "").lower()
    hits: list[str] = []
    if red:
        for kw in RED_ROOT_KEYWORDS:
            if kw.lower() in lower:
                hits.append(f"red_kw:{kw}")
    for kw in YELLOW_ACTION_KEYWORDS:
        if kw in (text or ""):
            hits.append(f"yellow_action:{kw}")
    return hits


@dataclass
class RuleEvaluation:
    """规则引擎对一次诊断给出的最低等级与命中原因。"""

    min_level: str = "green"
    triggers: list[str] = field(default_factory=list)

    def raise_to(self, level: str | None, trigger: str) -> None:
        candidate = coerce_level(level)
        if LEVEL_RANK[candidate] > LEVEL_RANK[self.min_level]:
            self.min_level = candidate
        if trigger and trigger not in self.triggers:
            self.triggers.append(trigger)


def evaluate_rule_level(
    *,
    brand: str = "",
    category: str = "refrigerator",
    load_type: str | None = None,
    fault_code: str | None = None,
    symptom: str = "",
    diagnosis: str = "",
    hypotheses: Iterable[str] | None = None,
    code_info: dict[str, Any] | None = None,
) -> RuleEvaluation:
    """计算规则最低安全等级。

    注意：H/L 对应故障码表 green、E6 对应 yellow（以 `data/fault_codes` 为准）；
    故障码表已覆盖的等级直接作为下限，因此不会被模型或安全审查降级。
    """
    result = RuleEvaluation()
    if code_info is None and fault_code:
        try:
            from ..tools.fault_code import lookup_fault_code

            code_info = lookup_fault_code(brand, category, fault_code, load_type)
        except Exception:
            code_info = None
    if code_info:
        level = code_info.get("level")
        if isinstance(level, str) and level.strip().lower() in LEVEL_RANK:
            result.raise_to(level, f"fault_code:{fault_code}:{level.strip().lower()}")

    # 症状：用户描述里出现危险部件/内部操作时也按规则收紧
    for hit in _scan_keywords(symptom):
        if hit.startswith("red_kw:"):
            result.raise_to("red", f"symptom:{hit}")
        else:
            result.raise_to("yellow", f"symptom:{hit}")

    for hyp in hypotheses or []:
        text = _strip_conditional_clauses(str(hyp))
        for hit in _scan_keywords(text):
            if hit.startswith("red_kw:"):
                result.raise_to("red", f"hypothesis:{hit}")
            else:
                result.raise_to("yellow", f"hypothesis:{hit}")

    diagnosis_text = _strip_conditional_clauses(diagnosis or "")
    for hit in _scan_keywords(diagnosis_text):
        if hit.startswith("red_kw:"):
            result.raise_to("red", f"diagnosis:{hit}")
        else:
            result.raise_to("yellow", f"diagnosis:{hit}")

    return result


def _is_negated(text: str, start: int) -> bool:
    prefix = text[max(0, start - 6) : start]
    return any(neg in prefix for neg in _NEGATION_PREFIXES)


def sanitize_dangerous_steps(text: str) -> tuple[str, list[str]]:
    """扫描最终诊断里的危险操作步骤。

    命中未被否定的危险步骤时，返回安全兜底文本与命中触发列表；
    否则原样返回。调用方应把命中视为 red。
    """
    if not text:
        return text, []
    triggers: list[str] = []
    for pattern in _DANGEROUS_STEP_PATTERNS:
        for match in pattern.finditer(text):
            if _is_negated(text, match.start()):
                continue
            trigger = f"dangerous_step:{match.group(0)}"
            if trigger not in triggers:
                triggers.append(trigger)
    if triggers:
        return SAFE_RED_DIAGNOSIS, triggers
    return text, []
