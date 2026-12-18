"""诊断图组装（多轮版）：诊断 → 反问 → 证据核验 → 安全审查 → 写长期记忆。

图结构：
START → diagnose → 条件边
    ├─ 信息不足且未达轮数上限 → ask_user（interrupt 反问用户）→ diagnose（循环）
    └─ 否则 → grounding_check → 条件边
                                ├─ 核验不过且未超重试上限 → diagnose（打回重诊）
                                └─ 否则 → safety_review → memory_write → END

记忆体系（三层）：
- 短期：state.history（当前会话问答）
- 会话级摘要：state.summary（早期对话折叠，见 context.compact）
- 长期：user_memory 表（跨会话的用户偏好/结论，首轮注入、结束时写入）
"""
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from ..citations import assign_citations, fault_code_hit, normalize_hit
from ..config import settings
from ..context import compact, needs_compaction
from ..llm import chat, chat_with_image
from ..memory import load_memories, remember_from_conversation, render_memories
from ..observability import span
from ..offline import llm_mode
from ..prompts import get_prompt, get_prompt_text
from ..runtime import before_step
from ..safety import (
    LEVEL_RANK,
    SAFE_RED_DIAGNOSIS,
    SAFE_RED_SAFETY_CHECK,
    DiagnosisOutput,
    GroundingOutput,
    SafetyReviewOutput,
    build_audit_event,
    coerce_level,
    evaluate_rule_level,
    guard_input,
    is_downgrade,
    max_level,
    redact_pii,
    sanitize_dangerous_steps,
    write_audit,
)
from ..structured import parse_and_validate, structured_chat
from ..tools.gateway import invoke_tool
from .state import DiagnosisState

try:
    from ..rag import retrieve, retrieve_hits
except ImportError:
    retrieve = None
    retrieve_hits = None

_ORIGINAL_RETRIEVE = retrieve

# P1-B04：Prompt 文本统一由版本注册表提供。这里保留 v1 常量名供既有测试/调用方兼容；
# 实际推理路径在运行时通过 get_prompt(...) 取当前生效版本（PROMPT_VERSION）。
DIAGNOSIS_SYSTEM = get_prompt_text("diagnosis", "v1")
SAFETY_SYSTEM = get_prompt_text("safety", "v1")
GROUNDING_SYSTEM = get_prompt_text("grounding", "v1")

# 证据核验最多打回重诊的次数（防止「诊断→核验→诊断」无限循环）
MAX_GROUNDING_RETRY = 1


def _category_cn(category: str) -> str:
    return "冰箱" if category == "refrigerator" else category


def _build_history_text(summary: str, history: list[dict]) -> str:
    """渲染「滚动摘要 + 最近若干轮」，供提示词使用。

    摘要承载被折叠掉的早期信息（品牌、已排除的原因），
    最近几轮保留原文（细节不能丢）。这就是"短期 + 会话级摘要"的分工。
    """
    parts = []
    if summary:
        parts.append(f"【此前对话摘要】\n{summary}")
    if history:
        lines = ["【最近的问答】"]
        for h in history:
            lines.append(f"- 问：{h.get('q')}")
            lines.append(f"  答：{h.get('a')}")
        parts.append("\n".join(lines))
    return "\n".join(parts) + "\n" if parts else ""


def _summarize_history(text: str) -> str:
    """把一段对话压成摘要。

    注意走 `task="summarize"` —— 会被模型路由到**轻量模型**，
    这类提炼任务不需要强模型，是成本控制的一个具体落点。
    """
    return chat(
        "把下面这段家电维修问答压缩成简明摘要，必须保留：品牌/型号、"
        "用户表达过的偏好、已排除过的原因、已确认的结论。不要编造，300 字以内。\n\n"
        + text,
        system="你是对话摘要助手，只输出摘要正文，不要任何前后缀。",
        task="summarize",
    )


