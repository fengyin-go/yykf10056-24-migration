"""实收重量单位换算：新版数据库统一以「公斤」为标准单位。

历史秤单里同时存在 ``450斤``（市斤）与 ``225公斤`` 这样的写法，
换算规则固定且可照查：1 市斤 = 0.5 公斤。

设计原则：
- 只有单位明确的记录才允许换算；单位缺失（无单位旧秤单）一律抛
  :class:`UnitMissingError`，绝不按数值相近自行猜单位。
- 换算使用 :class:`decimal.Decimal`，保证 ``450 斤 -> 225 公斤`` 精确成立，
  不出现浮点误差。
- 原值、原单位、换算系数与换算结果始终同时保留，迁移只做一次，
  已换算的标准记录不会被再次换算。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import re
from typing import Any

# 统一标准单位（新版库的 canonical unit）。
CANONICAL_UNIT = "公斤"

# 各历史/现行单位相对公斤的系数（1 该单位 = factor 公斤）。
UNIT_FACTORS: dict[str, Decimal] = {
    "公斤": Decimal("1"),
    "千克": Decimal("1"),
    "kg": Decimal("1"),
    "KG": Decimal("1"),
    "Kg": Decimal("1"),
    "斤": Decimal("0.5"),
    "市斤": Decimal("0.5"),
    "jin": Decimal("0.5"),
    "JIN": Decimal("0.5"),
    "两": Decimal("0.05"),
    "市两": Decimal("0.05"),
    "吨": Decimal("1000"),
    "t": Decimal("1000"),
    "T": Decimal("1000"),
}

# 展示时保留的小数位；场景中的 450*0.5=225 会被规整为 225。
QUANT = Decimal("0.001")

_NUMBER_RE = re.compile(r"[-+]?\d+(?:\.\d+)?")
# 先抓数字，再在剩余文本里识别单位别名。
_UNIT_ALIASES = [
    ("公斤", "公斤"), ("千克", "千克"), ("kg", "kg"), ("KG", "KG"),
    ("市斤", "市斤"), ("斤", "斤"), ("jin", "jin"), ("JIN", "JIN"),
    ("市两", "市两"), ("两", "两"), ("吨", "吨"),
]


class UnitError(ValueError):
    """单位换算基类错误。"""


class UnitMissingError(UnitError):
    """旧秤单没有注明计量单位，查实前不得换算、不得进入正式亩产。"""


class UnitUnknownError(UnitError):
    """出现了无法识别的计量单位。"""


def normalize_unit(unit: str | None) -> str | None:
    """把单位写法归一到系数表的键；空值返回 None。"""
    if unit is None:
        return None
    text = str(unit).strip()
    if not text:
        return None
    if text in UNIT_FACTORS:
        return text
    lowered = text.lower()
    for alias in UNIT_FACTORS:
        if alias.lower() == lowered:
            return alias
    # 中文单位直接包含判断（如「净重（斤）」）。
    for alias, canonical in _UNIT_ALIASES:
        if alias in text:
            return canonical
    return text  # 未知单位，交给 convert 报错


def factor_for(unit: str | None) -> Decimal:
    normalized = normalize_unit(unit)
    if normalized is None:
        raise UnitMissingError("原始记录未注明计量单位，不能直接换算为公斤")
    factor = UNIT_FACTORS.get(normalized)
    if factor is None:
        raise UnitUnknownError(f"无法识别的计量单位：{unit!r}")
    return factor


def to_kg(value: Any, unit: str | None) -> Decimal:
    """把 ``value`` 个 ``unit`` 换算为公斤（Decimal，已按 QUANT 规整）。"""
    if value is None or str(value).strip() == "":
        raise UnitError("缺少重量数值")
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise UnitError(f"重量数值无法解析：{value!r}") from exc
    factor = factor_for(unit)
    return (number * factor).quantize(QUANT)


def format_kg(kg: Decimal | float | int | str | None) -> str:
    """把公斤值格式化为不带多余零的文本：225.000 -> '225'，225.500 -> '225.5'。"""
    if kg is None or kg == "":
        return ""
    dec = kg if isinstance(kg, Decimal) else Decimal(str(kg))
    text = format(dec.quantize(QUANT), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def kg_number(kg: Decimal) -> float:
    """供 JSON 存储/断言比较的数值（场景值均为精确的简单小数）。"""
    return float(kg)


@dataclass(frozen=True)
class ParsedWeight:
    raw_text: str
    value: Decimal | None
    unit: str | None
    kg: Decimal | None
    issue: str | None = None

    @property
    def explicit(self) -> bool:
        return self.unit is not None and self.kg is not None


def parse_weight_text(text: str | None, *, fallback_unit: str | None = None) -> ParsedWeight:
    """解析 ``'450斤'`` / ``'225 公斤'`` / ``'450'`` 这类原始称重文本。

    数字与单位都从原文提取；若原文没有单位但调用方给了明确的
    ``fallback_unit``（例如结构化字段），则采用之。仍无单位时
    ``issue='unit_missing'`` 且 ``kg=None``，调用方必须把它挂起待核。
    """
    raw = "" if text is None else str(text).strip()
    if not raw:
        return ParsedWeight(raw, None, normalize_unit(fallback_unit), None, "empty")
    numbers = _NUMBER_RE.findall(raw)
    value = Decimal(numbers[0]) if numbers else None

    unit: str | None = None
    for alias, canonical in _UNIT_ALIASES:
        if alias in raw:
            unit = canonical
            break
    if unit is None:
        unit = normalize_unit(fallback_unit)

    if value is None:
        return ParsedWeight(raw, None, unit, None, "value_unparseable")
    if unit is None:
        return ParsedWeight(raw, value, None, None, "unit_missing")
    try:
        kg = to_kg(value, unit)
    except UnitError as exc:
        return ParsedWeight(raw, value, unit, None, str(exc))
    return ParsedWeight(raw, value, unit, kg, None)


def conversion_snapshot(value: Any, unit: str | None) -> dict[str, Any]:
    """生成一条可照查的换算快照（原值/原单位/系数/标准值）。"""
    kg = to_kg(value, unit)
    normalized = normalize_unit(unit) or (unit or "")
    factor = UNIT_FACTORS.get(normalized, Decimal(1))
    return {
        "raw_value": str(value).strip(),
        "raw_unit": normalized,
        "factor_to_kg": format(factor, "f"),
        "canonical_unit": CANONICAL_UNIT,
        "net_kg_text": format_kg(kg),
        "net_kg": kg_number(kg),
        "formula": f"{format_kg(value)} {normalized} × {format(factor, 'f')} = {format_kg(kg)} {CANONICAL_UNIT}",
        "converted_once": True,
    }
