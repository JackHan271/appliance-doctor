"""查故障码工具（后续以 MCP server 形式暴露，此处为函数体）。"""
import json
import re

from ..config import settings

BRANDS = {"海尔": "haier", "美的": "midea", "西门子": "siemens"}


def _load(brand_en: str) -> dict:
    path = settings.data_dir / "fault_codes" / f"{brand_en}.json"
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def lookup_fault_code(
    brand: str,
    category: str,
    code: str,
    load_type: str | None = None,
) -> dict | None:
    """按品牌 + 品类 + 故障码查询。

    category: refrigerator（冰箱）/ air_conditioner（空调）
    load_type: 已废弃参数（早期洗衣机维度），保留仅为兼容旧调用；冰箱项目忽略。
    """
    brand_en = BRANDS.get(brand)
    if not brand_en:
        return None
    data = _load(brand_en)
    cat = data["categories"].get(category)
    if not cat:
        return None

    codes = cat.get("codes", [])

    for c in codes:
        candidates = [part.strip().upper() for part in c["code"].split("/")]
        if code.upper() in candidates:
            return {"brand": brand, "category": category, **c}
    return None


def extract_fault_code(
    brand: str,
    category: str,
    text: str,
    load_type: str | None = None,
) -> str | None:
    """从自然语言症状中提取该品牌/品类已收录的故障码。

    用途：前端/第三方客户端只传 ``symptom``（如「屏幕显示 E1」）而不单独传
    ``fault_code`` 时，由服务端确定性补全故障码，使查表证据与引用链路生效。
    规则：仅匹配故障码表中的已知代码；大小写不敏感；要求前后不是字母/数字
    （避免 E1 误命中 E10）；多个命中时取文本中出现最早者，同位置取较长者。
    ``load_type`` 保留仅为兼容旧调用。
    """
    if not text:
        return None
    brand_en = BRANDS.get(brand)
    if not brand_en:
        return None
    try:
        data = _load(brand_en)
    except (OSError, ValueError):
        return None
    cat = (data.get("categories") or {}).get(category or "refrigerator")
    if not cat:
        return None

    candidates: list[tuple[int, int, str]] = []
    for item in cat.get("codes", []):
        for part in str(item.get("code", "")).split("/"):
            code = part.strip()
            if not code:
                continue
            pattern = rf"(?<![A-Za-z0-9]){re.escape(code)}(?![A-Za-z0-9])"
            match = re.search(pattern, text, flags=re.IGNORECASE)
            if match:
                candidates.append((match.start(), -len(code), code.upper()))
    if not candidates:
        return None
    candidates.sort()
    return candidates[0][2]