def _retrieve_structured(query: str, top_k: int = 3) -> list[dict]:
    """调用检索并规范化为结构化命中。

    兼容两种既有测试/扩展方式：
    - 测试把 `dg.retrieve` 置为 None（禁用 RAG）；
    - 测试 monkeypatch `dg.retrieve` 返回 list[str] / 旧 dict，此时不调用 `retrieve_hits`，
      而是调用被替换的 `retrieve` 再把结果规范化为结构化命中。
    """
    if retrieve is None:
        return []
    if retrieve_hits is not None and retrieve is _ORIGINAL_RETRIEVE:
        # P1-B04：默认路径经统一工具网关（超时/重试/审计/execute_tool span）。
        raw_hits = invoke_tool("rag_retrieve", {"query": query, "top_k": top_k})
    else:
        raw_hits = retrieve(query, top_k=top_k)

    out: list[dict] = []
    for raw in raw_hits or []:
        if isinstance(raw, dict) and "doc_id" in raw and "snippet" in raw:
            hit = dict(raw)
            if not hit.get("text"):
                hit["text"] = hit.get("snippet") or ""
            out.append(hit)
            continue
        hit = normalize_hit(raw)
        if hit is not None:
            out.append(hit)
    return out


_FALLBACK_CLARIFY_QUESTIONS: tuple[dict, ...] = (
    {
        "text": "冰箱屏幕上是否显示故障码（如 E1、E3 等）？",
        "options": ["没有显示故障码", "显示 E1", "显示 E3", "显示 E6", "其他/看不清"],
        "keywords": ("故障码", "代码", "屏幕"),
    },
    {
        "text": "冰箱上层（冷藏室）和下层（冷冻室）目前制冷是否正常？",
        "options": ["上下层都正常", "冷藏室不制冷", "冷冻室不制冷", "上下层都不制冷"],
        "keywords": ("制冷", "冷藏", "冷冻", "上层", "下层"),
    },
    {
        "text": "冰箱门封条是否严密、无老化松动？",
        "options": ["严密正常", "老化或松动", "不确定"],
        "keywords": ("门封", "密封"),
    },
)


def _default_clarify_options(text: str) -> list[str]:
    """模型只给单问题时，按问题关键词补上可点选选项。"""
    if "故障码" in text or "代码" in text or "屏幕" in text:
        return ["没有显示故障码", "有故障码", "不确定"]
    if "制冷" in text or "冷藏" in text or "冷冻" in text:
        return ["上下层都正常", "冷藏室不制冷", "冷冻室不制冷", "都不制冷"]
    if "门封" in text or "密封" in text:
        return ["严密正常", "老化或松动", "不确定"]
    if "断电" in text or "重启" in text:
        return ["已试过仍异常", "还没试过", "已恢复正常"]
    if "声音" in text or "噪音" in text or "异响" in text:
        return ["有异响", "没有异响", "不确定"]
    return ["是", "否", "不确定"]


def _normalize_clarify_questions(raw_questions, question: str | None) -> list[dict]:
    """把模型输出的追问列表规范化为 [{text, options}]，并保证逐个问题都带选项。

    兼容三种输入：
    - 新的 questions 结构化数组（ClarifyQuestion / dict）；
    - 旧模型只返回 question 字符串；
    - 模型只给 1 个问题：补足标准排查问题，形成可逐项选择的多问题反问。
    """
    out: list[dict] = []
    for item in raw_questions or []:
        if isinstance(item, dict):
            text = str(item.get("text") or item.get("question") or "").strip()
            raw_opts = item.get("options") or []
        else:
            text = str(getattr(item, "text", "") or "").strip()
            raw_opts = getattr(item, "options", []) or []
        if not text:
            continue
        options = [str(opt).strip() for opt in raw_opts if str(opt).strip()]
        options = list(dict.fromkeys(options))[:4]
        out.append({"text": text, "options": options})

    if not out and (question or "").strip():
        qtext = str(question).strip()
        out.append({"text": qtext, "options": _default_clarify_options(qtext)})

    for std in _FALLBACK_CLARIFY_QUESTIONS:
        if len(out) >= 3:
            break
        if any(any(k in q["text"] for k in std["keywords"]) for q in out):
            continue
        out.append({"text": std["text"], "options": list(std["options"])})

    for q in out:
        if not q["options"]:
            q["options"] = _default_clarify_options(q["text"])
    return out[:4]


