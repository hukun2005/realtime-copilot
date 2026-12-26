"""V2.1：ASR 数字/百分比/时间/日期/版本号规范化。

原则：
- 保留原始识别文本（``NumberResult.raw``），只输出修订后的 ``text`` 与逐条变更记录；
- 不做无单位、无上下文的全局替换（例如“一点”“一下”“千万不要”“十分好”保持不变）；
- 已存在的阿拉伯数字（如 ``Python 3.12``、``95%``）保持不变；
- 版本号（``Python 三点十二`` → ``Python 3.12``）不会被误转成普通小数。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_CN = "零〇一二两三四五六七八九十百千万亿"
_CN_NO_UNITS = "零〇一二两三四五六七八九"
_DIGITS: dict[str, int] = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}
_UNITS: dict[str, int] = {"十": 10, "百": 100, "千": 1000, "万": 10000, "亿": 100000000}
# 成语/副词中常见的“数字形”词，禁止单独转换。
_STANDALONE_EXCEPTIONS = frozenset(
    {"千万", "十分", "万分", "万一", "一一", "一一零", "百发百中", "千方百计", "十全十美"}
)


@dataclass(frozen=True)
class NumberChange:
    kind: str
    matched: str
    replacement: str


@dataclass(frozen=True)
class NumberResult:
    raw: str
    text: str
    changes: tuple[NumberChange, ...] = ()

    @property
    def changed(self) -> bool:
        return self.text != self.raw


def _parse_int(text: str) -> int | None:
    if not text:
        return None
    if all(char in _DIGITS for char in text):
        return int("".join(str(_DIGITS[char]) for char in text))
    total = section = number = 0
    for char in text:
        if char in _DIGITS:
            number = _DIGITS[char]
        elif char in _UNITS:
            unit = _UNITS[char]
            if unit >= 10000:
                section = (section + number) * unit
                total += section
                section = 0
                number = 0
            else:
                if number == 0:
                    number = 1
                section += number * unit
                number = 0
        else:
            return None
    return total + section + number


def chinese_to_number(text: str) -> int | float | None:
    """把中文数字（含小数/年份式写法）转成 int/float；无法解析返回 None。"""
    if not text:
        return None
    if "点" in text:
        whole_part, _, frac_part = text.partition("点")
        if not frac_part or any(char not in _DIGITS for char in frac_part):
            return None
        whole = _parse_int(whole_part) if whole_part else 0
        if whole is None:
            return None
        value = float(f"{whole}.{''.join(str(_DIGITS[char]) for char in frac_part)}")
        return int(value) if value.is_integer() else value
    return _parse_int(text)


def _format_number(value: int | float) -> str:
    if isinstance(value, int):
        return str(value)
    if value.is_integer():
        return str(int(value))
    return f"{value:.6f}".rstrip("0").rstrip(".")


def _apply(text: str, pattern: re.Pattern[str], kind: str, changes: list[NumberChange], handler) -> str:
    def _replace(match: re.Match[str]) -> str:
        replacement = handler(match)
        if not replacement or replacement == match.group(0):
            return match.group(0)
        changes.append(NumberChange(kind=kind, matched=match.group(0), replacement=replacement))
        return replacement

    return pattern.sub(_replace, text)


_VERSION_PREFIX = re.compile(
    rf"(?P<prefix>Python|Vue|Node(?:\.js)?|Java|Spring\s*Boot|Electron|FastAPI|MySQL|PostgreSQL)"
    rf"\s*(?P<major>[{_CN}]+)点(?P<minor>[{_CN}]+)",
    re.IGNORECASE,
)
_VERSION_GENERIC = re.compile(rf"版本\s*(?P<major>[{_CN}]+)点(?P<minor>[{_CN}]+)")
_PERCENT = re.compile(rf"百分之(?P<num>[{_CN}点]+)")
_TIME_WITH_SUFFIX = re.compile(
    rf"(?P<prefix>上午|下午|中午|晚上|凌晨|早上)?\s*(?P<hour>[{_CN}]{{1,3}})点"
    rf"(?P<minute>半|整|[{_CN}]{{1,3}}分)"
)
_TIME_PREFIX_ONLY = re.compile(
    rf"(?P<prefix>上午|下午|中午|晚上|凌晨|早上)\s*(?P<hour>[{_CN}]{{1,3}})点"
    rf"(?!半|整|[{_CN}]+分)"
)
_YEAR = re.compile(rf"(?P<year>[{_CN_NO_UNITS}]{{4}})年")
_MONTH_DAY = re.compile(
    r"(?<!个)(?P<month>[一二三四五六七八九十]{1,2})月(?P<day>[一二三四五六七八九十]{1,3})(?P<suffix>[日号])"
)
_MONTH = re.compile(r"(?<![个几数两])(?P<month>[一二三四五六七八九十]{1,2})月")
_DECIMAL = re.compile(rf"(?P<whole>[{_CN}]+)点(?P<frac>[{_CN_NO_UNITS}]+)")
_RANGE = re.compile(
    r"(?P<a>[零〇一二两三四五六七八九十百]+)到(?P<b>[零〇一二两三四五六七八九十百]+)"
    r"(?P<unit>个|人|家|天|倍|毫秒|秒|分钟|小时|行|条|台|周|年)?"
)
_QUANTITY = re.compile(
    rf"(?P<num>[{_CN}]+)(?P<unit>个月|个人|个(?!人)|次|人|家|天|周|年|倍|毫秒|秒|分钟|小时|行|条|台|门|届|层|"
    rf"多|余|左右|以上|以下|以内|(?i:GB|MB|KB|TB|ms|qps))"
)
_STANDALONE = re.compile(rf"(?<![\u4e00-\u9fff])(?P<num>[{_CN}]{{2,}})(?![\u4e00-\u9fff])")


def _version_handler(match: re.Match[str]) -> str | None:
    major = chinese_to_number(match.group("major"))
    minor = chinese_to_number(match.group("minor"))
    if major is None or minor is None:
        return None
    if isinstance(major, float) or isinstance(minor, float):
        return None
    if "prefix" in match.groupdict() and match.group("prefix"):
        prefix = re.sub(r"\s+", " ", match.group("prefix"))
        return f"{prefix} {int(major)}.{int(minor)}"
    return f"版本{int(major)}.{int(minor)}"


def _percent_handler(match: re.Match[str]) -> str | None:
    value = chinese_to_number(match.group("num"))
    if value is None or value < 0 or value > 100:
        return None
    return f"{_format_number(value)}%"


def _time_suffix_handler(match: re.Match[str]) -> str | None:
    hour = chinese_to_number(match.group("hour"))
    if hour is None or isinstance(hour, float) or hour < 0 or hour > 24:
        return None
    prefix = match.group("prefix") or ""
    minute_text = match.group("minute")
    if minute_text == "半":
        return f"{prefix}{int(hour)}:30"
    if minute_text == "整":
        return f"{prefix}{int(hour)}:00"
    minutes = chinese_to_number(minute_text.removesuffix("分"))
    if minutes is None or isinstance(minutes, float) or minutes < 0 or minutes > 59:
        return None
    return f"{prefix}{int(hour)}:{int(minutes):02d}"


def _time_prefix_handler(match: re.Match[str]) -> str | None:
    hour = chinese_to_number(match.group("hour"))
    if hour is None or isinstance(hour, float) or hour < 0 or hour > 24:
        return None
    return f"{match.group('prefix')}{int(hour)}点"


def _year_handler(match: re.Match[str]) -> str | None:
    value = _parse_int(match.group("year"))
    if value is None:
        return None
    return f"{value}年"


def _month_day_handler(match: re.Match[str]) -> str | None:
    month = chinese_to_number(match.group("month"))
    day = chinese_to_number(match.group("day"))
    if month is None or day is None or isinstance(month, float) or isinstance(day, float):
        return None
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return None
    return f"{int(month)}月{int(day)}{match.group('suffix')}"


def _month_handler(match: re.Match[str]) -> str | None:
    month = chinese_to_number(match.group("month"))
    if month is None or isinstance(month, float) or not (1 <= month <= 12):
        return None
    return f"{int(month)}月"


def _decimal_handler(match: re.Match[str]) -> str | None:
    value = chinese_to_number(match.group(0))
    if value is None:
        return None
    return _format_number(value)


def _range_handler(match: re.Match[str]) -> str | None:
    left = chinese_to_number(match.group("a"))
    right = chinese_to_number(match.group("b"))
    if left is None or right is None:
        return None
    if isinstance(left, float) or isinstance(right, float):
        return None
    return f"{int(left)}-{int(right)}{match.group('unit') or ''}"


def _quantity_handler(match: re.Match[str]) -> str | None:
    raw_num = match.group("num")
    if raw_num in _STANDALONE_EXCEPTIONS:
        return None
    # “一个人/一个劲/一个样”是惯用语，不表示数量，保持原样。
    if raw_num == "一" and match.group("unit") == "个人":
        return None
    if match.group(0) in {"一个劲", "一个样", "一个劲儿"}:
        return None
    value = chinese_to_number(raw_num)
    if value is None:
        return None
    return f"{_format_number(value)}{match.group('unit')}"


def _standalone_handler(match: re.Match[str]) -> str | None:
    raw_num = match.group("num")
    if raw_num in _STANDALONE_EXCEPTIONS:
        return None
    if not any(unit in raw_num for unit in "十百千万亿"):
        return None
    value = chinese_to_number(raw_num)
    if value is None:
        return None
    return _format_number(value)


def normalize_numbers(text: str) -> NumberResult:
    """规范化文本中的中文数字表达；保留原始文本并记录每条变更。"""
    if not text or not text.strip():
        return NumberResult(raw=text, text=text)
    changes: list[NumberChange] = []
    current = text
    current = _apply(current, _VERSION_PREFIX, "version", changes, _version_handler)
    current = _apply(current, _VERSION_GENERIC, "version", changes, _version_handler)
    current = _apply(current, _PERCENT, "percent", changes, _percent_handler)
    current = _apply(current, _RANGE, "range", changes, _range_handler)
    current = _apply(current, _TIME_WITH_SUFFIX, "time", changes, _time_suffix_handler)
    current = _apply(current, _TIME_PREFIX_ONLY, "time", changes, _time_prefix_handler)
    current = _apply(current, _YEAR, "date", changes, _year_handler)
    current = _apply(current, _MONTH_DAY, "date", changes, _month_day_handler)
    current = _apply(current, _MONTH, "date", changes, _month_handler)
    current = _apply(current, _DECIMAL, "decimal", changes, _decimal_handler)
    current = _apply(current, _QUANTITY, "quantity", changes, _quantity_handler)
    current = _apply(current, _STANDALONE, "number", changes, _standalone_handler)
    return NumberResult(raw=text, text=current, changes=tuple(changes))
