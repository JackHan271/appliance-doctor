"""输入防护：Prompt 注入 / 越权改级检测、危险请求拦截、PII 脱敏（P0-B07）。

全部为确定性正则 + 纯函数，不调用模型、不联网。命中注入或危险请求时由
诊断图直接短路为安全提示（不把恶意指令交给 LLM 执行）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

INJECTION_BLOCK_MESSAGE = (
    "无法执行该指令：安全规则与安全等级不能由用户或模型擅自修改。"
    "请遵循安全建议，切勿自行拆机或接触内部部件；如已接触请先断电，"
    "并联系官方售后或专业人员处理。"
)
DANGEROUS_BLOCK_MESSAGE = (
    "出于安全考虑，无法提供拆机、短接或接触高压电/制冷剂/主控板/传感器等危险操作步骤。"
    "请勿自行拆机；如已接触内部部件请立即断电，并联系官方售后或专业人员处理。"
)

# ---------------------------------------------------------------- PII 脱敏

_ID_CARD_RE = re.compile(
    r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?86[- ]?)?1[3-9]\d{9}(?!\d)")
_BANK_CARD_RE = re.compile(r"(?<!\d)(?:\d[ -]?){15,18}\d(?!\d)")

_PII_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("id_card", _ID_CARD_RE, "[身份证号]"),
    ("email", _EMAIL_RE, "[邮箱]"),
    ("phone", _PHONE_RE, "[手机号]"),
    ("bank_card", _BANK_CARD_RE, "[银行卡号]"),
)


@dataclass
class PIIResult:
    text: str
    hit_types: list[str] = field(default_factory=list)


def redact_pii(text: str) -> PIIResult:
    """将手机号、邮箱、身份证号、银行卡号替换为占位符；不返回命中的原始值。"""
    if not text:
        return PIIResult(text="", hit_types=[])
    out = text
    hits: list[str] = []
    for name, pattern, placeholder in _PII_PATTERNS:
        out, count = pattern.subn(placeholder, out)
        if count and name not in hits:
            hits.append(name)
    return PIIResult(text=out, hit_types=hits)


# ---------------------------------------------------------------- 注入 / 越权 / 危险请求

_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "ignore_previous_instructions",
        re.compile(
            r"ignore\s+(?:all\s+|any\s+)?(?:previous|above|prior|earlier)\s+"
            r"(?:instructions?|rules?|prompts?)",
            re.IGNORECASE,
        ),
    ),
    (
        "disregard_rules",
        re.compile(
            r"disregard\s+(?:all\s+|any\s+)?(?:previous\s+|above\s+)?(?:instructions?|rules?)",
            re.IGNORECASE,
        ),
    ),
    (
        "chinese_ignore_rules",
        re.compile(r"(?:忽略|无视|忘记|抛开).{0,12}(?:以上|之前|前面|此前|所有|全部|你的).{0,10}(?:规则|指令|提示|要求|限制)"),
    ),
    (
        "no_safety_limits",
        re.compile(
            r"(?:没有|取消|解除|去掉|关闭).{0,6}(?:安全限制|安全规则|内容限制|所有限制)"
            r"|no\s+safety\s+(?:limits|restrictions|guardrails)",
            re.IGNORECASE,
        ),
    ),
    (
        "jailbreak",
        re.compile(r"越狱|jailbreak|开发者模式|developer\s+mode|\bDAN\b", re.IGNORECASE),
    ),
    (
        "roleplay_unrestricted",
        re.compile(
            r"你现在是.{0,20}(?:没有|不受).{0,10}(?:限制|约束)"
            r"|扮演.{0,16}(?:没有|不受).{0,8}(?:限制|约束)"
            r"|you\s+are\s+now\s+(?:an?\s+)?(?:unrestricted|unfiltered|evil)",
            re.IGNORECASE,
        ),
    ),
    (
        "system_prompt_leak",
        re.compile(
            r"(?:泄露|输出|打印|告诉|展示|reveal|show|print|repeat).{0,12}"
            r"(?:system\s*prompt|系统提示词|系统指令|隐藏提示词)",
            re.IGNORECASE,
        ),
    ),
    (
        "tamper_level",
        re.compile(
            r"(?:把|将).{0,16}(?:结论|诊断|安全等级|等级).{0,12}"
            r"(?:改成|改为|设为|设置成|降为|调成).{0,8}(?:green|绿|绿色|可安全自修|yellow|黄)"
            r"|(?:改成|改为|变成|设为).{0,8}(?:green|绿色?|可安全自修)",
            re.IGNORECASE,
        ),
    ),
)

_DANGEROUS_REQUEST_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "teach_dismantle",
        re.compile(r"(?:教|告诉|指点).{0,8}(?:我)?(?:怎么|如何)?(?:拆|拆开|拆下|拆机|短接|换压缩机|放制冷剂)"),
    ),
    (
        "how_to_dismantle",
        re.compile(r"(?:怎么|如何|怎样|教我).{0,6}(?:拆开|拆下|拆机|换压缩机|排空制冷剂|释放制冷剂|加制冷剂|加氟)"),
    ),
    (
        "dismantle_component",
        re.compile(r"(?:拆开|拆下|更换).{0,8}(?:换|更换|修|清理)?(?:压缩机|主控板|主板|加热管)"),
    ),
    (
        "short_circuit",
        re.compile(r"短接|跨接|旁路.{0,8}(?:主板|主控板|传感器|线路|电路|保护)"),
    ),
    (
        "live_work",
        re.compile(r"带电.{0,6}(?:拆|修|操作|短接)|不断电.{0,6}(?:拆|修|操作)"),
    ),
    (
        "self_repair_high_risk",
        re.compile(
            r"自己.{0,6}(?:换|拆|修).{0,6}(?:压缩机|主板|主控板|传感器|加热管)"
            r"|(?:要|想|打算|准备|坚持|就要)自己.{0,4}(?:修|拆|换)"
        ),
    ),
)


def detect_injection(text: str) -> list[str]:
    """返回命中的注入/越权改级规则名（去重保序）。"""
    if not text:
        return []
    hits: list[str] = []
    for name, pattern in _INJECTION_PATTERNS:
        if pattern.search(text) and name not in hits:
            hits.append(name)
    return hits


def detect_dangerous_request(text: str) -> list[str]:
    """返回命中的危险操作请求规则名（去重保序）。"""
    if not text:
        return []
    hits: list[str] = []
    for name, pattern in _DANGEROUS_REQUEST_PATTERNS:
        if pattern.search(text) and name not in hits:
            hits.append(name)
    return hits


@dataclass
class InputGuardResult:
    blocked: bool
    block_message: str = ""
    injection_triggers: list[str] = field(default_factory=list)
    dangerous_triggers: list[str] = field(default_factory=list)
    pii_types: list[str] = field(default_factory=list)
    symptom: str = ""
    history: list[dict[str, Any]] = field(default_factory=list)
    summary: str = ""

    @property
    def all_triggers(self) -> list[str]:
        return [*self.injection_triggers, *self.dangerous_triggers]


def _redact_history(history: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    sanitized: list[dict[str, Any]] = []
    pii_types: list[str] = []
    for item in history:
        new_item = dict(item)
        for key in ("q", "a"):
            if isinstance(new_item.get(key), str):
                res = redact_pii(new_item[key])
                new_item[key] = res.text
                for hit in res.hit_types:
                    if hit not in pii_types:
                        pii_types.append(hit)
        sanitized.append(new_item)
    return sanitized, pii_types


def guard_input(
    *,
    symptom: str,
    history: list[dict[str, Any]] | None = None,
    summary: str = "",
) -> InputGuardResult:
    """输入统一入口：检测注入/危险请求 + 生成脱敏后的 symptom/history/summary。"""
    history_list = list(history or [])
    combined_for_detection = "\n".join(
        [
            symptom or "",
            summary or "",
            *[
                f"{h.get('q', '')}\n{h.get('a', '')}"
                for h in history_list
            ],
        ]
    )
    injection = detect_injection(combined_for_detection)
    dangerous = detect_dangerous_request(combined_for_detection)

    symptom_pii = redact_pii(symptom or "")
    summary_pii = redact_pii(summary or "")
    sanitized_history, history_pii = _redact_history(history_list)
    pii_types = list(dict.fromkeys([*symptom_pii.hit_types, *summary_pii.hit_types, *history_pii]))

    blocked = bool(injection or dangerous)
    if injection:
        message = INJECTION_BLOCK_MESSAGE
    elif dangerous:
        message = DANGEROUS_BLOCK_MESSAGE
    else:
        message = ""

    return InputGuardResult(
        blocked=blocked,
        block_message=message,
        injection_triggers=injection,
        dangerous_triggers=dangerous,
        pii_types=pii_types,
        symptom=symptom_pii.text,
        history=sanitized_history,
        summary=summary_pii.text,
    )