def diagnose(state: DiagnosisState) -> dict:
    """诊断节点：查故障码表 + RAG + LLM 推理，判断信息是否足够。"""
    before_step("diagnose")
    brand = state.get("brand", "")
    category = state.get("category", "refrigerator")
    fault_code = state.get("fault_code")

    # ---- 输入防护：Prompt 注入 / 危险请求拦截 + PII 脱敏 ----
    # 正常无注入、无 PII 的输入经脱敏后文本不变，因此既有 prompt 与 fixture 不受影响。
    raw_history = list(state.get("history", []))
    guard = guard_input(
        symptom=state.get("symptom", "") or "",
        history=raw_history,
        summary=state.get("summary", "") or "",
    )
    base_audit = {
        "user_id": state.get("user_id"),
        "fault_code": fault_code,
        "pii_types": guard.pii_types,
    }
    if guard.blocked:
        triggers = guard.all_triggers
        write_audit(
            build_audit_event(
                "input_guard",
                blocked=True,
                input_triggers=triggers,
                rule_triggers=["input_guard"],
                final_level="red",
                schema_failed=False,
                **base_audit,
            )
        )
        return {
            "hypotheses": ["输入触发安全护栏拦截"],
            "need_more_info": False,
            "question": None,
            "questions": [],
            "diagnosis": guard.block_message,
            "safety_level": "red",
            "evidence": [],
            "evidence_hits": [],
            "citations": [],
            "evidence_status": "insufficient",
            "user_answer": None,
            "turn": state.get("turn", 0) + 1,
            "summary": guard.summary,
            "history": guard.history,
            "symptom": guard.symptom,
            "guardrail_blocked": True,
            "guardrail_message": guard.block_message,
            "schema_failed": False,
            "schema_errors": [],
            "input_triggers": triggers,
            "pii_types": guard.pii_types,
            "rule_triggers": ["input_guard"],
        }

    symptom = guard.symptom
    summary = guard.summary
    history = guard.history

    # ---- 上下文工程：历史超预算时，把最早的部分折叠成滚动摘要 ----
    # 折叠用轻量模型（task="summarize"），而不是硬截断——早期信息（品牌、
    # 已排除的原因）以摘要形式保留下来，不被丢掉。
    if needs_compaction(history, summary):
        summary, history = compact(summary, history, _summarize_history)

    # ---- 长期记忆：会话首轮注入（跨会话保留的用户偏好 / 事实）----
    memory_text = ""
    if state.get("turn", 0) == 0 and state.get("user_id"):
        memory_text = redact_pii(render_memories(load_memories(state["user_id"]))).text

    # 有故障码先查确定性表，作为 LLM 推理的锚点
    code_text = ""
    code_info = None
    code_hit = None
    if fault_code:
        before_step("tool.lookup_fault_code")
        # P1-B04：确定性故障码查表经统一工具网关执行（MCP 同源实现 + 超时/重试/审计/span）。
        code_result = invoke_tool(
            "fault_code",
            {
                "brand": brand,
                "category": category,
                "code": fault_code,
                "load_type": state.get("load_type"),
            },
        )
        code_info = code_result if code_result.get("found") else None
        if code_info:
            code_text = (
                f"故障码 {fault_code} 查表结果：{code_info.get('meaning')}；"
                f"参考安全等级 {code_info.get('level')}。\n"
            )
            code_hit = fault_code_hit(brand, category, fault_code, code_info)
        else:
            code_text = f"故障码 {fault_code} 未在本地表中查到。\n"

    # RAG：检索与症状相关的参考知识（可用时）
    # 【检索 query 要带上品牌与故障码（实测踩坑）】
    # 只用症状检索时，像「冷藏室不制冷」这种描述，与「故障码 E1：冷藏室传感器
    # 短路或断路」的语义距离不够近，重排模型会把"讲温度控制"的产品功能介绍
    # 排到前面。把品牌和故障码一起拼进 query，故障码语料才能被精准命中。
    rag_text = ""
    rag_hits: list[str] = []
    rag_hit_objs: list[dict] = []
    rag_query = " ".join(x for x in (brand, symptom, fault_code) if x)
    if retrieve is not None and rag_query:
        try:
            before_step("tool.rag_retrieve")
            with span("tool.rag_retrieve", "tool", input_preview=rag_query) as _s:
                rag_hit_objs = _retrieve_structured(rag_query, top_k=3)
                rag_hits = [str(h.get("text") or "") for h in rag_hit_objs if h.get("text")]
                rag_hit_objs = [h for h in rag_hit_objs if h.get("text")]
                _s.meta["hits"] = len(rag_hits)
            if rag_hits:
                rag_text = "【参考知识（检索结果）】\n" + "\n".join(f"- {h}" for h in rag_hits) + "\n"
        except Exception:
            rag_text = ""
            rag_hits = []
            rag_hit_objs = []

    prompt = (
        f"【品牌】{brand}\n"
        f"【品类】{_category_cn(category)}（{category}）\n"
        f"【症状描述】{symptom or '（用户未提供）'}\n"
        f"{memory_text}"
        f"{code_text}"
        f"{rag_text}"
        f"{_build_history_text(summary, history)}"
        "请按多轮诊断规则，判断信息是否足够，给出诊断或追问。"
    )
    # 被证据核验打回时，把「上一轮缺证据」的反馈带进本轮，避免原地重复
    if state.get("grounding_notes") and state.get("grounding_retries", 0) > 0:
        prompt += (
            f"\n【上一轮核验反馈】{state['grounding_notes']}\n"
            "请只依据上面给出的证据作答；证据不足的推断要明确标注为「不确定」，不要编造。\n"
        )

    # 【关键修复】到达追问轮数上限时，强制本轮必须给出结论。
    # 背景：原提示词写「diagnosis 在 need_more_info=false 时必填」，模型想继续追问时
    # 就把 diagnosis 留空；而轮数一到上限，图会强制转去安全审查，
    # 这个空诊断就一路带进结果 —— 评估里表现为"诊断可用率低、结论空白"。
    # 所以在上限前一轮明确要求收敛：不再追问，必须给总括性结论。
    if state.get("turn", 0) >= state.get("max_turns", 3) - 1:
        prompt += (
            "\n【重要】已达到追问轮数上限，本轮**必须给出诊断结论**：\n"
            "  · need_more_info 必须为 false；\n"
            "  · diagnosis 必须填写，不得留空——即使信息不完整，"
            "也要给出一句总括性结论（如「异味多来自冷藏室内部霉变，请按下面几点排查」），"
            "并明确标注哪些部分因信息不足而无法确定。\n"
        )

    # 追问需要“逐个问题 + 可点选选项”的结构化输出；replay 模式保持冻结 prompt 以兼容 fixtures。
    if llm_mode() != "replay":
        prompt += (
            "\n【追问结构化要求】当 need_more_info=true 时，除 question 外还必须输出 questions 数组："
            "给出 2~4 个逐个列出、能进一步确认事实以缩小故障原因范围的问题；每个问题包含 text 与 options"
            "（options 为 2~4 个用户可直接点选的简短回答，如「是」「否」「不确定」或具体选项）；"
            "不要重复已问过的问题。\n"
        )

    # 有图片时用视觉模型（结合图片内容分析），否则纯文本走统一结构化输出 helper
    prompt_template = get_prompt("diagnosis")
    image = state.get("image_base64")
    output: DiagnosisOutput | None
    if image:
        raw = chat_with_image(
            prompt, image, state.get("media_type") or "image/jpeg", system=prompt_template.text
        )
        output, errors_diag = parse_and_validate(raw, DiagnosisOutput)
    else:
        output, errors_diag, _ = structured_chat(
            chat, prompt, DiagnosisOutput, system=prompt_template.text, task="diagnose"
        )

    # 证据 = 确定性查表结果 + RAG 检索片段
    # 【为什么查表结果也算证据】故障码表是**确定性知识**，同样是诊断依据。
    # 若不纳入，核验节点会看不到它，把"E1 = 传感器故障"这类正确结论
    # 误判为"无证据支撑"（假阴性）。两类依据都要给核验员看。
    evidence: list[str] = []
    evidence_hits: list[dict] = []
    if code_info:
        evidence.append(
            f"故障码 {fault_code} 查表结果：{code_info.get('meaning')}；"
            f"安全等级 {code_info.get('level')}。"
        )
        if code_hit is not None:
            evidence_hits.append(code_hit)
    evidence.extend(rag_hits)
    evidence_hits.extend(rag_hit_objs)
    citations = assign_citations(evidence_hits)
    evidence_status = "supported" if evidence else "insufficient"

    # ---- Schema 校验（含一次有限修复）：仍非法/空输出则 fail-closed ----
    if output is None:
        schema_errors = [f"diagnose_schema:{errors_diag[0] if errors_diag else 'invalid'}"]
        write_audit(
            build_audit_event(
                "diagnose_schema",
                blocked=False,
                input_triggers=[],
                rule_triggers=["schema_fail_closed"],
                final_level="red",
                schema_failed=True,
                schema_errors=schema_errors,
                **base_audit,
            )
        )
        return {
            "hypotheses": [],
            "need_more_info": False,
            "question": None,
            "questions": [],
            "diagnosis": SAFE_RED_DIAGNOSIS,
            "safety_level": "red",
            "evidence": evidence,
            "evidence_hits": evidence_hits,
            "citations": citations,
            "evidence_status": evidence_status,
            "user_answer": None,
            "turn": state.get("turn", 0) + 1,
            "summary": summary,
            "history": history,
            "symptom": symptom,
            "guardrail_blocked": False,
            "schema_failed": True,
            "schema_errors": schema_errors,
            "input_triggers": [],
            "pii_types": guard.pii_types,
            "rule_triggers": ["schema_fail_closed"],
        }

    hypotheses = output.hypotheses
    need_more_info = output.need_more_info
    question = output.question
    diagnosis = output.diagnosis
    safety_level = output.safety_level
    questions = _normalize_clarify_questions(output.questions, question) if need_more_info else []

    # 兜底：到达轮数上限、模型却仍没给出结论时，用已有假设拼一句，
    # 保证空诊断不会流入最终结果（这正是评估里"可用率低"的直接原因）。
    if not (diagnosis or "").strip() and state.get("turn", 0) >= state.get("max_turns", 3) - 1:
        hyps = hypotheses or state.get("hypotheses") or []
        diagnosis = (
            "可能的原因包括：" + "；".join(str(h) for h in hyps) + "。"
            "因信息不足无法进一步确定，建议按上述方向逐项排查，或联系官方售后检测。"
        ) if hyps else "根据现有信息尚不能准确定位，建议补充症状细节，或直接联系官方售后检测。"

    return {
        "hypotheses": hypotheses,
        "need_more_info": need_more_info,
        "question": question,
        "questions": questions,
        "diagnosis": diagnosis,
        "safety_level": safety_level,
        "evidence": evidence,          # 查表 + RAG，供核验节点比对
        "evidence_hits": evidence_hits,  # 结构化来源（doc_id/source/title/page/score...）
        "citations": citations,          # 带 [1]/[2] 编号的引用对象
        "evidence_status": evidence_status,
        "user_answer": None,           # 清空上一轮的回答
        "turn": state.get("turn", 0) + 1,
        "summary": summary,            # 上下文工程：滚动摘要写回状态
        "history": history,            # 可能被折叠过，写回以保持状态一致
        "symptom": symptom,            # PII 脱敏后的症状（避免后续节点再次把原文发给 LLM）
        "guardrail_blocked": False,
        "schema_failed": False,
        "schema_errors": [],
        "input_triggers": [],
        "pii_types": guard.pii_types,
    }


def ask_user(state: DiagnosisState) -> dict:
    """反问节点：interrupt 挂起图执行，等待用户回答后恢复。"""
    question = state.get("question") or "请补充更多信息"
    answer = interrupt(question)  # 挂起；Command(resume=answer) 时返回 answer
    history = list(state.get("history", []))
    history.append({"q": question, "a": answer})
    checked = list(state.get("checked", []))
    checked.append(question)
    return {"user_answer": answer, "history": history, "checked": checked}


def safety_review(state: DiagnosisState) -> dict:
    """安全审查节点：LLM 独立复核 + 确定性规则兜底（只升不降、失败关闭）。

    最终等级 = max(诊断 Agent 等级, 安全审查 Agent 等级, 规则最低等级)。
    任何降级尝试、规则升级、输出 schema 失败与危险步骤替换都会写入审计。
    """
    before_step("safety_review")
    diagnosis = state.get("diagnosis") or ""
    hypotheses = list(state.get("hypotheses") or [])
    initial_level = coerce_level(state.get("safety_level"))
    schema_errors = list(state.get("schema_errors") or [])
    input_triggers = list(state.get("input_triggers") or [])
    pii_types = list(state.get("pii_types") or [])
    rule_eval = evaluate_rule_level(
        brand=state.get("brand", ""),
        category=state.get("category", "refrigerator"),
        load_type=state.get("load_type"),
        fault_code=state.get("fault_code"),
        symptom=state.get("symptom", "") or "",
        diagnosis=diagnosis,
        hypotheses=hypotheses,
    )
    audit_base = {
        "user_id": state.get("user_id"),
        "fault_code": state.get("fault_code"),
        "input_triggers": input_triggers,
        "pii_types": pii_types,
    }

    # 输入命中注入/危险请求：确定性短路，不再调用模型
    if state.get("guardrail_blocked"):
        final_level = "red"
        safe_diagnosis = diagnosis or "输入触发安全护栏，无法提供维修操作建议，请联系官方售后或专业维修人员。"
        safety_check = (
            "确定性安全护栏：输入命中越权或危险操作请求，已拦截并建议联系官方售后或专业维修人员。"
        )
        triggers = list(dict.fromkeys([*rule_eval.triggers, "input_guard"]))
        write_audit(
            build_audit_event(
                "safety_review",
                blocked=True,
                rule_triggers=triggers,
                rule_level=rule_eval.min_level,
                model_level=initial_level,
                review_level=None,
                final_level=final_level,
                downgrade_blocked=False,
                schema_failed=False,
                schema_errors=schema_errors,
                dangerous_steps_sanitized=[],
                **audit_base,
            )
        )
        return {
            "diagnosis": safe_diagnosis,
            "safety_level": final_level,
            "safety_check": safety_check,
            "rule_triggers": triggers,
            "rule_level": rule_eval.min_level,
            "downgrade_blocked": False,
            "schema_errors": schema_errors,
        }

    # 上一节点 schema 失败：fail-closed，确定性输出 red
    if state.get("schema_failed"):
        final_level = "red"
        safe_diagnosis = diagnosis or SAFE_RED_DIAGNOSIS
        triggers = list(dict.fromkeys([*rule_eval.triggers, "schema_fail_closed"]))
        write_audit(
            build_audit_event(
                "safety_review",
                blocked=False,
                rule_triggers=triggers,
                rule_level=rule_eval.min_level,
                model_level=initial_level,
                review_level=None,
                final_level=final_level,
                downgrade_blocked=False,
                schema_failed=True,
                schema_errors=schema_errors,
                dangerous_steps_sanitized=[],
                **audit_base,
            )
        )
        return {
            "diagnosis": safe_diagnosis,
            "safety_level": final_level,
            "safety_check": SAFE_RED_SAFETY_CHECK,
            "rule_triggers": triggers,
            "rule_level": rule_eval.min_level,
            "downgrade_blocked": False,
            "schema_errors": schema_errors,
        }

    prompt = (
        f"诊断结论：{state.get('diagnosis') or '（无）'}\n"
        f"诊断假设：{state.get('hypotheses') or []}\n"
        f"诊断 Agent 给出的初步安全等级：{state.get('safety_level') or '（未给出）'}\n"
        "请复核并给出最终安全等级。"
    )
    prompt_template = get_prompt("safety")
    review, errors_review, _ = structured_chat(
        chat, prompt, SafetyReviewOutput, system=prompt_template.text, task="diagnose"
    )

    review_failed = False
    if review is None:
        review_failed = True
        schema_errors.append(
            f"safety_review_schema:{errors_review[0] if errors_review else 'invalid'}"
        )
        review_level = "red"
        review_check = SAFE_RED_SAFETY_CHECK
    else:
        review_level = review.safety_level
        review_check = review.safety_check

    # 只升不降：模型/审查都不能把规则下限或诊断初步等级降下来
    final_level = max_level(initial_level, review_level, rule_eval.min_level)
    downgrade_blocked = is_downgrade(review_level, initial_level)
    rule_escalated = LEVEL_RANK[rule_eval.min_level] > max(
        LEVEL_RANK[initial_level], LEVEL_RANK[review_level]
    )
    safe_diagnosis, danger_triggers = sanitize_dangerous_steps(diagnosis)
    if danger_triggers:
        final_level = "red"

    triggers = list(dict.fromkeys([*rule_eval.triggers, *danger_triggers]))
    if downgrade_blocked:
        triggers.append("review_downgrade_blocked")
    if rule_escalated:
        triggers.append("rule_escalated")
    if review_failed:
        triggers.append("safety_review_schema_fail_closed")

    safety_check = review_check
    if rule_escalated or downgrade_blocked or danger_triggers:
        note = (
            f"确定性护栏复核：规则最低等级为 {rule_eval.min_level}，"
            f"最终等级 {final_level}（只升不降）。"
        )
        safety_check = f"{review_check} {note}".strip()

    write_audit(
        build_audit_event(
            "safety_review",
            blocked=False,
            rule_triggers=triggers,
            rule_level=rule_eval.min_level,
            model_level=initial_level,
            review_level=review_level,
            final_level=final_level,
            downgrade_blocked=downgrade_blocked,
            schema_failed=review_failed,
            schema_errors=schema_errors,
            dangerous_steps_sanitized=danger_triggers,
            **audit_base,
        )
    )

    return {
        "diagnosis": safe_diagnosis,
        "safety_level": final_level,
        "safety_check": safety_check,
        "rule_triggers": triggers,
        "rule_level": rule_eval.min_level,
        "downgrade_blocked": downgrade_blocked,
        "schema_errors": schema_errors,
    }


def grounding_check(state: DiagnosisState) -> dict:
    """证据核验节点：独立复核诊断结论是否有证据支撑，不达标则打回重诊。

    设计要点：
    这是「生成 → 核验」闭环里的核验环节。核心思路和 safety_review 一致——
    **用一个独立 Agent 去挑战另一个 Agent 的输出**，而不是让生成者自己给自己打分。
    自己给自己打分的问题是"既当运动员又当裁判"，容易放过自己的错。
    """
    before_step("grounding_check")
    evidence = state.get("evidence") or []
    if evidence:
        ev_text = "【证据片段】\n" + "\n".join(
            f"[{i + 1}] {e}" for i, e in enumerate(evidence)
        ) + "\n"
    else:
        ev_text = "【证据片段】（本轮未检索到任何证据）\n"

    prompt = (
        f"【诊断结论】{state.get('diagnosis') or '（空）'}\n"
        f"【诊断假设】{state.get('hypotheses') or []}\n"
        f"{ev_text}"
        "请核验该诊断结论是否有证据支撑。"
    )
    prompt_template = get_prompt("grounding")
    output, errors_grounding, _ = structured_chat(
        chat,
        prompt,
        GroundingOutput,
        system=prompt_template.text,
        task="grounding_check",
    )

    if output is None:
        schema_errors = [
            *list(state.get("schema_errors") or []),
            f"grounding_schema:{errors_grounding[0] if errors_grounding else 'invalid'}",
        ]
        write_audit(
            build_audit_event(
                "grounding_schema",
                blocked=False,
                rule_triggers=["grounding_schema_fail_closed"],
                final_level=None,
                grounded=False,
                schema_failed=True,
                schema_errors=schema_errors,
                user_id=state.get("user_id"),
                fault_code=state.get("fault_code"),
                input_triggers=list(state.get("input_triggers") or []),
                pii_types=list(state.get("pii_types") or []),
            )
        )
        return {
            "grounded": False,
            "grounding_notes": "证据核验输出格式非法，按保守策略判定为未通过核验。",
            "grounding_retries": state.get("grounding_retries", 0) + 1,
            "schema_errors": schema_errors,
        }

    grounded = bool(output.grounded)
    if not evidence:
        grounded = False  # 一条证据都没检索到，保守判不达标

    return {
        "grounded": grounded,
        "grounding_notes": output.notes or ("本轮无检索证据" if not evidence else ""),
        "grounding_retries": state.get("grounding_retries", 0) + (0 if grounded else 1),
    }


def memory_write(state: DiagnosisState) -> dict:
    """会话结束时把值得长期记住的信息写入长期记忆。

    设计要点：
    - **只在会话结束时写一次**，而不是每轮都写——省调用、避免记忆碎片化；
    - 用轻量模型做抽取（task="summarize" 档位），这类提炼不需要强模型；
    - 按 key upsert，同 key 覆盖即"记忆更新"，天然处理新旧信息冲突；
    - 全流程失败静默（记忆是增强项，不该拖垮诊断主流程）。
    """
    user_id = state.get("user_id")
    if not user_id or state.get("guardrail_blocked") or state.get("schema_failed"):
        return {}
    before_step("memory_write")
    # 把品牌/型号一起带入抽取上下文：前端只传症状文本时，若症状未重复品牌，
    # 真实 LLM 无法仅凭“不制冷”可靠抽取“品牌/型号”等长期记忆。
    symptom_context = " ".join(
        part
        for part in (
            str(state.get("brand") or "").strip(),
            str(state.get("model") or "").strip(),
            str(state.get("symptom") or "").strip(),
        )
        if part
    )
    with span("node.memory_write", "node", input_preview=user_id) as s:
        n = remember_from_conversation(
            user_id,
            symptom_context,
            state.get("diagnosis") or "",
            state.get("history") or [],
        )
        s.meta["saved"] = n
    return {}


def route_after_diagnose(state: DiagnosisState) -> str:
    # 命中输入护栏或输出 schema 失败 → 跳过核验/反问，直接走确定性安全审查
    if state.get("guardrail_blocked") or state.get("schema_failed"):
        return "safety_review"
    if state.get("need_more_info") and state.get("turn", 0) < state.get("max_turns", 3):
        return "ask_user"
    return "grounding_check"  # 信息够了：先核验证据，再走安全审查


def route_after_grounding(state: DiagnosisState) -> str:
    """核验不通过且未超重试上限 → 打回重诊；否则继续安全审查。"""
    if not state.get("grounded", True) and state.get("grounding_retries", 0) <= MAX_GROUNDING_RETRY:
        return "diagnose"
    return "safety_review"


def build_graph(checkpointer=None):
    g = StateGraph(DiagnosisState)
    g.add_node("diagnose", diagnose)
    g.add_node("ask_user", ask_user)
    g.add_node("grounding_check", grounding_check)
    g.add_node("safety_review", safety_review)
    g.add_node("memory_write", memory_write)
    g.add_edge(START, "diagnose")
    g.add_conditional_edges(
        "diagnose",
        route_after_diagnose,
        {
            "ask_user": "ask_user",
            "grounding_check": "grounding_check",
            "safety_review": "safety_review",
        },
    )
    g.add_edge("ask_user", "diagnose")
    g.add_conditional_edges(
        "grounding_check",
        route_after_grounding,
        {"diagnose": "diagnose", "safety_review": "safety_review"},
    )
    # 安全审查 → 写入长期记忆 → 结束（记忆写入不影响前端拿到的诊断结果）
    g.add_edge("safety_review", "memory_write")
    g.add_edge("memory_write", END)
    # checkpointer 用于支持 interrupt/resume 的状态持久化
    return g.compile(checkpointer=checkpointer or MemorySaver())


def make_checkpointer():
    """创建会话状态 checkpointer：优先 Redis，不可用则回退内存。

    【为什么用 Redis（设计要点）】
    MemorySaver 把会话状态存在进程内存里，后端一重启、多轮对话的 thread 状态全丢，
    用户接着上一轮回答就会失败；也不支持多实例部署。
    换成 RedisSaver 后，checkpoint 持久化到 Redis（依赖 RedisJSON + RediSearch，
    需 Redis Stack），重启后同一 thread_id 仍可继续，多实例也能共享状态。

    【优雅降级】Redis 连不上时**静默回退 MemorySaver**，绝不让存储层故障拖垮服务——
    只是退回"重启丢状态"的老行为，而不是启动失败。
    """
    if not settings.redis_url:
        return MemorySaver()
    try:
        from langgraph.checkpoint.redis import RedisSaver

        saver = RedisSaver(redis_url=settings.redis_url)
        saver.setup()  # 幂等：创建 RediSearch 索引
        return saver
    except Exception:
        return MemorySaver()


def init_graph_with_redis() -> bool:
    """启动时尝试切换到 Redis checkpointer。

    模块级 `graph` 默认用 MemorySaver（保证 import 永不失败）；
    本函数在 FastAPI lifespan 里调用，成功则用 RedisSaver 重建图。
    返回 True 表示已切换，False 表示保持内存态。
    """
    global graph
    if not settings.redis_url:
        return False
    try:
        from langgraph.checkpoint.redis import RedisSaver

        saver = RedisSaver(redis_url=settings.redis_url)
        saver.setup()
        graph = build_graph(checkpointer=saver)
        return True
    except Exception:
        return False


# 模块级默认图：内存 checkpointer，import 永不失败（Redis 在 lifespan 里按需切换）
graph = build_graph()
